"""Integration test for index_library's reconciliation (the de-dupe -> re-index path).

After the user reorganizes/de-dupes the share, a re-index must: insert new files,
reset synced=0 on changed files, and PRUNE files removed from the share — otherwise
stale rows cause rsync link_stat failures (partial syncs) forever.
"""
import asyncio
import errno
import os
import sqlite3

from backend.services import music_index


def _make_share(tmp_path):
    share = tmp_path / "share"
    (share / "Artist A" / "Album 1").mkdir(parents=True)
    (share / "Artist A" / "Album 1" / "01 track.mp3").write_text("aaaa")   # will be "changed"
    (share / "Artist B" / "Album 2").mkdir(parents=True)
    (share / "Artist B" / "Album 2" / "02 song.flac").write_text("bbbb")   # brand new
    return str(share)


def test_reindex_inserts_updates_and_prunes(db_path, tmp_path, monkeypatch):
    # conftest forces dev_mode=True, which makes index_library emit MOCK data instead
    # of walking the filesystem. Force it off so the real reconciliation path runs.
    from backend.config import settings
    monkeypatch.setattr(settings, "dev_mode", False)

    async def go():
        from backend.database import init_db
        await init_db()
        share = _make_share(tmp_path)

        # Seed: a stale row (file no longer on the share) marked synced, and the
        # "01 track.mp3" row with a WRONG mtime so re-index sees it as changed.
        con = sqlite3.connect(db_path)
        con.execute(
            "INSERT INTO music_files (path, artist, album, filename, size_bytes, modified_at, synced) "
            "VALUES ('/Gone/Old/removed.mp3','Gone','Old','removed.mp3',10,111,1)")
        con.execute(
            "INSERT INTO music_files (path, artist, album, filename, size_bytes, modified_at, synced) "
            "VALUES ('/Artist A/Album 1/01 track.mp3','Artist A','Album 1','01 track.mp3',1,1,1)")
        con.commit(); con.close()

        stats = await music_index.index_library(share, db_path)

        con = sqlite3.connect(db_path); con.row_factory = sqlite3.Row
        rows = {r["path"]: r for r in con.execute("SELECT path, synced FROM music_files")}
        con.close()

        # stale removed
        assert "/Gone/Old/removed.mp3" not in rows
        assert stats["removed"] == 1
        # new file inserted, unsynced
        newp = "/Artist B/Album 2/02 song.flac"
        assert newp in rows and rows[newp]["synced"] == 0
        assert stats["inserted"] == 1
        # changed file: synced reset to 0 so Sync New re-copies it
        chp = "/Artist A/Album 1/01 track.mp3"
        assert rows[chp]["synced"] == 0
        assert stats["updated"] == 1

    asyncio.run(go())


# --- fail-closed walk, checkpointing, completion tracking ---

import pathlib  # noqa: E402

import pytest  # noqa: E402


def _seed(db_path, rows):
    """rows: (path, artist, album, filename, size, mtime, synced)."""
    con = sqlite3.connect(db_path)
    con.executemany(
        "INSERT INTO music_files (path, artist, album, filename, size_bytes, modified_at, synced) "
        "VALUES (?,?,?,?,?,?,?)", rows)
    con.commit(); con.close()


def _rows(db_path):
    con = sqlite3.connect(db_path); con.row_factory = sqlite3.Row
    out = {r["path"]: dict(r) for r in con.execute("SELECT * FROM music_files")}
    con.close()
    return out


def _setting(db_path, key):
    con = sqlite3.connect(db_path)
    row = con.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    con.close()
    return row[0] if row else None


def _track(share, rel, data="x"):
    p = share / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(data)
    st = p.stat()
    return "/" + rel, st.st_size, st.st_mtime


STALE = ("/Zed/Old/gone.mp3", "Zed", "Old", "gone.mp3", 10, 111, 1)


@pytest.fixture
def real_index(db_path, monkeypatch):
    from backend.config import settings
    from backend.database import init_db
    monkeypatch.setattr(settings, "dev_mode", False)
    asyncio.run(init_db())
    return db_path


def test_unreadable_root_raises_and_keeps_rows(real_index, tmp_path):
    _seed(real_index, [STALE])
    with pytest.raises(RuntimeError):
        asyncio.run(music_index.index_library(str(tmp_path / "not-mounted"), real_index))

    assert STALE[0] in _rows(real_index)
    st = music_index.get_indexing_status()
    assert st["active"] is False
    assert st["complete"] is False
    assert st["error"]
    assert _setting(real_index, "music_index_complete") == "false"


def test_empty_root_with_existing_rows_refuses_to_wipe(real_index, tmp_path):
    _seed(real_index, [STALE])
    empty = tmp_path / "empty"; empty.mkdir()
    with pytest.raises(RuntimeError):
        asyncio.run(music_index.index_library(str(empty), real_index))

    assert STALE[0] in _rows(real_index)
    assert music_index.get_indexing_status()["active"] is False
    assert _setting(real_index, "music_index_complete") == "false"


def test_empty_root_with_empty_db_is_complete(real_index, tmp_path):
    empty = tmp_path / "empty"; empty.mkdir()
    stats = asyncio.run(music_index.index_library(str(empty), real_index))
    assert stats["complete"] is True
    assert _setting(real_index, "music_index_complete") == "true"


def test_partial_walk_checkpoints_healthy_artists_and_skips_prune(real_index, tmp_path, monkeypatch):
    share = tmp_path / "share"
    a, _, _ = _track(share, "Alpha/One/01.mp3")
    b, _, _ = _track(share, "Bravo/Two/02.mp3")
    _track(share, "Delta/Three/03.mp3")
    _seed(real_index, [STALE])

    real_walk = music_index._walk_artist

    def flaky(mountpoint, artist):
        if artist == "Delta":
            raise OSError(107, "Transport endpoint is not connected")
        return real_walk(mountpoint, artist)

    monkeypatch.setattr(music_index, "_walk_artist", flaky)
    stats = asyncio.run(music_index.index_library(str(share), real_index))

    rows = _rows(real_index)
    assert a in rows and b in rows           # healthy artists persisted
    assert STALE[0] in rows                  # no pruning on a partial walk
    assert stats["complete"] is False and stats["removed"] == 0
    st = music_index.get_indexing_status()
    assert st["complete"] is False and st["active"] is False
    assert st["skipped_artists"] == 1
    assert st["walked_artists"] == 2 and st["total_artists"] == 3
    assert "incomplete" in st["error"].lower()
    assert _setting(real_index, "music_index_complete") == "false"
    assert _setting(real_index, "music_index_last_completed_at") is None


def _chmod_000(path):
    os.chmod(path, 0)
    if os.access(path, os.R_OK):
        os.chmod(path, 0o755)
        pytest.skip("running as a user that ignores permissions")


def test_unreadable_album_skips_only_that_album(real_index, tmp_path):
    # teslapi#11: one EACCES album must not cost the artist's other albums.
    share = tmp_path / "share"
    a, _, _ = _track(share, "Alpha/One/01.mp3")
    b1, _, _ = _track(share, "Bravo/Open/01.mp3")
    b2, _, _ = _track(share, "Bravo/Open/CD2/02.mp3")
    _track(share, "Bravo/Locked/03.mp3")
    _seed(real_index, [STALE])
    locked = share / "Bravo" / "Locked"
    _chmod_000(locked)
    try:
        stats = asyncio.run(music_index.index_library(str(share), real_index))
    finally:
        os.chmod(locked, 0o755)

    rows = _rows(real_index)
    assert a in rows and b1 in rows and b2 in rows
    assert "/Bravo/Locked/03.mp3" not in rows
    assert STALE[0] in rows                      # no pruning
    assert stats["skipped_subdirs"] == 1
    assert stats["skipped_artists"] == 0
    assert stats["walked_artists"] == stats["total_artists"] == 2
    assert stats["complete"] is False and stats["removed"] == 0
    st = music_index.get_indexing_status()
    assert st["skipped_subdirs"] == 1 and st["complete"] is False
    assert "1 subfolders could not be read" in st["error"]
    assert _setting(real_index, "music_index_complete") == "false"
    assert _setting(real_index, "music_index_last_completed_at") is None


def test_unreadable_artist_dir_skips_artist_others_index(real_index, tmp_path):
    share = tmp_path / "share"
    a, _, _ = _track(share, "Alpha/One/01.mp3")
    _track(share, "Bravo/Two/02.mp3")
    _seed(real_index, [STALE])
    locked = share / "Bravo"
    _chmod_000(locked)
    try:
        stats = asyncio.run(music_index.index_library(str(share), real_index))
    finally:
        os.chmod(locked, 0o755)

    rows = _rows(real_index)
    assert a in rows
    assert STALE[0] in rows
    assert stats["skipped_artists"] == 1
    assert stats["skipped_subdirs"] == 0
    assert stats["walked_artists"] == 1
    assert stats["complete"] is False
    assert "1 artist folders could not be read" in music_index.get_indexing_status()["error"]
    assert _setting(real_index, "music_index_complete") == "false"


@pytest.mark.parametrize("err", [errno.EIO, errno.ESTALE, errno.ENOTCONN, errno.ENOENT])
def test_subdir_transport_error_aborts_artist(real_index, tmp_path, monkeypatch, err):
    share = tmp_path / "share"
    a, _, _ = _track(share, "Alpha/One/01.mp3")
    _track(share, "Bravo/Good/01.mp3")
    _track(share, "Bravo/Bad/02.mp3")
    _seed(real_index, [STALE])

    bad = str(share / "Bravo" / "Bad")
    real_scandir = os.scandir

    def scandir(path="."):
        if os.fspath(path) == bad:
            raise OSError(err, os.strerror(err), bad)
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", scandir)
    stats = asyncio.run(music_index.index_library(str(share), real_index))
    monkeypatch.undo()

    rows = _rows(real_index)
    assert a in rows
    assert not any(p.startswith("/Bravo/") for p in rows)   # whole artist dropped
    assert STALE[0] in rows
    assert stats["skipped_artists"] == 1
    assert stats["skipped_subdirs"] == 0
    assert stats["complete"] is False and stats["removed"] == 0
    assert _setting(real_index, "music_index_complete") == "false"


def test_stat_error_writes_no_zero_rows_and_skips_prune(real_index, tmp_path, monkeypatch):
    share = tmp_path / "share"
    good, _, _ = _track(share, "Alpha/One/01.mp3")
    bad, _, _ = _track(share, "Alpha/One/02.mp3")
    # existing row for the bad file with real values: must not be clobbered to 0
    _seed(real_index, [STALE, (bad, "Alpha", "One", "02.mp3", 999, 12345, 1)])

    real_stat = pathlib.Path.stat

    def stat(self, *args, **kwargs):
        if self.name == "02.mp3":
            raise OSError(5, "Input/output error")
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(pathlib.Path, "stat", stat)
    stats = asyncio.run(music_index.index_library(str(share), real_index))
    monkeypatch.undo()

    rows = _rows(real_index)
    assert good in rows
    assert rows[bad]["size_bytes"] == 999 and rows[bad]["modified_at"] == 12345
    assert rows[bad]["synced"] == 1
    assert not any(r["size_bytes"] == 0 for r in rows.values())
    assert STALE[0] in rows
    assert stats["complete"] is False and stats["stat_errors"] == 1
    assert _setting(real_index, "music_index_complete") == "false"


def test_complete_walk_prunes_preserves_and_reports(real_index, tmp_path):
    share = tmp_path / "share"
    same, same_size, same_mtime = _track(share, "Alpha/One/01.mp3", "same")
    changed, _, _ = _track(share, "Bravo/Two/02.mp3", "changed")
    new, _, _ = _track(share, "Charlie/03.mp3", "new")
    _seed(real_index, [
        STALE,
        (same, "Alpha", "One", "01.mp3", same_size, same_mtime, 1),
        (changed, "Bravo", "Two", "02.mp3", 1, 1, 1),
    ])

    stats = asyncio.run(music_index.index_library(str(share), real_index))

    rows = _rows(real_index)
    assert STALE[0] not in rows
    assert rows[same]["synced"] == 1
    assert rows[changed]["synced"] == 0
    assert rows[new]["synced"] == 0 and rows[new]["artist"] == "Charlie" and rows[new]["album"] == ""
    assert stats == {**stats, "complete": True, "inserted": 1, "updated": 1, "removed": 1}

    st = music_index.get_indexing_status()
    assert st["complete"] is True and st["error"] is None and st["active"] is False
    assert st["walked_artists"] == st["total_artists"] == 3
    assert st["indexed_files"] == st["total_files"] == 3
    assert st["skipped_subdirs"] == 0 and stats["skipped_subdirs"] == 0
    assert _setting(real_index, "music_index_complete") == "true"
    last = _setting(real_index, "music_index_last_completed_at")
    assert last and last.endswith("+00:00")

    s = asyncio.run(music_index.get_stats(real_index))
    assert s["total_tracks"] == 3 and s["total_artists"] == 3
    assert s["synced_tracks"] == 1 and s["unsynced_tracks"] == 2
    assert s["last_indexed_at"] == last
    assert s["index_complete"] is True


def test_size_change_alone_resets_synced(real_index, tmp_path):
    share = tmp_path / "share"
    p, size, mtime = _track(share, "Alpha/One/01.mp3", "abc")
    _seed(real_index, [(p, "Alpha", "One", "01.mp3", size + 1, mtime, 1)])
    stats = asyncio.run(music_index.index_library(str(share), real_index))
    assert stats["updated"] == 1
    assert _rows(real_index)[p]["synced"] == 0


def test_get_stats_defaults_without_index_settings(real_index):
    _seed(real_index, [STALE])
    s = asyncio.run(music_index.get_stats(real_index))
    assert s["index_complete"] is None
    assert s["last_indexed_at"]  # falls back to MAX(indexed_at)
    assert s["synced_tracks"] == 1 and s["unsynced_tracks"] == 0


def test_cancel_clears_active(real_index, tmp_path, monkeypatch):
    share = tmp_path / "share"
    _track(share, "Alpha/One/01.mp3")

    def slow(mountpoint, artist):
        import time
        time.sleep(0.5)
        return [], 0, 0

    monkeypatch.setattr(music_index, "_walk_artist", slow)

    async def go():
        t = asyncio.create_task(music_index.index_library(str(share), real_index))
        await asyncio.sleep(0.05)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    asyncio.run(go())
    st = music_index.get_indexing_status()
    assert st["active"] is False and st["complete"] is False


def test_dev_mode_mock_marks_complete(db_path):
    from backend.database import init_db
    asyncio.run(init_db())
    asyncio.run(music_index.index_library("/unused", db_path))
    st = music_index.get_indexing_status()
    assert st["complete"] is True and st["active"] is False
    assert _setting(db_path, "music_index_complete") == "true"
    assert asyncio.run(music_index.get_stats(db_path))["index_complete"] is True


def test_no_write_transaction_held_across_artist_walks(db_path, tmp_path, monkeypatch):
    # The walk of each artist is slow WAN I/O. If the previous artist's writes are
    # still uncommitted, the indexer holds SQLite's write lock through it and every
    # other writer gets "database is locked". Write from a second connection with
    # no busy timeout before each walk: it must always get the lock.
    from backend.config import settings
    monkeypatch.setattr(settings, "dev_mode", False)

    share = tmp_path / "share"
    for i in range(4):
        d = share / f"Artist {i}" / "Album"
        d.mkdir(parents=True)
        (d / "t.mp3").write_text("x" * (i + 1))

    real_walk = music_index._walk_artist
    lock_errors = []
    walks = []

    def walk(mountpoint, artist):
        con = sqlite3.connect(db_path, timeout=0)
        try:
            con.execute(
                "INSERT INTO app_settings (key, value) VALUES ('probe', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (artist,))
            con.commit()
        except sqlite3.OperationalError as exc:
            lock_errors.append((artist, str(exc)))
        finally:
            con.close()
        walks.append(artist)
        return real_walk(mountpoint, artist)

    monkeypatch.setattr(music_index, "_walk_artist", walk)

    async def go():
        from backend.database import init_db
        await init_db()
        stats = await music_index.index_library(str(share), db_path)
        assert stats["inserted"] == 4

    asyncio.run(go())
    assert len(walks) == 4
    assert lock_errors == []


def test_broken_top_level_symlink_does_not_abort_walk(db_path, tmp_path, monkeypatch):
    from backend.config import settings
    monkeypatch.setattr(settings, "dev_mode", False)

    share = tmp_path / "share"
    for name in ("Artist A", "Artist B"):
        d = share / name / "Album"
        d.mkdir(parents=True)
        (d / "t.mp3").write_text("x")
    os.symlink("Loop", share / "Loop")              # ELOOP on stat
    os.symlink(str(tmp_path / "nowhere"), share / "Dangling")

    async def go():
        from backend.database import init_db
        await init_db()
        return await music_index.index_library(str(share), db_path)

    stats = asyncio.run(go())
    assert stats["inserted"] == 2
    assert stats["total_artists"] == 2
    assert stats["complete"] is True
