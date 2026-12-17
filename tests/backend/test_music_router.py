"""Tests for music router helpers (idle-unmount safety, gadget wiring)."""


def test_should_unmount_idle_never_while_sync_active():
    # 2g: the idle timer and a sync share the same mountpoint (/mnt/music_share).
    # Unmounting while a sync runs would umount -l the source out from under rsync.
    from backend.routers.music import _should_unmount_idle, MOUNT_IDLE_TIMEOUT

    over = MOUNT_IDLE_TIMEOUT + 1
    under = MOUNT_IDLE_TIMEOUT - 1
    # idle long enough, no sync -> unmount
    assert _should_unmount_idle(over, sync_active=False) is True
    # idle long enough BUT a sync is active -> never unmount (the safety property)
    assert _should_unmount_idle(over, sync_active=True) is False
    # not idle yet -> don't unmount regardless
    assert _should_unmount_idle(under, sync_active=False) is False
    assert _should_unmount_idle(under, sync_active=True) is False


def test_gadget_toggle_uses_installed_scripts():
    # 2b: the old relative run/enable_gadget.sh was never installed under /opt/teslapi,
    # so /gadget/toggle failed 100% on a real device. It must use the same installed,
    # proven scripts the sync path uses.
    from backend.routers import gadget
    from backend.services import music_sync

    assert gadget.GADGET_ENABLE == "/opt/teslapi/deploy/teslapi-gadget-enable.sh"
    assert gadget.GADGET_DISABLE == "/opt/teslapi/deploy/teslapi-gadget-disable.sh"
    # and they agree with the sync path (unified gadget implementation)
    assert gadget.GADGET_ENABLE == music_sync.GADGET_ENABLE
    assert gadget.GADGET_DISABLE == music_sync.GADGET_DISABLE


def test_should_unmount_idle_never_while_indexing():
    # The idle timer used to unmount /mnt/music_share ~5 min into a re-index,
    # which stopped the live index at artist ~350.
    from backend.routers.music import _should_unmount_idle, MOUNT_IDLE_TIMEOUT

    over = MOUNT_IDLE_TIMEOUT + 1
    assert _should_unmount_idle(over, sync_active=False, indexing_active=True) is False
    assert _should_unmount_idle(over, sync_active=True, indexing_active=True) is False
    assert _should_unmount_idle(MOUNT_IDLE_TIMEOUT - 1, False, indexing_active=True) is False
    assert _should_unmount_idle(over, False, indexing_active=False) is True


def _fake_sleep_factory(on_tick):
    calls = {"n": 0}

    async def fake_sleep(_seconds):
        calls["n"] += 1
        on_tick(calls["n"])
        if calls["n"] > 20:
            raise AssertionError("scheduler never finished")

    return fake_sleep, calls


def test_schedule_unmount_defers_while_indexing(monkeypatch):
    import asyncio
    from backend.routers import music
    from backend.services import music_index, share_browser

    status = {"active": True}
    unmounted = []

    def on_tick(n):
        if n == 3:
            status["active"] = False  # indexing finishes on the 3rd poll
            music._last_mount_access = 0  # and the share has been idle a long time

    fake_sleep, calls = _fake_sleep_factory(on_tick)
    monkeypatch.setattr(music.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(music_index, "get_indexing_status", lambda: dict(status))
    monkeypatch.setattr(music.music_sync, "_active_sync", {"job_id": None})

    async def is_mounted(_mp):
        return True

    async def unmount(mp):
        unmounted.append((calls["n"], mp))

    monkeypatch.setattr(share_browser, "is_mounted", is_mounted)
    monkeypatch.setattr(share_browser, "unmount_share", unmount)
    music._last_mount_access = 0  # idle far past the timeout from the start

    asyncio.run(music._schedule_unmount())

    # never unmounted during ticks 1-2 (indexing), unmounted once it was idle
    assert unmounted == [(3, music.MUSIC_SHARE_MOUNT)]


def test_schedule_unmount_bumps_idle_window_while_indexing(monkeypatch):
    import asyncio
    import time
    from backend.routers import music
    from backend.services import music_index, share_browser

    seen = []

    def on_tick(n):
        if n == 2:
            seen.append(music._last_mount_access)
            raise asyncio.CancelledError

    fake_sleep, _ = _fake_sleep_factory(on_tick)
    monkeypatch.setattr(music.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(music_index, "get_indexing_status", lambda: {"active": True})
    monkeypatch.setattr(music.music_sync, "_active_sync", {"job_id": None})

    async def unmount(_mp):
        raise AssertionError("must not unmount while indexing")

    monkeypatch.setattr(share_browser, "unmount_share", unmount)
    music._last_mount_access = 0
    before = time.time()
    try:
        asyncio.run(music._schedule_unmount())
    except asyncio.CancelledError:
        pass
    assert seen and seen[0] >= before


def test_run_index_logs_failure_and_refreshes_access(monkeypatch, caplog):
    import asyncio
    import time
    from backend.routers import music
    from backend.services import music_index

    async def boom(_mp, _db):
        await asyncio.sleep(0)
        raise RuntimeError("share root unreadable")

    monkeypatch.setattr(music_index, "index_library", boom)
    music._last_mount_access = 0
    before = time.time()
    with caplog.at_level("ERROR"):
        asyncio.run(music._run_index("/mnt/music_share"))  # must not raise
    assert "Music index failed" in caplog.text
    assert music._last_mount_access >= before


def test_run_index_keeps_mount_fresh_during_index(monkeypatch):
    import asyncio
    import time
    from backend.routers import music
    from backend.services import music_index

    observed = []

    async def slow_index(_mp, _db):
        music._last_mount_access = 0  # pretend the share went idle long ago
        await asyncio.sleep(0)       # let the keepalive run
        await asyncio.sleep(0)
        observed.append(music._last_mount_access)
        return {"complete": True}

    monkeypatch.setattr(music_index, "index_library", slow_index)
    monkeypatch.setattr(music, "UNMOUNT_POLL_SECONDS", 0)
    before = time.time()
    asyncio.run(music._run_index("/mnt/music_share"))
    assert observed and observed[0] >= before


def test_schedule_unmount_rechecks_after_is_mounted(monkeypatch):
    # is_mounted awaits; an index can start in that window. The unmount must be
    # skipped if it did, or the share vanishes under the new index.
    import asyncio
    from backend.routers import music
    from backend.services import music_index, share_browser

    status = {"active": False}
    unmounted = []

    def on_tick(n):
        if n == 3:
            raise asyncio.CancelledError

    fake_sleep, _ = _fake_sleep_factory(on_tick)
    monkeypatch.setattr(music.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(music_index, "get_indexing_status", lambda: dict(status))
    monkeypatch.setattr(music.music_sync, "_active_sync", {"job_id": None})

    async def is_mounted(_mp):
        status["active"] = True  # indexing starts while this await is pending
        return True

    async def unmount(mp):
        unmounted.append(mp)

    monkeypatch.setattr(share_browser, "is_mounted", is_mounted)
    monkeypatch.setattr(share_browser, "unmount_share", unmount)
    music._last_mount_access = 0
    try:
        asyncio.run(music._schedule_unmount())
    except asyncio.CancelledError:
        pass
    assert unmounted == []


def _delete_env(monkeypatch):
    """Run delete_local_music's real path with every external command recorded."""
    from backend.config import settings
    from backend.routers import music
    from backend.services import script_runner

    monkeypatch.setattr(settings, "dev_mode", False)
    monkeypatch.setattr(music.music_sync, "_active_sync", {"job_id": None})
    monkeypatch.setattr(music.dashcam_archive, "purge_active", {"running": False})
    calls = []

    class Result:
        returncode = 0
        stderr = ""

    async def run(cmd, args, timeout=None):
        calls.append((cmd, list(args)))
        return Result()

    monkeypatch.setattr(script_runner, "run", run)
    return music, calls


def test_delete_local_music_refuses_during_cam_purge(monkeypatch):
    import asyncio
    import pytest
    from fastapi import HTTPException

    music, calls = _delete_env(monkeypatch)
    music.dashcam_archive.purge_active["running"] = True

    with pytest.raises(HTTPException) as exc:
        asyncio.run(music.delete_local_music(music.DeleteLocalRequest(path="Music/A")))
    assert exc.value.status_code == 409
    assert "Dashcam space is being freed" in exc.value.detail
    assert calls == []  # gadget never touched


def test_delete_local_music_leaves_gadget_off_if_purge_starts(monkeypatch):
    # A purge that starts while delete waits for the image lock owns the gadget;
    # delete must not re-enable it during the purge's read-write window.
    import asyncio
    import pytest
    from fastapi import HTTPException

    music, calls = _delete_env(monkeypatch)
    from backend.services import script_runner
    recorder = script_runner.run

    async def run(cmd, args, timeout=None):
        result = await recorder(cmd, args, timeout=timeout)
        if list(args) == [music.music_sync.GADGET_DISABLE]:
            music.dashcam_archive.purge_active["running"] = True
        return result

    monkeypatch.setattr(script_runner, "run", run)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(music.delete_local_music(music.DeleteLocalRequest(path="Music/A")))
    assert exc.value.status_code == 409
    assert ("bash", [music.music_sync.GADGET_DISABLE]) in calls
    assert ("bash", [music.music_sync.GADGET_ENABLE]) not in calls
    assert not any(c[0] == "mount" for c in calls)
