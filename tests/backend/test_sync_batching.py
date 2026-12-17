"""Cover the batched, resumable selective-sync path.

Why this exists: a full-library "Sync New" built one giant ``--files-from`` and handed
it to a single rsync. rsync is SILENT during its file-list build (``--info=progress2``
prints nothing until it transfers), so on a large list that silent scan outran the 90s
stall watchdog — rsync was killed and retried forever with zero bytes copied. The fix
rsyncs the list in bounded batches (fast scans) and checkpoints each batch so an
interrupted sync resumes. These tests lock the batching, the per-batch checkpointing,
and the monotonic cumulative accounting — without running a real rsync or the gadget
lifecycle (``_supervise_rsync`` is stubbed).
"""
import asyncio
import contextlib
import errno
import os
import sqlite3

import pytest

from backend import database
from backend.database import init_db
from backend.services import music_sync as ms


def _flaky_connect(fail_first, state):
    """An async-CM _connect replacement that raises 'database is locked' for the first
    ``fail_first`` uses, then delegates to the real connect. Simulates transient SD
    contention so the retry paths can be exercised without a real lock."""
    real = ms._connect

    @contextlib.asynccontextmanager
    async def flaky(db_path):
        state["n"] += 1
        if state["n"] <= fail_first:
            raise sqlite3.OperationalError("database is locked")
        async with real(db_path) as db:
            yield db

    return flaky


def _run(coro):
    return asyncio.run(coro)


def _init(db_path):
    _run(init_db())  # uses settings.database_path, patched by the db_path fixture


def _seed(db_path, paths, synced=0):
    con = sqlite3.connect(db_path)
    con.executemany(
        "INSERT INTO music_files (path, artist, album, size_bytes, synced) VALUES (?,?,?,?,?)",
        [(p, p.split("/")[1], p.split("/")[2], 100, synced) for p in paths],
    )
    con.commit()
    con.close()


def _new_job(db_path):
    con = sqlite3.connect(db_path)
    cur = con.execute("INSERT INTO music_sync_jobs (status, mode) VALUES ('running','selective')")
    con.commit()
    jid = cur.lastrowid
    con.close()
    return jid


def _job(db_path, jid):
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    row = con.execute("SELECT * FROM music_sync_jobs WHERE id=?", (jid,)).fetchone()
    con.close()
    return dict(row)


def _synced(db_path):
    con = sqlite3.connect(db_path)
    rows = con.execute("SELECT path FROM music_files WHERE synced=1").fetchall()
    con.close()
    return {r[0] for r in rows}


def _patch_supervise(monkeypatch, script):
    """Stub _supervise_rsync with a scripted list of (success, rc, err, run_bytes).

    Records each call's files_from contents and the bytes/files offsets it was handed
    so tests can assert batching + monotonic accounting.
    """
    calls = {"batches": [], "bytes_offsets": [], "files_offsets": [], "n": 0}

    async def fake(job_id, db_path, extra_args, *, bytes_offset=0, files_offset=0):
        files_from = extra_args[0].split("=", 1)[1]
        with open(files_from) as fh:
            calls["batches"].append(fh.read().splitlines())
        calls["bytes_offsets"].append(bytes_offset)
        calls["files_offsets"].append(files_offset)
        result = script[calls["n"]]
        calls["n"] += 1
        return result

    monkeypatch.setattr(ms, "_supervise_rsync", fake)
    return calls


# --- _connect busy timeout ---------------------------------------------------

def test_connect_sets_generous_busy_timeout(db_path):
    # A sync writes the DB while rsync hammers the same SD card; the default 5s
    # SQLite lock timeout let a starved write throw "database is locked" and kill a
    # multi-hour sync. _connect must raise the busy timeout well above that.
    _init(db_path)

    async def go():
        async with ms._connect(db_path) as db:
            cur = await db.execute("PRAGMA busy_timeout")
            bt = (await cur.fetchone())[0]
            cur = await db.execute("PRAGMA journal_mode")
            jm = (await cur.fetchone())[0]
            return bt, jm

    busy_timeout, journal_mode = _run(go())
    assert busy_timeout == 30000
    assert journal_mode.lower() == "wal"


# --- lock resilience (the fix for the recurring 'database is locked' abort) ------

def test_database_connect_sets_busy_timeout(db_path):
    _init(db_path)

    async def go():
        async with database.connect(db_path) as db:
            bt = (await (await db.execute("PRAGMA busy_timeout")).fetchone())[0]
            jm = (await (await db.execute("PRAGMA journal_mode")).fetchone())[0]
            return bt, jm

    bt, jm = _run(go())
    assert bt == 30000
    assert jm.lower() == "wal"


def test_update_job_progress_swallows_lock(monkeypatch):
    # A locked cosmetic progress write must NOT propagate (that killed the full sync).
    async def boom(*a, **k):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(ms, "_update_job", boom)
    # Must not raise:
    _run(ms._update_job_progress("db", 1, files_copied=5, bytes_copied=100))


def test_update_job_retries_transient_lock_then_succeeds(db_path, monkeypatch):
    _init(db_path)
    jid = _new_job(db_path)
    monkeypatch.setattr(ms, "_DB_WRITE_RETRY_DELAY_SEC", 0)
    state = {"n": 0}
    monkeypatch.setattr(ms, "_connect", _flaky_connect(2, state))  # 2 locks, then ok

    _run(ms._update_job(db_path, jid, status="completed"))

    assert state["n"] == 3  # retried past the two locks
    assert _job(db_path, jid)["status"] == "completed"


def test_update_job_gives_up_after_retries(db_path, monkeypatch):
    _init(db_path)
    jid = _new_job(db_path)
    monkeypatch.setattr(ms, "_DB_WRITE_RETRY_DELAY_SEC", 0)
    state = {"n": 0}
    # Lock forever → the terminal write eventually raises (caller decides; for a
    # progress write _update_job_progress would swallow it).
    monkeypatch.setattr(ms, "_connect", _flaky_connect(999, state))
    with pytest.raises(sqlite3.OperationalError):
        _run(ms._update_job(db_path, jid, status="completed"))
    assert state["n"] == ms._DB_WRITE_RETRIES


def test_mark_batch_synced_retries_transient_lock(db_path, monkeypatch):
    _init(db_path)
    paths = ["/a/b/1.mp3", "/a/b/2.mp3"]
    _seed(db_path, paths)
    monkeypatch.setattr(ms, "_DB_WRITE_RETRY_DELAY_SEC", 0)
    state = {"n": 0}
    monkeypatch.setattr(ms, "_connect", _flaky_connect(1, state))  # 1 lock, then ok

    _run(ms._mark_batch_synced(db_path, paths))

    assert state["n"] == 2
    assert _synced(db_path) == set(paths)


# --- _batch_file_list --------------------------------------------------------

def test_batch_sizes_order_and_completeness():
    fl = [f"/a/b/{i}.mp3" for i in range(125)]
    batches = ms._batch_file_list(fl, 50)
    assert [len(b) for b in batches] == [50, 50, 25]
    # order preserved and nothing dropped/duplicated
    assert [p for b in batches for p in b] == fl


def test_batch_empty_is_no_batches():
    assert ms._batch_file_list([], 50) == []


def test_batch_max_files_clamped_to_one():
    fl = ["/a/b/1.mp3", "/a/b/2.mp3"]
    assert ms._batch_file_list(fl, 0) == [["/a/b/1.mp3"], ["/a/b/2.mp3"]]


# --- files_offset accounting in the stream -----------------------------------

class _FakeStdout:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    async def read(self, _n):
        return self._chunks.pop(0) if self._chunks else b""


class _FakeProc:
    def __init__(self, chunks):
        self.stdout = _FakeStdout(chunks)
        self.returncode = 0

    def kill(self):
        pass

    async def wait(self):
        return 0


def test_stream_applies_files_offset(db_path, monkeypatch):
    writes = []

    async def fake_update(_db, _job, **kw):
        writes.append(kw)

    monkeypatch.setattr(ms, "_update_job", fake_update)
    ms._active_sync["cancelled"] = False

    chunks = [b"    5,000  5%  1.0MB/s  0:00:02 (xfr#3, to-chk=2/10)\r", b""]
    files, run_bytes = _run(
        ms._stream_rsync_progress(
            _FakeProc(chunks), db_path, 1,
            bytes_offset=100_000, files_offset=500, progress={"run_bytes": 0, "files": 0},
        )
    )
    # this run parsed 8 files done (to-chk=2/10) — offset makes the DB total 508
    assert files == 8
    assert writes[-1]["files_copied"] == 508
    assert writes[-1]["bytes_copied"] == 105_000


# --- _sync_file_list_in_batches ---------------------------------------------

def test_all_batches_succeed_marks_all_and_completes(db_path, monkeypatch):
    _init(db_path)
    monkeypatch.setattr(ms, "_SYNC_BATCH_FILES", 2)
    ms._active_sync["cancelled"] = False
    paths = [f"/art/alb/{i}.mp3" for i in range(5)]  # 3 batches: 2,2,1
    _seed(db_path, paths)
    jid = _new_job(db_path)
    calls = _patch_supervise(monkeypatch, [(True, 0, "", 1000)] * 3)

    _run(ms._sync_file_list_in_batches(jid, paths, db_path))

    assert calls["n"] == 3
    assert [len(b) for b in calls["batches"]] == [2, 2, 1]
    # every file marked synced
    assert _synced(db_path) == set(paths)
    job = _job(db_path, jid)
    assert job["status"] == "completed"
    assert job["files_copied"] == 5
    # bytes counted per batch, monotonic; offsets fed forward
    assert job["bytes_copied"] == 3000
    assert calls["bytes_offsets"] == [0, 1000, 2000]
    assert calls["files_offsets"] == [0, 2, 4]


def test_partial_batch_left_unsynced_and_sync_continues(db_path, monkeypatch):
    _init(db_path)
    monkeypatch.setattr(ms, "_SYNC_BATCH_FILES", 2)
    ms._active_sync["cancelled"] = False
    paths = [f"/art/alb/{i}.mp3" for i in range(6)]  # 3 batches of 2
    _seed(db_path, paths)
    jid = _new_job(db_path)

    # No share to check against, so the partial batch stays unresolved (the host
    # running the tests might have a real /mnt/music_share).
    async def unresponsive(*_a, **_k):
        return False

    monkeypatch.setattr(ms, "_share_responsive", unresponsive)
    # middle batch is a partial (rsync 23) — must NOT abort the whole sync
    calls = _patch_supervise(monkeypatch, [
        (True, 0, "", 1000),
        (False, 23, "vanished", 500),
        (True, 0, "", 1000),
    ])

    _run(ms._sync_file_list_in_batches(jid, paths, db_path))

    assert calls["n"] == 3  # continued past the partial batch
    # batches 1 and 3 synced; batch 2 (paths[2],[3]) left for retry
    assert _synced(db_path) == {paths[0], paths[1], paths[4], paths[5]}
    job = _job(db_path, jid)
    assert job["status"] == "partial"
    assert job["files_copied"] == 4          # only the clean batches
    assert job["bytes_copied"] == 2500       # bytes counted even for the partial


def test_hard_failure_aborts_but_keeps_earlier_checkpoints(db_path, monkeypatch):
    _init(db_path)
    monkeypatch.setattr(ms, "_SYNC_BATCH_FILES", 2)
    ms._active_sync["cancelled"] = False
    paths = [f"/art/alb/{i}.mp3" for i in range(6)]  # 3 batches of 2
    _seed(db_path, paths)
    jid = _new_job(db_path)
    # batch 1 clean, batch 2 hard-fails (network code) — batch 3 must never run
    calls = _patch_supervise(monkeypatch, [
        (True, 0, "", 1000),
        (False, 12, "link down", 0),
    ])

    with pytest.raises(RuntimeError):
        _run(ms._sync_file_list_in_batches(jid, paths, db_path))

    assert calls["n"] == 2  # aborted; third batch not attempted
    # the completed batch is checkpointed so a re-run resumes from here
    assert _synced(db_path) == {paths[0], paths[1]}


def test_empty_file_list_completes_without_rsync(db_path, monkeypatch):
    _init(db_path)
    ms._active_sync["cancelled"] = False
    jid = _new_job(db_path)
    calls = _patch_supervise(monkeypatch, [])

    _run(ms._sync_file_list_in_batches(jid, [], db_path))

    assert calls["n"] == 0
    assert _job(db_path, jid)["status"] == "completed"


def test_cancel_between_batches_raises(db_path, monkeypatch):
    _init(db_path)
    monkeypatch.setattr(ms, "_SYNC_BATCH_FILES", 2)
    paths = [f"/art/alb/{i}.mp3" for i in range(6)]
    _seed(db_path, paths)
    jid = _new_job(db_path)

    # Flip the cancel flag after the first batch; the loop's top-of-iteration check
    # must then raise CancelledError before starting batch 2.
    state = {"n": 0}

    async def fake(job_id, db_path, extra_args, *, bytes_offset=0, files_offset=0):
        state["n"] += 1
        ms._active_sync["cancelled"] = True
        return (True, 0, "", 1000)

    monkeypatch.setattr(ms, "_supervise_rsync", fake)
    ms._active_sync["cancelled"] = False

    with pytest.raises(asyncio.CancelledError):
        _run(ms._sync_file_list_in_batches(jid, paths, db_path))
    assert state["n"] == 1  # only the first batch ran
    ms._active_sync["cancelled"] = False  # don't leak the flag to other tests


# --- terminal counters + per-file reconciliation of partial batches -----------
#
# Live failure (Pi, jobs #37-#1178): a batch where some files were deleted from the
# NAS exits rsync 23. The whole batch stayed synced=0 forever, and the job ended
# "partial" with files_copied=46 left over from rsync's checked-file count, so
# auto-sync retried every 30 min with nothing to copy.

def _share_tree(tmp_path, monkeypatch, responsive=True):
    src = tmp_path / "share"
    dst = tmp_path / "drive" / "Music"
    src.mkdir()
    dst.mkdir(parents=True)
    monkeypatch.setattr(ms, "SHARE_MOUNT", str(src))
    monkeypatch.setattr(ms, "MUSIC_DEST", str(dst))

    async def fake_responsive(*_a, **_k):
        return responsive

    monkeypatch.setattr(ms, "_share_responsive", fake_responsive)
    return src, dst


def _put(root, path, size):
    p = root / path.lstrip("/")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * size)


def _all_paths(db_path):
    con = sqlite3.connect(db_path)
    rows = con.execute("SELECT path FROM music_files").fetchall()
    con.close()
    return {r[0] for r in rows}


def test_partial_job_overwrites_stale_stream_files_copied(db_path, monkeypatch):
    # The stream wrote files_copied=46 during the run; the job copied nothing.
    _init(db_path)
    ms._active_sync["cancelled"] = False
    paths = [f"/art/alb/{i}.mp3" for i in range(2)]
    _seed(db_path, paths)
    jid = _new_job(db_path)
    con = sqlite3.connect(db_path)
    con.execute("UPDATE music_sync_jobs SET files_copied=46, bytes_copied=999 WHERE id=?", (jid,))
    con.commit()
    con.close()
    _patch_supervise(monkeypatch, [(False, 23, "link_stat failed", 0)])

    _run(ms._sync_file_list_in_batches(jid, paths, db_path))

    job = _job(db_path, jid)
    assert job["status"] == "partial"
    assert job["files_copied"] == 0
    assert job["bytes_copied"] == 0


def test_completed_job_writes_bytes_copied(db_path, monkeypatch):
    _init(db_path)
    ms._active_sync["cancelled"] = False
    paths = ["/art/alb/1.mp3"]
    _seed(db_path, paths)
    jid = _new_job(db_path)
    con = sqlite3.connect(db_path)
    con.execute("UPDATE music_sync_jobs SET files_copied=46, bytes_copied=999999 WHERE id=?", (jid,))
    con.commit()
    con.close()
    _patch_supervise(monkeypatch, [(True, 0, "", 700)])

    _run(ms._sync_file_list_in_batches(jid, paths, db_path))

    job = _job(db_path, jid)
    assert job["status"] == "completed"
    assert (job["files_copied"], job["bytes_copied"]) == (1, 700)


def test_partial_batch_resolves_when_vanished_pruned_and_rest_on_drive(db_path, monkeypatch, tmp_path):
    _init(db_path)
    ms._active_sync["cancelled"] = False
    src, dst = _share_tree(tmp_path, monkeypatch)
    on_drive = ["/Bee Gees/Main Course/1.flac", "/Bee Gees/Main Course/2.flac"]
    vanished = ["/Bee Gees/Living Eyes/1.flac", "/Bee Gees/Living Eyes/2.flac"]
    for p in on_drive:
        _put(src, p, 300)
        _put(dst, p, 300)
    paths = sorted(on_drive + vanished)
    _seed(db_path, paths)
    jid = _new_job(db_path)
    _patch_supervise(monkeypatch, [(False, 23, "link_stat failed", 0)])

    _run(ms._sync_file_list_in_batches(jid, paths, db_path))

    assert _all_paths(db_path) == set(on_drive)        # vanished rows pruned
    assert _synced(db_path) == set(on_drive)           # present files marked
    job = _job(db_path, jid)
    assert job["status"] == "completed"
    assert job["files_copied"] == 2
    # Nothing left for the next "new" sync.
    assert _run(ms.unsynced_album_paths(db_path)) == []


def test_partial_batch_keeps_unresolved_files_unsynced(db_path, monkeypatch, tmp_path):
    _init(db_path)
    ms._active_sync["cancelled"] = False
    src, dst = _share_tree(tmp_path, monkeypatch)
    good = "/A/x/good.mp3"
    missing_on_drive = "/A/x/missing.mp3"
    short_on_drive = "/A/x/short.mp3"
    gone = "/A/x/gone.mp3"
    for p in (good, missing_on_drive, short_on_drive):
        _put(src, p, 500)
    _put(dst, good, 500)
    _put(dst, short_on_drive, 120)   # rsync --partial leftover
    paths = [good, gone, missing_on_drive, short_on_drive]
    _seed(db_path, paths)
    jid = _new_job(db_path)
    _patch_supervise(monkeypatch, [(False, 23, "partial", 120)])

    _run(ms._sync_file_list_in_batches(jid, paths, db_path))

    assert gone not in _all_paths(db_path)
    assert _synced(db_path) == {good}
    job = _job(db_path, jid)
    assert job["status"] == "partial"
    assert job["files_copied"] == 1
    assert job["bytes_copied"] == 120


def test_partial_batch_prunes_nothing_when_share_unresponsive(db_path, monkeypatch, tmp_path):
    _init(db_path)
    ms._active_sync["cancelled"] = False
    src, dst = _share_tree(tmp_path, monkeypatch, responsive=False)
    _put(src, "/A/x/keep.mp3", 10)   # mount not empty; only the probe fails
    paths = ["/A/x/gone1.mp3", "/A/x/gone2.mp3"]
    _seed(db_path, paths)
    jid = _new_job(db_path)
    _patch_supervise(monkeypatch, [(False, 23, "", 0)])

    _run(ms._sync_file_list_in_batches(jid, paths, db_path))

    assert _all_paths(db_path) == set(paths)
    assert _synced(db_path) == set()
    assert _job(db_path, jid)["status"] == "partial"


def test_partial_batch_prunes_nothing_when_mount_is_empty(db_path, monkeypatch, tmp_path):
    # An unmounted mountpoint is an empty directory; every file would look deleted.
    _init(db_path)
    ms._active_sync["cancelled"] = False
    _share_tree(tmp_path, monkeypatch, responsive=True)
    paths = ["/A/x/1.mp3", "/A/x/2.mp3"]
    _seed(db_path, paths)
    jid = _new_job(db_path)

    result = _run(ms._reconcile_partial_batch(jid, paths, db_path))

    assert result == (0, 0, 2)
    assert _all_paths(db_path) == set(paths)


def test_prune_missing_files_retries_transient_lock(db_path, monkeypatch):
    _init(db_path)
    paths = ["/a/b/1.mp3", "/a/b/2.mp3", "/a/b/3.mp3"]
    _seed(db_path, paths)
    monkeypatch.setattr(ms, "_DB_WRITE_RETRY_DELAY_SEC", 0)
    state = {"n": 0}
    monkeypatch.setattr(ms, "_connect", _flaky_connect(1, state))

    _run(ms._prune_missing_files(db_path, paths[:2]))

    assert state["n"] == 2
    assert _all_paths(db_path) == {paths[2]}


def test_classify_treats_source_io_error_as_unresolved(monkeypatch, tmp_path):
    # A flaky CIFS mount raises EIO/ESTALE/ENOTCONN; that is not a deleted file.
    src, dst = _share_tree(tmp_path, monkeypatch)
    flaky = "/A/x/flaky.mp3"
    gone = "/A/x/gone.mp3"
    _put(src, flaky, 500)
    _put(dst, flaky, 500)
    real_stat = os.stat
    flaky_src = str(src / flaky.lstrip("/"))

    def fake_stat(path, *a, **k):
        if str(path) == flaky_src:
            raise OSError(errno.EIO, "Input/output error", path)
        return real_stat(path, *a, **k)

    monkeypatch.setattr(ms.os, "stat", fake_stat)

    verified, vanished, unresolved = ms._classify_batch_files([flaky, gone])

    assert verified == []
    assert vanished == [gone]
    assert unresolved == [flaky]


def test_partial_batch_io_error_is_not_pruned(db_path, monkeypatch, tmp_path):
    _init(db_path)
    src, dst = _share_tree(tmp_path, monkeypatch)
    _put(src, "/A/x/keep.mp3", 10)
    flaky = "/A/x/flaky.mp3"
    _put(src, flaky, 500)
    _seed(db_path, [flaky])
    jid = _new_job(db_path)
    real_stat = os.stat
    flaky_src = str(src / flaky.lstrip("/"))

    def fake_stat(path, *a, **k):
        if str(path) == flaky_src:
            raise OSError(errno.ESTALE, "Stale file handle", path)
        return real_stat(path, *a, **k)

    monkeypatch.setattr(ms.os, "stat", fake_stat)

    result = _run(ms._reconcile_partial_batch(jid, [flaky], db_path))

    assert result == (0, 0, 1)
    assert _all_paths(db_path) == {flaky}


def test_partial_batch_prunes_nothing_when_share_drops_mid_check(db_path, monkeypatch, tmp_path):
    # The share answers before the batch is checked and is gone afterwards; the
    # "vanished" files only look deleted because the mount dropped.
    _init(db_path)
    src, dst = _share_tree(tmp_path, monkeypatch)
    _put(src, "/A/x/keep.mp3", 10)
    good = "/A/x/good.mp3"
    _put(src, good, 300)
    _put(dst, good, 300)
    paths = [good, "/A/x/gone1.mp3", "/A/x/gone2.mp3"]
    _seed(db_path, paths)
    jid = _new_job(db_path)
    calls = {"n": 0}

    async def responsive_once(*_a, **_k):
        calls["n"] += 1
        return calls["n"] == 1

    monkeypatch.setattr(ms, "_share_responsive", responsive_once)

    result = _run(ms._reconcile_partial_batch(jid, paths, db_path))

    assert calls["n"] == 2
    assert result == (1, 0, 2)
    assert _all_paths(db_path) == set(paths)
    assert _synced(db_path) == {good}
