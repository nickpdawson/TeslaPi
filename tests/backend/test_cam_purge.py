"""Dashcam auto-purge: delete only what is provably on the NAS, oldest first, and
never hand the drive back to the car while it is still mounted here."""

import asyncio
import os

import pytest

import backend.services.cam_purge as cp
import backend.services.dashcam_archive as da


@pytest.fixture(autouse=True)
def fresh_gadget_lock(monkeypatch):
    # asyncio.Lock binds to the first loop that waits on it; each test gets its own.
    monkeypatch.setattr(da, "gadget_lock", asyncio.Lock())


@pytest.fixture(autouse=True)
def hold_file(tmp_path, monkeypatch):
    p = tmp_path / "run" / "gadget-hold"
    monkeypatch.setattr(cp, "GADGET_HOLD_FILE", str(p))
    return p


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


def _snap(nas, chosen):
    kept, snap = asyncio.run(cp.snapshot_nas(str(nas), chosen))
    return kept, snap


def test_delete_event_removes_files_and_dir(tmp_path):
    cam, nas = tmp_path / "cam", tmp_path / "nas"
    archived = _event(cam, nas, "SavedClips", "e1")
    [ev] = cp.verified_events(str(cam), str(nas), archived)
    _, snap = _snap(nas, [ev])
    assert cp.delete_event(str(cam), archived, snap, ev) == 20
    assert not (cam / "TeslaCam" / "SavedClips" / "e1").exists()
    assert (nas / "SavedClips" / "e1" / "a-front.mp4").exists()


def test_delete_event_never_touches_the_nas(tmp_path):
    """M4: with the gadget down the NAS may be hung; the delete uses the snapshot."""
    import shutil
    cam, nas = tmp_path / "cam", tmp_path / "nas"
    archived = _event(cam, nas, "SavedClips", "e1")
    [ev] = cp.verified_events(str(cam), str(nas), archived)
    _, snap = _snap(nas, [ev])
    shutil.rmtree(nas)   # share gone after the snapshot: no read may block on it
    assert cp.delete_event(str(cam), archived, snap, ev) == 20


def test_delete_event_keeps_file_missing_from_snapshot(tmp_path):
    cam, nas = tmp_path / "cam", tmp_path / "nas"
    archived = _event(cam, nas, "SavedClips", "e1", names=("a.mp4", "b.mp4"))
    [ev] = cp.verified_events(str(cam), str(nas), archived)
    ev["files"] = ["a.mp4", "b.mp4"]
    _, snap = _snap(nas, [ev])
    del snap[("SavedClips", "e1", "b.mp4")]
    assert cp.delete_event(str(cam), archived, snap, ev) == 0
    # a.mp4 matched, but the event is kept whole: nothing is removed.
    assert (cam / "TeslaCam" / "SavedClips" / "e1" / "a.mp4").exists()
    assert (cam / "TeslaCam" / "SavedClips" / "e1" / "b.mp4").exists()


def test_delete_event_keeps_same_size_and_mtime_but_different_bytes(tmp_path):
    """M2: a torn copy with the right size and mtime must not count as verified."""
    cam, nas = tmp_path / "cam", tmp_path / "nas"
    big = os.urandom(300 * 1024)
    archived = _event(cam, nas, "SavedClips", "e1", names=("a.mp4",), data=big)
    nas_file = nas / "SavedClips" / "e1" / "a.mp4"
    torn = bytearray(big)
    torn[-5] ^= 0xFF                      # last 64 KiB differs
    nas_file.write_bytes(bytes(torn))
    os.utime(nas_file, (1_700_000_000, 1_700_000_000))
    [ev] = cp.verified_events(str(cam), str(nas), archived)   # metadata says "same"
    _, snap = _snap(nas, [ev])
    assert cp.delete_event(str(cam), archived, snap, ev) == 0
    assert (cam / "TeslaCam" / "SavedClips" / "e1" / "a.mp4").exists()


def test_fingerprint_head_tail_and_small_files(tmp_path):
    f = tmp_path / "f"
    data = os.urandom(cp.HASH_CHUNK * 3)
    f.write_bytes(data)
    size, _, head, tail = cp.fingerprint(str(f))
    assert size == len(data) and head != tail
    # A change in the middle is outside both windows (documented limit).
    mid = bytearray(data)
    mid[len(data) // 2] ^= 1
    f.write_bytes(bytes(mid))
    assert cp.fingerprint(str(f))[2:] == (head, tail)
    # Small files are hashed whole, so a change anywhere is caught.
    small = tmp_path / "s"
    small.write_bytes(b"a" * 1000)
    h1 = cp.fingerprint(str(small))
    small.write_bytes(b"a" * 500 + b"b" + b"a" * 499)
    assert cp.fingerprint(str(small))[2] != h1[2]


def test_snapshot_drops_unreadable_events(tmp_path):
    cam, nas = tmp_path / "cam", tmp_path / "nas"
    archived = _event(cam, nas, "SavedClips", "e1")
    archived |= _event(cam, nas, "SavedClips", "e2")
    evs = sorted(cp.verified_events(str(cam), str(nas), archived), key=lambda e: e["event_dir"])
    (nas / "SavedClips" / "e1" / "event.json").unlink()
    kept, snap = _snap(nas, evs)
    assert [e["event_dir"] for e in kept] == ["e2"]
    assert all(k[1] == "e2" for k in snap)


def test_snapshot_stops_on_a_hung_share(tmp_path, monkeypatch):
    import time
    monkeypatch.setattr(cp, "NAS_SNAPSHOT_TIMEOUT_SEC", 0.05)
    calls = []

    def slow(nas_root, ev):
        calls.append(ev["event_dir"])
        if ev["event_dir"] == "e2":
            time.sleep(0.3)
        return {f: (1, 0.0, "h", "t") for f in ev["files"]}
    monkeypatch.setattr(cp, "snapshot_event", slow)
    evs = [{"event_type": "SavedClips", "event_dir": d, "files": ["a"]} for d in ("e1", "e2", "e3")]
    kept, _ = asyncio.run(cp.snapshot_nas("/nas", evs))
    assert [e["event_dir"] for e in kept] == ["e1"]
    assert calls == ["e1", "e2"]   # e3 never read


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
        asyncio.run(cp._delete_with_gadget_down([{"bytes": 1}], set(), {}))
    assert [c for c in calls if c[0] in ("losetup", "mount")] == []


def test_unreleased_image_keeps_gadget_down(monkeypatch, hold_file):
    calls = _fake_runner(monkeypatch, {"losetup": _R(0, "/dev/loop5\n")})

    async def fsck_ok(dev):
        return cp.FSCK_OK

    async def not_released(*a, **k):
        return False
    monkeypatch.setattr(cp, "_fsck", fsck_ok)
    monkeypatch.setattr(cp.music_sync, "_ensure_image_unmounted", not_released)
    monkeypatch.setattr(cp, "delete_event", lambda *a: 0)

    with pytest.raises(RuntimeError, match="left offline"):
        asyncio.run(cp._delete_with_gadget_down([{"bytes": 1}], set(), {}))
    assert ("bash", [cp.music_sync.GADGET_ENABLE]) not in calls
    # The hold stops every other path (music sync, lock chime, startup) enabling it.
    assert "could not be unmounted" in hold_file.read_text()


def test_fsck_not_run_deletes_nothing_and_restores_gadget(monkeypatch, hold_file):
    calls = _fake_runner(monkeypatch, {"losetup": _R(0, "/dev/loop5\n")})

    async def fsck_bad(dev):
        return cp.FSCK_NOT_RUN

    async def released(*a, **k):
        return True
    deleted = []
    monkeypatch.setattr(cp, "_fsck", fsck_bad)
    monkeypatch.setattr(cp.music_sync, "_ensure_image_unmounted", released)
    monkeypatch.setattr(cp, "delete_event", lambda *a: deleted.append(a) or 0)

    with pytest.raises(RuntimeError, match="check failed"):
        asyncio.run(cp._delete_with_gadget_down([{"bytes": 1}], set(), {}))
    assert deleted == []
    assert ("bash", [cp.music_sync.GADGET_ENABLE]) in calls
    assert not hold_file.exists()


def test_fsck_killed_keeps_gadget_down_and_holds(monkeypatch, hold_file):
    """M3: a half-repaired filesystem never goes back to the car."""
    calls = _fake_runner(monkeypatch, {"losetup": _R(0, "/dev/loop5\n")})

    async def fsck_killed(dev):
        assert hold_file.exists()      # set BEFORE fsck, so a crash mid-fsck keeps it
        return cp.FSCK_UNSAFE

    released = []

    async def release(*a, **k):
        released.append(k.get("image"))
        return True
    deleted = []
    monkeypatch.setattr(cp, "_fsck", fsck_killed)
    monkeypatch.setattr(cp.music_sync, "_ensure_image_unmounted", release)
    monkeypatch.setattr(cp, "delete_event", lambda *a: deleted.append(a) or 0)

    with pytest.raises(RuntimeError, match="half-repaired"):
        asyncio.run(cp._delete_with_gadget_down([{"bytes": 1}], set(), {}))
    assert deleted == []
    assert released == [da.CAM_IMAGE]                     # loop detached cleanly
    assert ("bash", [cp.music_sync.GADGET_ENABLE]) not in calls
    assert "mid-repair" in hold_file.read_text()


def test_clean_fsck_clears_its_hold_and_enables(monkeypatch, hold_file):
    calls = _fake_runner(monkeypatch, {"losetup": _R(0, "/dev/loop5\n")})

    async def fsck_ok(dev):
        return cp.FSCK_OK

    async def released(*a, **k):
        return True
    monkeypatch.setattr(cp, "_fsck", fsck_ok)
    monkeypatch.setattr(cp.music_sync, "_ensure_image_unmounted", released)
    monkeypatch.setattr(cp, "delete_event", lambda *a: 5)
    events, freed, enable_error = asyncio.run(cp._delete_with_gadget_down([{"bytes": 5}], set(), {}))
    assert (events, freed, enable_error) == (1, 5, None)
    assert not hold_file.exists()
    assert ("bash", [cp.music_sync.GADGET_ENABLE]) in calls


@pytest.mark.parametrize("fstype,res,expected", [
    ("vfat", _R(0), cp.FSCK_OK),
    ("exfat", _R(1), cp.FSCK_OK),
    ("vfat", _R(2), cp.FSCK_NOT_RUN),             # dosfsck usage error: image untouched
    ("weird", _R(0), cp.FSCK_NOT_RUN),            # never ran
    ("exfat", _R(4), cp.FSCK_UNSAFE),             # errors left uncorrected
    ("exfat", _R(2), cp.FSCK_UNSAFE),
    ("vfat", _R(-9), cp.FSCK_UNSAFE),             # killed by a signal (OOM)
])
def test_fsck_result_classes(monkeypatch, fstype, res, expected):
    async def run(cmd, args, timeout=None):
        return _R(0, fstype) if cmd == "blkid" else res
    monkeypatch.setattr(cp.script_runner, "run", run)
    assert asyncio.run(cp._fsck("/dev/loop5")) == expected


def test_fsck_timeout_is_unsafe_but_missing_binary_is_not(monkeypatch):
    timed_out = _R(-1)
    timed_out.timed_out = True
    missing = _R(-1, err="Script not found: fsck.vfat")
    missing.timed_out = False
    for res, expected in ((timed_out, cp.FSCK_UNSAFE), (missing, cp.FSCK_NOT_RUN)):
        async def run(cmd, args, timeout=None, res=res):
            return _R(0, "vfat") if cmd == "blkid" else res
        monkeypatch.setattr(cp.script_runner, "run", run)
        assert asyncio.run(cp._fsck("/dev/loop5")) == expected


def test_run_skips_while_hold_is_set(monkeypatch, hold_file):
    from backend.config import settings
    monkeypatch.setattr(settings, "dev_mode", False)
    monkeypatch.setitem(da.cam_space, "free_bytes", 1)
    monkeypatch.setitem(da.cam_space, "total_bytes", 100)
    hold_file.parent.mkdir(parents=True)
    hold_file.write_text("cam fsck was killed")

    async def boom(*a, **k):
        raise AssertionError("purge must not start while held")
    monkeypatch.setattr(cp, "_purge", boom)
    out = asyncio.run(cp.run())
    assert "held offline" in out["error"]


def test_nas_unreadable_means_gadget_never_goes_down(monkeypatch, tmp_path):
    """M4: the NAS is read before the gadget is touched; failure stops there."""
    calls = _fake_runner(monkeypatch, {})

    async def no_mount():
        return False

    async def released(*a, **k):
        return True

    async def archived_set(db):
        return set()
    ev = {"event_type": "SavedClips", "event_dir": "e1", "files": ["a.mp4"], "bytes": 10}
    monkeypatch.setattr(cp, "_mount_nas", no_mount)
    monkeypatch.setattr(cp, "_archived_set", archived_set)
    monkeypatch.setattr(cp.music_sync, "_ensure_image_unmounted", released)
    monkeypatch.setattr(cp, "verified_events", lambda *a: [ev])
    monkeypatch.setattr(cp.os, "statvfs", lambda p: type("S", (), {"f_bavail": 1, "f_frsize": 1, "f_blocks": 100})())
    monkeypatch.setattr(da, "ARCHIVE_MOUNT", str(tmp_path / "nas-missing"))

    asyncio.run(cp._purge("unused.db"))
    assert ("bash", [cp.music_sync.GADGET_DISABLE]) not in calls
    assert "nothing deleted" in cp.last_purge["error"]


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


# --- H1: manual gadget-toggling endpoints refuse during a purge ----------------------

def test_gadget_toggle_refused_during_purge(client, monkeypatch):
    monkeypatch.setitem(da.purge_active, "running", True)
    for enabled in (True, False):
        r = client.post("/api/gadget/toggle", json={"enabled": enabled})
        assert r.status_code == 409
        assert "being freed" in r.json()["detail"]


def test_gadget_toggle_allowed_otherwise(client):
    assert client.post("/api/gadget/toggle", json={"enabled": True}).status_code == 200


def test_lock_chime_endpoints_refused_during_purge(client, monkeypatch):
    monkeypatch.setitem(da.purge_active, "running", True)
    wav = b"RIFF\x00\x00\x00\x00WAVEfmt "
    r = client.post("/api/customization/lock-chime", files={"file": ("c.wav", wav, "audio/wav")})
    assert r.status_code == 409
    assert client.delete("/api/customization/lock-chime").status_code == 409


def test_lock_chime_upload_allowed_otherwise(client):
    wav = b"RIFF\x00\x00\x00\x00WAVEfmt "
    r = client.post("/api/customization/lock-chime", files={"file": ("c.wav", wav, "audio/wav")})
    assert r.status_code == 200


def _video_setup(client, monkeypatch, tmp_path):
    from pathlib import Path
    from backend.config import settings
    import backend.routers.dashcam as dash
    nas = tmp_path / "nas"
    clip = nas / "SavedClips" / "e1" / "x-front.mp4"
    clip.parent.mkdir(parents=True)
    clip.write_bytes(b"0123456789")
    cam = tmp_path / "cam" / "TeslaCam"
    (cam / "SavedClips" / "e2").mkdir(parents=True)
    (cam / "SavedClips" / "e2" / "y-front.mp4").write_bytes(b"live")

    async def archive_root():
        return Path(nas)
    monkeypatch.setattr(dash, "_ensure_archive_mounted", archive_root)
    monkeypatch.setattr(dash, "TESLACAM_ROOT", cam)
    monkeypatch.setattr(settings, "dev_mode", False)


def test_video_cam_fallback_refused_during_purge(client, monkeypatch, tmp_path):
    _video_setup(client, monkeypatch, tmp_path)
    assert client.get("/api/dashcam/video/SavedClips/e2/y-front.mp4").status_code == 200
    monkeypatch.setitem(da.purge_active, "running", True)
    r = client.get("/api/dashcam/video/SavedClips/e2/y-front.mp4")
    assert r.status_code == 409
    # Clips on the NAS still play during a purge.
    assert client.get("/api/dashcam/video/SavedClips/e1/x-front.mp4").status_code == 200


def test_video_inverted_range_is_416(client, monkeypatch, tmp_path):
    """L4: bytes=8-3 used to produce a negative Content-Length."""
    _video_setup(client, monkeypatch, tmp_path)
    url = "/api/dashcam/video/SavedClips/e1/x-front.mp4"
    r = client.get(url, headers={"Range": "bytes=8-3"})
    assert r.status_code == 416
    assert r.headers.get("content-range") == "bytes */10"
    r = client.get(url, headers={"Range": "bytes=2-5"})
    assert r.status_code == 206
    assert r.content == b"2345"
    assert r.headers["content-length"] == "4"


# --- M5: startup gadget recovery ------------------------------------------------------

def _recovery(monkeypatch, tmp_path, mounted=False, detach_ok=True, bound_after=True):
    import backend.main as main
    gadget = tmp_path / "gadget"
    backing = tmp_path / "backing"
    backing.mkdir(parents=True)
    (backing / "cam_disk.bin").write_bytes(b"\0")
    (backing / "music_disk.bin").write_bytes(b"\0")
    calls = []

    async def run(cmd, args, timeout=None):
        calls.append((cmd, args))
        if cmd == "bash" and args == [cp.music_sync.GADGET_ENABLE] and bound_after:
            gadget.mkdir(exist_ok=True)
            (gadget / "UDC").write_text("fe980000.usb\n")
        return _R()
    detached = []

    async def detach(ctx, image):
        detached.append(image)
        return detach_ok
    monkeypatch.setattr(cp.script_runner, "run", run)
    monkeypatch.setattr(cp.music_sync, "_path_mount_state", lambda m: mounted)
    monkeypatch.setattr(cp.music_sync, "_detach_image_loops", detach)
    out = asyncio.run(main.recover_gadget_on_startup(
        gadget_dir=str(gadget), backing_dir=str(backing),
    ))
    return out, calls, detached, gadget


def test_recovery_enables_when_all_images_released(monkeypatch, tmp_path):
    out, calls, detached, _ = _recovery(monkeypatch, tmp_path)
    assert out == "enabled"
    assert ("bash", [cp.music_sync.GADGET_ENABLE]) in calls
    assert len(detached) == 2          # stale loops cleared on both present images


def test_recovery_leaves_a_bound_gadget_alone(monkeypatch, tmp_path):
    import backend.main as main
    g = tmp_path / "g"
    g.mkdir()
    (g / "UDC").write_text("fe980000.usb\n")
    monkeypatch.setattr(cp.script_runner, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    assert asyncio.run(main.recover_gadget_on_startup(gadget_dir=str(g))) == "bound"


def test_recovery_refuses_while_an_image_is_mounted(monkeypatch, tmp_path):
    for state in (True, None):    # mounted, or can't tell
        out, calls, detached, _ = _recovery(monkeypatch, tmp_path / str(state), mounted=state)
        assert out == "busy"
        assert ("bash", [cp.music_sync.GADGET_ENABLE]) not in calls
        assert detached == []      # never detach a loop under a live mount


def test_recovery_refuses_when_a_loop_wont_detach(monkeypatch, tmp_path):
    out, calls, _, _ = _recovery(monkeypatch, tmp_path, detach_ok=False)
    assert out == "busy"
    assert ("bash", [cp.music_sync.GADGET_ENABLE]) not in calls


def test_recovery_respects_the_hold(monkeypatch, tmp_path, hold_file):
    hold_file.parent.mkdir(parents=True)
    hold_file.write_text("cam fsck was killed")
    out, calls, detached, _ = _recovery(monkeypatch, tmp_path)
    assert out == "held"
    assert calls == [] and detached == []


def test_recovery_tears_down_a_configured_but_unbound_gadget(monkeypatch, tmp_path):
    (tmp_path / "gadget").mkdir()
    (tmp_path / "gadget" / "UDC").write_text("\n")
    out, calls, _, _ = _recovery(monkeypatch, tmp_path)
    assert out == "enabled"
    assert calls.index(("bash", [cp.music_sync.GADGET_DISABLE])) < calls.index(
        ("bash", [cp.music_sync.GADGET_ENABLE]))


def test_recovery_reports_failure_when_nothing_binds(monkeypatch, tmp_path):
    out, _, _, _ = _recovery(monkeypatch, tmp_path, bound_after=False)
    assert out == "failed"


# --- Re-review fixes: gadget_lock, NAS timeouts, all-or-nothing deletes ----------------

def test_delete_event_checks_every_file_before_removing_any(tmp_path):
    """A mismatch on file 2 must not leave file 1 deleted."""
    cam, nas = tmp_path / "cam", tmp_path / "nas"
    archived = _event(cam, nas, "SavedClips", "e1", names=("a.mp4", "b.mp4"))
    [ev] = cp.verified_events(str(cam), str(nas), archived)
    ev["files"] = ["a.mp4", "b.mp4"]
    _, snap = _snap(nas, [ev])
    size, mtime, head, tail = snap[("SavedClips", "e1", "b.mp4")]
    snap[("SavedClips", "e1", "b.mp4")] = (size, mtime, "0" * 64, tail)
    assert cp.delete_event(str(cam), archived, snap, ev) == 0
    assert (cam / "TeslaCam" / "SavedClips" / "e1" / "a.mp4").exists()
    assert (cam / "TeslaCam" / "SavedClips" / "e1" / "b.mp4").exists()


def test_hold_write_failure_aborts_before_fsck(monkeypatch):
    calls = _fake_runner(monkeypatch, {"losetup": _R(0, "/dev/loop5\n")})
    fscked = []

    async def fsck(dev):
        fscked.append(dev)
        return cp.FSCK_OK

    async def released(*a, **k):
        return True
    monkeypatch.setattr(cp, "_fsck", fsck)
    monkeypatch.setattr(cp, "set_hold", lambda reason: False)
    monkeypatch.setattr(cp.music_sync, "_ensure_image_unmounted", released)
    monkeypatch.setattr(cp, "delete_event", lambda *a: (_ for _ in ()).throw(AssertionError))

    with pytest.raises(RuntimeError, match="fsck not run"):
        asyncio.run(cp._delete_with_gadget_down([{"bytes": 1}], set(), {}))
    assert fscked == []
    # fsck never touched the image, so the car gets its drives back.
    assert ("bash", [cp.music_sync.GADGET_ENABLE]) in calls


def _purge_ready(monkeypatch, tmp_path):
    """Make cp.run() reach _purge with every external call faked."""
    from backend.config import settings
    monkeypatch.setattr(settings, "dev_mode", False)
    monkeypatch.setitem(da.cam_space, "free_bytes", 1)
    monkeypatch.setitem(da.cam_space, "total_bytes", 100)
    monkeypatch.setitem(cp.music_sync._active_sync, "job_id", None)
    monkeypatch.setitem(da._active_archive, "job_id", None)

    async def no_mount():
        return False

    async def released(*a, **k):
        return True

    async def archived_set(db):
        return set()
    monkeypatch.setattr(cp, "_mount_nas", no_mount)
    monkeypatch.setattr(cp, "_archived_set", archived_set)
    monkeypatch.setattr(cp.music_sync, "_ensure_image_unmounted", released)
    monkeypatch.setattr(cp.os, "statvfs", lambda p: type("S", (), {"f_bavail": 1, "f_frsize": 1, "f_blocks": 100})())
    monkeypatch.setattr(da, "ARCHIVE_MOUNT", str(tmp_path / "nas"))


def test_verify_timeout_aborts_purge_and_clears_running(monkeypatch, tmp_path):
    import time
    calls = _fake_runner(monkeypatch, {})
    _purge_ready(monkeypatch, tmp_path)

    def hung(*a):
        time.sleep(0.3)        # a stat() stuck on a dead share
        return []
    monkeypatch.setattr(cp, "verified_events", hung)
    monkeypatch.setattr(cp, "VERIFY_TIMEOUT_SEC", 0.05)
    monkeypatch.setitem(cp.last_purge, "error", None)

    out = asyncio.run(cp.run())
    assert "timed out" in out["error"]
    assert da.purge_active["running"] is False
    assert ("bash", [cp.music_sync.GADGET_DISABLE]) not in calls


def test_gadget_enable_failure_is_reported(monkeypatch, tmp_path):
    calls = _fake_runner(monkeypatch, {
        "losetup": _R(0, "/dev/loop5\n"),
        cp.music_sync.GADGET_ENABLE: _R(3, err="hold file present"),
    })
    _purge_ready(monkeypatch, tmp_path)
    ev = {"event_type": "SavedClips", "event_dir": "e1", "files": ["a.mp4"], "bytes": 10}

    async def snapshot(root, chosen):
        return chosen, {}

    async def fsck_ok(dev):
        return cp.FSCK_OK
    monkeypatch.setattr(cp, "verified_events", lambda *a: [ev])
    monkeypatch.setattr(cp, "snapshot_nas", snapshot)
    monkeypatch.setattr(cp, "_fsck", fsck_ok)
    monkeypatch.setattr(cp, "delete_event", lambda *a: 10)

    out = asyncio.run(cp.run())
    assert out["events"] == 1
    assert "enable failed" in out["error"] and "rc=3" in out["error"]
    assert ("bash", [cp.music_sync.GADGET_ENABLE]) in calls


def test_nfs_archive_mount_is_soft(monkeypatch):
    seen = {}

    async def not_mounted(path):
        return False

    async def mount_share(**kw):
        seen.update(kw)
        return True
    monkeypatch.setattr(cp.share_browser, "is_mounted", not_mounted)
    monkeypatch.setattr(cp.share_browser, "mount_share", mount_share)
    cfg = {"share_type": "nfs", "server": "nas", "share_name": "/dashcam",
           "username": "", "password": "", "domain": ""}
    monkeypatch.setattr(da, "_get_archive_share_config", lambda: cfg)
    assert asyncio.run(cp._mount_nas()) is True
    assert seen["mount_options"] == "soft,timeo=50,retrans=2"
    assert seen["read_only"] is True

    cfg["share_type"] = "cifs"
    asyncio.run(cp._mount_nas())
    assert seen["mount_options"] == ""


def test_purge_waits_for_gadget_lock(monkeypatch):
    calls = _fake_runner(monkeypatch, {"losetup": _R(0, "/dev/loop5\n")})

    async def fsck_ok(dev):
        return cp.FSCK_OK

    async def released(*a, **k):
        return True
    monkeypatch.setattr(cp, "_fsck", fsck_ok)
    monkeypatch.setattr(cp.music_sync, "_ensure_image_unmounted", released)
    monkeypatch.setattr(cp, "delete_event", lambda *a: 1)

    async def scenario():
        await da.gadget_lock.acquire()
        task = asyncio.create_task(cp._delete_with_gadget_down([{"bytes": 1}], set(), {}))
        await asyncio.sleep(0.05)
        assert calls == []            # blocked: someone else has the gadget down
        da.gadget_lock.release()
        return await task
    assert asyncio.run(scenario()) == (1, 1, None)
    assert calls[0] == ("bash", [cp.music_sync.GADGET_DISABLE])


def test_gadget_toggle_refused_while_lock_held(client):
    asyncio.run(da.gadget_lock.acquire())
    try:
        r = client.post("/api/gadget/toggle", json={"enabled": True})
        assert r.status_code == 409
        assert "being written" in r.json()["detail"]
    finally:
        da.gadget_lock.release()
    assert client.post("/api/gadget/toggle", json={"enabled": True}).status_code == 200


def test_gadget_toggle_holds_the_lock(monkeypatch):
    import backend.routers.gadget as gadget
    from backend.config import settings
    from backend.models.schemas import GadgetStatus, GadgetToggleRequest
    monkeypatch.setattr(settings, "dev_mode", False)
    held = []

    async def run(cmd, args, timeout=None):
        held.append(da.gadget_lock.locked())
        return _R()

    async def status():
        return GadgetStatus()
    monkeypatch.setattr(gadget.script_runner, "run", run)
    monkeypatch.setattr(gadget, "get_gadget_status", status)
    asyncio.run(gadget.toggle_gadget(GadgetToggleRequest(enabled=True)))
    assert held == [True]


class _Upload:
    """UploadFile stand-in: a purge starts while the body is being read."""

    def __init__(self, data):
        self.data = data

    async def read(self, n=-1):
        da.purge_active["running"] = True
        out, self.data = self.data, b""
        return out


def _chime_env(monkeypatch):
    import backend.routers.customization as cz
    from backend.config import settings
    monkeypatch.setattr(settings, "dev_mode", False)
    calls = []

    async def run(cmd, args, timeout=None):
        calls.append((cmd, args, da.gadget_lock.locked()))
        return _R(1) if cmd == "mountpoint" else _R()
    monkeypatch.setattr(cz.script_runner, "run", run)
    monkeypatch.setattr(cz.shutil, "copy2", lambda *a: None)
    return cz, calls


def test_lock_chime_upload_rechecks_purge_after_reading(monkeypatch):
    from fastapi import HTTPException
    cz, calls = _chime_env(monkeypatch)
    monkeypatch.setitem(da.purge_active, "running", False)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(cz.upload_lock_chime(_Upload(b"RIFF\0\0\0\0WAVEfmt ")))
    assert exc.value.status_code == 409
    assert calls == []                 # gadget never touched


def test_lock_chime_upload_and_remove_run_under_the_lock(monkeypatch):
    cz, calls = _chime_env(monkeypatch)
    monkeypatch.setitem(da.purge_active, "running", False)

    class Plain(_Upload):
        async def read(self, n=-1):
            out, self.data = self.data, b""
            return out
    asyncio.run(cz.upload_lock_chime(Plain(b"RIFF\0\0\0\0WAVEfmt ")))
    gadget_calls = [c for c in calls if c[0] == "bash"]
    assert [c[1] for c in gadget_calls] == [[cz.GADGET_DISABLE], [cz.GADGET_ENABLE]]
    assert all(c[2] for c in gadget_calls)

    calls.clear()

    async def scenario():
        await da.gadget_lock.acquire()
        task = asyncio.create_task(cz.remove_lock_chime())
        await asyncio.sleep(0.05)
        assert calls == []             # waits for whoever has the gadget down
        da.gadget_lock.release()
        return await task
    assert asyncio.run(scenario())["removed"] is False
    assert [c[1] for c in calls if c[0] == "bash"] == [[cz.GADGET_DISABLE], [cz.GADGET_ENABLE]]


def test_lock_chime_remove_refused_if_purge_started_while_waiting(monkeypatch):
    from fastapi import HTTPException
    cz, calls = _chime_env(monkeypatch)
    monkeypatch.setitem(da.purge_active, "running", False)

    async def scenario():
        await da.gadget_lock.acquire()
        task = asyncio.create_task(cz.remove_lock_chime())
        await asyncio.sleep(0.05)
        da.purge_active["running"] = True
        da.gadget_lock.release()
        return await task
    with pytest.raises(HTTPException) as exc:
        asyncio.run(scenario())
    assert exc.value.status_code == 409
    assert calls == []


def test_recovery_skips_when_no_images_exist(monkeypatch, tmp_path):
    import backend.main as main
    calls = []

    async def run(cmd, args, timeout=None):
        calls.append((cmd, args))
        return _R()
    monkeypatch.setattr(cp.script_runner, "run", run)
    (tmp_path / "gadget").mkdir()            # even a leftover unbound gadget is left alone
    out = asyncio.run(main.recover_gadget_on_startup(
        gadget_dir=str(tmp_path / "gadget"), backing_dir=str(tmp_path / "empty"),
    ))
    assert out == "no_images"
    assert calls == []
