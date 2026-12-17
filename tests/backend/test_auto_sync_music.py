"""The auto-sync loop's music step: resume a cut-short sync once the car is home,
without bouncing the USB gadget on every check when something keeps failing."""

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

import backend.services.auto_sync as auto_sync
import backend.services.music_sync as music_sync


def _add_job(db_path, status, minutes_ago, files_copied=0):
    ended = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    con = sqlite3.connect(db_path)
    con.execute(
        "INSERT INTO music_sync_jobs (status, mode, files_copied, completed_at) VALUES (?,?,?,?)",
        (status, "new", files_copied, ended),
    )
    con.commit()
    con.close()


def _add_track(db_path, path, synced):
    con = sqlite3.connect(db_path)
    con.execute(
        "INSERT INTO music_files (path, artist, album, size_bytes, synced) VALUES (?,?,?,?,?)",
        (path, path.split("/")[1], path.split("/")[2], 100, synced),
    )
    con.commit()
    con.close()


def _wait(db_path):
    return asyncio.run(auto_sync._music_retry_wait(db_path))


def test_no_previous_job_means_go(client, db_path):
    assert _wait(db_path) is None


def test_failed_job_waits_then_resumes(client, db_path):
    _add_job(db_path, "failed", minutes_ago=5)
    assert _wait(db_path) is not None
    _add_job(db_path, "failed", minutes_ago=31)
    assert _wait(db_path) is None


def test_partial_that_copied_nothing_waits_hours(client, db_path):
    _add_job(db_path, "partial", minutes_ago=60, files_copied=0)
    assert _wait(db_path) is not None
    _add_job(db_path, "partial", minutes_ago=60, files_copied=12)
    assert _wait(db_path) is None


def test_user_cancel_is_respected(client, db_path):
    _add_job(db_path, "cancelled", minutes_ago=24 * 60)
    assert _wait(db_path) == "last music sync was cancelled"


def test_completed_job_does_not_block(client, db_path):
    _add_job(db_path, "completed", minutes_ago=1)
    assert _wait(db_path) is None


def _spy_start(monkeypatch):
    calls = []

    async def fake_start_sync(paths, mode, db_path):
        calls.append((paths, mode))
        return 7

    monkeypatch.setattr(music_sync, "start_sync", fake_start_sync)
    return calls


def test_starts_new_mode_sync_when_music_is_waiting(client, db_path, monkeypatch):
    _add_track(db_path, "/A/x/1.mp3", synced=0)
    _add_job(db_path, "failed", minutes_ago=24 * 60)
    calls = _spy_start(monkeypatch)
    asyncio.run(auto_sync._maybe_sync_music())
    assert calls == [([], "new")]


def test_does_nothing_when_everything_is_synced(client, db_path, monkeypatch):
    _add_track(db_path, "/A/x/1.mp3", synced=1)
    calls = _spy_start(monkeypatch)
    asyncio.run(auto_sync._maybe_sync_music())
    assert calls == []


def test_does_nothing_while_a_sync_runs(client, db_path, monkeypatch):
    _add_track(db_path, "/A/x/1.mp3", synced=0)
    monkeypatch.setitem(music_sync._active_sync, "job_id", 3)
    calls = _spy_start(monkeypatch)
    asyncio.run(auto_sync._maybe_sync_music())
    assert calls == []


def test_music_toggle_persists(client, db_path):
    client.put("/api/auto-sync/config", json={"music_enabled": False})
    assert client.get("/api/auto-sync/status").json()["music_enabled"] is False
    auto_sync._state["music_enabled"] = True   # simulate a restart's defaults
    asyncio.run(auto_sync.load_persisted())
    assert auto_sync._state["music_enabled"] is False
    client.put("/api/auto-sync/config", json={"music_enabled": True})
    assert auto_sync._state["music_enabled"] is True


def _add_job_bytes(db_path, status, minutes_ago, files_copied, bytes_copied, bytes_total):
    ended = (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).isoformat()
    con = sqlite3.connect(db_path)
    con.execute(
        "INSERT INTO music_sync_jobs (status, mode, files_copied, bytes_copied, bytes_total, completed_at) "
        "VALUES (?,?,?,?,?,?)",
        (status, "new", files_copied, bytes_copied, bytes_total, ended),
    )
    con.commit()
    con.close()


def test_partial_with_files_but_no_bytes_waits_hours(client, db_path):
    # The live loop: files_copied=46 from rsync's checked count, 0 bytes moved.
    _add_job_bytes(db_path, "partial", 60, files_copied=46, bytes_copied=0, bytes_total=5_000_000)
    assert _wait(db_path) is not None
    _add_job_bytes(db_path, "partial", 7 * 60, files_copied=46, bytes_copied=0, bytes_total=5_000_000)
    assert _wait(db_path) is None


def test_partial_that_moved_bytes_retries_after_half_hour(client, db_path):
    _add_job_bytes(db_path, "partial", 31, files_copied=10, bytes_copied=1000, bytes_total=5000)
    assert _wait(db_path) is None


# --- automatic re-index -------------------------------------------------------

import backend.services.music_index as music_index  # noqa: E402
import backend.services.share_browser as share_browser  # noqa: E402


def _set(db_path, key, value):
    con = sqlite3.connect(db_path)
    con.execute(
        "INSERT INTO app_settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
    con.commit()
    con.close()


def _get(db_path, key):
    con = sqlite3.connect(db_path)
    row = con.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    con.close()
    return row[0] if row else None


def _ago(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


class _Reindex:
    """Spies for the re-index path: share reachability, mount state, index_library."""

    def __init__(self, monkeypatch, tmp_path, mounted=False, mount_ok=True, index_raises=None,
                 index_result=None):
        self.index_calls = []
        self.mounts = []
        self.unmounts = []
        self.mounted = mounted
        self.share_mount = str(tmp_path / "music-share")

        async def reachable():
            return True

        async def is_mounted(_mp):
            return self.mounted

        async def mount_share(**kw):
            self.mounts.append(kw["mountpoint"])
            if mount_ok:
                self.mounted = True
            return mount_ok

        async def unmount_share(mp):
            self.unmounts.append(mp)
            self.mounted = False
            return True

        async def index_library(mountpoint, db_path):
            music_index._indexing_state["active"] = True
            self.index_calls.append((mountpoint, db_path))
            music_index._indexing_state["active"] = False
            if index_raises:
                raise index_raises
            return index_result if index_result is not None else {"total_files": 3}

        monkeypatch.setattr(auto_sync, "_is_music_share_reachable", reachable)
        monkeypatch.setattr(share_browser, "is_mounted", is_mounted)
        monkeypatch.setattr(share_browser, "mount_share", mount_share)
        monkeypatch.setattr(share_browser, "unmount_share", unmount_share)
        monkeypatch.setattr(
            share_browser, "get_music_share_config",
            lambda: {"server": "10.15.1.5", "share_name": "music", "share_type": "cifs",
                     "username": "azuser", "password": "pw", "domain": ""},
        )
        monkeypatch.setattr(music_index, "index_library", index_library)
        monkeypatch.setitem(auto_sync._state, "last_reindex_attempt_at", None)
        monkeypatch.setitem(music_index._indexing_state, "active", False)
        monkeypatch.setattr(music_sync, "SHARE_MOUNT", self.share_mount)


def _reindex(db_path):
    return asyncio.run(auto_sync._maybe_reindex_music(db_path))


def test_reindex_runs_on_empty_index_and_unmounts(client, db_path, monkeypatch, tmp_path):
    spy = _Reindex(monkeypatch, tmp_path)
    assert _reindex(db_path) is True
    assert len(spy.index_calls) == 1
    assert spy.mounts == [spy.share_mount]
    assert spy.unmounts == [spy.share_mount]
    assert music_index.get_indexing_status()["active"] is False
    # A finished run is recorded so the next check does not redo it.
    assert _get(db_path, "music_index_last_completed_at") is not None


def test_reindex_runs_when_no_completion_record(client, db_path, monkeypatch, tmp_path):
    # The live Pi: an Aug 11 index cut off at artist 349, with no completion key.
    _add_track(db_path, "/A/x/1.mp3", synced=1)
    spy = _Reindex(monkeypatch, tmp_path)
    assert _reindex(db_path) is True
    assert len(spy.index_calls) == 1


def test_reindex_runs_when_last_index_incomplete(client, db_path, monkeypatch, tmp_path):
    _add_track(db_path, "/A/x/1.mp3", synced=1)
    _set(db_path, "music_index_last_completed_at", _ago(1))
    _set(db_path, "music_index_complete", "false")
    spy = _Reindex(monkeypatch, tmp_path)
    assert _reindex(db_path) is True
    assert len(spy.index_calls) == 1


def test_reindex_runs_when_index_is_stale(client, db_path, monkeypatch, tmp_path):
    _add_track(db_path, "/A/x/1.mp3", synced=1)
    _set(db_path, "music_index_last_completed_at", _ago(25))
    _set(db_path, "music_index_complete", "true")
    spy = _Reindex(monkeypatch, tmp_path)
    assert _reindex(db_path) is True
    assert len(spy.index_calls) == 1


def test_reindex_skipped_when_fresh_and_complete(client, db_path, monkeypatch, tmp_path):
    _add_track(db_path, "/A/x/1.mp3", synced=1)
    _set(db_path, "music_index_last_completed_at", _ago(2))
    _set(db_path, "music_index_complete", "true")
    spy = _Reindex(monkeypatch, tmp_path)
    assert _reindex(db_path) is False
    assert spy.index_calls == []


def test_reindex_backs_off_after_an_attempt(client, db_path, monkeypatch, tmp_path):
    spy = _Reindex(monkeypatch, tmp_path, index_raises=RuntimeError("walk failed"))
    assert _reindex(db_path) is True
    assert _reindex(db_path) is False          # inside the retry window
    assert len(spy.index_calls) == 1
    assert spy.unmounts                        # unmounted even though it failed
    # Once the window has passed it tries again.
    auto_sync._state["last_reindex_attempt_at"] -= auto_sync.MUSIC_REINDEX_RETRY_SEC + 1
    assert _reindex(db_path) is True
    assert len(spy.index_calls) == 2


def test_reindex_releases_claim_when_mount_fails(client, db_path, monkeypatch, tmp_path):
    spy = _Reindex(monkeypatch, tmp_path, mount_ok=False)
    assert _reindex(db_path) is True
    assert spy.index_calls == []
    assert spy.unmounts == []
    assert music_index.get_indexing_status()["active"] is False


def test_reindex_leaves_existing_mount_alone(client, db_path, monkeypatch, tmp_path):
    spy = _Reindex(monkeypatch, tmp_path, mounted=True)
    assert _reindex(db_path) is True
    assert spy.mounts == []
    assert spy.unmounts == []


def test_reindex_skipped_while_sync_or_index_runs(client, db_path, monkeypatch, tmp_path):
    spy = _Reindex(monkeypatch, tmp_path)
    monkeypatch.setitem(music_sync._active_sync, "job_id", 5)
    assert _reindex(db_path) is False
    monkeypatch.setitem(music_sync._active_sync, "job_id", None)
    monkeypatch.setitem(music_index._indexing_state, "active", True)
    assert _reindex(db_path) is False
    assert spy.index_calls == []


def test_reindex_refuses_empty_mount(client, db_path, monkeypatch, tmp_path):
    # index_library deletes every row it does not find; an empty mount would wipe it.
    from backend.config import settings
    spy = _Reindex(monkeypatch, tmp_path, mounted=True)
    empty = tmp_path / "share"
    empty.mkdir()
    monkeypatch.setattr(music_sync, "SHARE_MOUNT", str(empty))
    monkeypatch.setattr(settings, "dev_mode", False)
    assert _reindex(db_path) is True
    assert spy.index_calls == []
    assert music_index.get_indexing_status()["active"] is False


def test_reindex_incomplete_run_is_not_recorded_as_done(client, db_path, monkeypatch, tmp_path):
    # index_library leaves the completed-at stamp unset when its walk is cut off;
    # auto_sync must not write it on its behalf.
    spy = _Reindex(monkeypatch, tmp_path, index_result={"complete": False, "total_files": 50})
    assert _reindex(db_path) is True
    assert len(spy.index_calls) == 1
    assert _get(db_path, "music_index_last_completed_at") is None
    assert auto_sync._state["last_action"] == "music re-index incomplete (50 files)"
    assert music_index.get_indexing_status()["active"] is False
