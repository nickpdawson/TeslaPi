"""Dashcam auto-purge: delete only what is provably on the NAS, oldest first, and
never hand the drive back to the car while it is still mounted here."""

import asyncio
import os

import pytest

import backend.services.cam_purge as cp
import backend.services.dashcam_archive as da


def _clip(root, event_type, event_dir, name, data=b"x" * 10, mtime=1_700_000_000):
    d = root / event_type / event_dir
    d.mkdir(parents=True, exist_ok=True)
    f = d / name
    f.write_bytes(data)
    os.utime(f, (mtime, mtime))
    return f


def _event(cam, nas, event_type, event_dir, names=("a-front.mp4", "event.json"), **kw):
    for n in names:
        _clip(cam / "TeslaCam", event_type, event_dir, n, **kw)
        _clip(nas, event_type, event_dir, n, **kw)
    return {(event_type, event_dir, n) for n in names}


def test_only_fully_archived_matching_events_are_candidates(tmp_path):
    cam, nas = tmp_path / "cam", tmp_path / "nas"
    archived = set()
    archived |= _event(cam, nas, "SavedClips", "2026-06-01_10-00-00")
    archived |= _event(cam, nas, "EncryptedClips/SentryClips", "2026-10-01_10-00-00")

    # Not recorded as archived (one file missing from the DB set).
    _event(cam, nas, "SentryClips", "2026-06-02_10-00-00")
    archived.add(("SentryClips", "2026-06-02_10-00-00", "a-front.mp4"))

    # Recorded, but the NAS copy is short.
    archived |= _event(cam, nas, "SavedClips", "2026-06-03_10-00-00")
    (nas / "SavedClips" / "2026-06-03_10-00-00" / "a-front.mp4").write_bytes(b"x" * 3)

    # Recorded, but the NAS copy has a different mtime (a different file).
    archived |= _event(cam, nas, "SavedClips", "2026-06-04_10-00-00")
    os.utime(nas / "SavedClips" / "2026-06-04_10-00-00" / "a-front.mp4", (1, 1))

    # Recorded, but missing on the NAS altogether.
    archived |= _event(cam, nas, "SavedClips", "2026-06-05_10-00-00")
    (nas / "SavedClips" / "2026-06-05_10-00-00" / "event.json").unlink()

    # RecentClips is the car's buffer: never a candidate even if "archived".
    _clip(cam / "TeslaCam", "EncryptedClips/RecentClips", "x", "r.mp4")
    archived.add(("EncryptedClips/RecentClips", "x", "r.mp4"))

    got = cp.verified_events(str(cam), str(nas), archived)
    assert sorted((e["event_type"], e["event_dir"]) for e in got) == [
        ("EncryptedClips/SentryClips", "2026-10-01_10-00-00"),
        ("SavedClips", "2026-06-01_10-00-00"),
    ]
    assert all(e["bytes"] == 20 for e in got)


def test_pick_events_takes_oldest_until_target():
    events = [
        {"event_dir": "2026-09-01_00-00-00", "bytes": 10},
        {"event_dir": "2026-06-01_00-00-00", "bytes": 10},
        {"event_dir": "2026-07-01_00-00-00", "bytes": 10},
    ]
    # 100 total, 15 free: target 30 free -> need 15 more -> two oldest events.
    picked = cp.pick_events(events, free_bytes=15, total_bytes=100)
    assert [e["event_dir"] for e in picked] == ["2026-06-01_00-00-00", "2026-07-01_00-00-00"]
    assert cp.pick_events(events, free_bytes=40, total_bytes=100) == []


def test_needs_purge_threshold():
    assert cp.needs_purge({"free_bytes": 19, "total_bytes": 100})
    assert not cp.needs_purge({"free_bytes": 20, "total_bytes": 100})
    assert not cp.needs_purge({"free_bytes": None, "total_bytes": None})


def test_delete_event_removes_files_and_dir(tmp_path):
    cam, nas = tmp_path / "cam", tmp_path / "nas"
    archived = _event(cam, nas, "SavedClips", "e1")
    [ev] = cp.verified_events(str(cam), str(nas), archived)
    assert cp.delete_event(str(cam), str(nas), archived, ev) == 20
    assert not (cam / "TeslaCam" / "SavedClips" / "e1").exists()
    assert (nas / "SavedClips" / "e1" / "a-front.mp4").exists()


def test_delete_event_rechecks_and_keeps_a_changed_file(tmp_path):
    cam, nas = tmp_path / "cam", tmp_path / "nas"
    archived = _event(cam, nas, "SavedClips", "e1", names=("a.mp4", "b.mp4"))
    [ev] = cp.verified_events(str(cam), str(nas), archived)
    ev["files"] = ["a.mp4", "b.mp4"]
    (nas / "SavedClips" / "e1" / "b.mp4").unlink()   # NAS copy vanished after the scan
    assert cp.delete_event(str(cam), str(nas), archived, ev) == 10
    assert (cam / "TeslaCam" / "SavedClips" / "e1" / "b.mp4").exists()


class _R:
    def __init__(self, rc=0, out="", err=""):
        self.returncode, self.stdout, self.stderr = rc, out, err


def _fake_runner(monkeypatch, rcs):
    calls = []

    async def run(cmd, args, timeout=None):
        calls.append((cmd, args))
        key = args[0] if cmd == "bash" else cmd
        return rcs.get(key, _R())

    monkeypatch.setattr(cp.script_runner, "run", run)
    return calls


def test_gadget_disable_failure_deletes_nothing(monkeypatch):
    calls = _fake_runner(monkeypatch, {cp.music_sync.GADGET_DISABLE: _R(1)})

    async def released(*a, **k):
        return True
    monkeypatch.setattr(cp.music_sync, "_ensure_image_unmounted", released)

    with pytest.raises(RuntimeError, match="gadget disable failed"):
        asyncio.run(cp._delete_with_gadget_down([{"bytes": 1}], set()))
    assert [c for c in calls if c[0] in ("losetup", "mount")] == []


def test_unreleased_image_keeps_gadget_down(monkeypatch):
    calls = _fake_runner(monkeypatch, {"losetup": _R(0, "/dev/loop5\n")})

    async def fsck_ok(dev):
        return True

    async def not_released(*a, **k):
        return False
    monkeypatch.setattr(cp, "_fsck", fsck_ok)
    monkeypatch.setattr(cp.music_sync, "_ensure_image_unmounted", not_released)
    monkeypatch.setattr(cp, "delete_event", lambda *a: 0)

    with pytest.raises(RuntimeError, match="left offline"):
        asyncio.run(cp._delete_with_gadget_down([{"bytes": 1}], set()))
    assert ("bash", [cp.music_sync.GADGET_ENABLE]) not in calls


def test_failed_fsck_deletes_nothing_and_restores_gadget(monkeypatch):
    calls = _fake_runner(monkeypatch, {"losetup": _R(0, "/dev/loop5\n")})

    async def fsck_bad(dev):
        return False

    async def released(*a, **k):
        return True
    deleted = []
    monkeypatch.setattr(cp, "_fsck", fsck_bad)
    monkeypatch.setattr(cp.music_sync, "_ensure_image_unmounted", released)
    monkeypatch.setattr(cp, "delete_event", lambda *a: deleted.append(a) or 0)

    with pytest.raises(RuntimeError, match="check failed"):
        asyncio.run(cp._delete_with_gadget_down([{"bytes": 1}], set()))
    assert deleted == []
    assert ("bash", [cp.music_sync.GADGET_ENABLE]) in calls


def test_purge_toggle_persists(client, db_path):
    import backend.services.auto_sync as auto_sync
    client.put("/api/auto-sync/config", json={"purge_enabled": False})
    body = client.get("/api/auto-sync/status").json()
    assert body["purge_enabled"] is False
    assert "last_purge" in body
    auto_sync._state["purge_enabled"] = True
    asyncio.run(auto_sync.load_persisted())
    assert auto_sync._state["purge_enabled"] is False
    client.put("/api/auto-sync/config", json={"purge_enabled": True})


def test_purge_blocks_archive_and_music_starts(monkeypatch, db_path, client):
    import backend.services.music_sync as ms
    monkeypatch.setitem(da.purge_active, "running", True)
    with pytest.raises(RuntimeError, match="being freed"):
        asyncio.run(da.start_archive())
    with pytest.raises(RuntimeError, match="being freed"):
        asyncio.run(ms.start_sync([], "new", db_path))
