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
