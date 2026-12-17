"""Free space on the dashcam drive by deleting events already safe on the NAS.

The car keeps its own RecentClips buffer but never deletes Saved/Sentry events, so
the drive fills and the car stops saving new ones. When free space drops below
PURGE_BELOW_FREE, delete the oldest Saved/Sentry events (plain and encrypted) until
it reaches PURGE_TARGET_FREE.

An event is deleted only if every file in it is recorded as archived AND the NAS
copy matches the car's copy: same size, mtime within MTIME_SLACK_SEC, and the same
SHA-256 of the first and last 64 KiB. The NAS side is read once, with the gadget
still up; while the car's drives are offline nothing touches the NAS, so a hung
share can't keep the car without its drives.

Deleting means writing the image, which must never happen while the car can also
write it, so this follows the music sync's rules: USB gadget down first, fsck,
read-write mount, delete, confirmed unmount, gadget back up.

If the image can't be released, or fsck was killed or failed in a way that may have
left the filesystem half-repaired, the gadget stays down and the hold file
(GADGET_HOLD_FILE) is written. teslapi-gadget-enable.sh refuses while the hold
exists, so no other path (music sync, lock chime, startup recovery) re-presents the
drives either. The hold lives in /run: removing it by hand or rebooting clears it.
"""

import asyncio
import hashlib
import logging
import os
import sys
from datetime import datetime, timezone

from backend import database
from backend.config import settings
from backend.services import dashcam_archive as da
from backend.services import music_sync, script_runner, share_browser

logger = logging.getLogger(__name__)

PURGE_BELOW_FREE = 0.20
PURGE_TARGET_FREE = 0.30
# rsync -t copies mtimes; exFAT and CIFS round them differently.
MTIME_SLACK_SEC = 2.0
# Bytes hashed at each end of a file; files up to twice this are hashed whole.
HASH_CHUNK = 64 * 1024
# Per-event budget for reading the NAS copies with the gadget still up.
NAS_SNAPSHOT_TIMEOUT_SEC = 60.0
# Budget for the candidate scan (stat of every cam file and its NAS copy). A hung
# share must not leave purge_active set and the auto-sync loop stuck forever.
VERIFY_TIMEOUT_SEC = 120.0
# soft: a dead NFS server returns EIO after timeo*retrans instead of blocking stat()
# forever (timeo is in tenths of a second).
NFS_MOUNT_OPTIONS = "soft,timeo=50,retrans=2"
# Read by teslapi-gadget-enable.sh (TESLAPI_GADGET_HOLD_FILE); keep the defaults equal.
GADGET_HOLD_FILE = os.environ.get("TESLAPI_GADGET_HOLD_FILE", "/run/teslapi/gadget-hold")

last_purge: dict = {"at": None, "events": 0, "bytes": 0, "error": None}


def needs_purge(space: dict) -> bool:
    free, total = space.get("free_bytes"), space.get("total_bytes")
    if not free or not total:
        return False
    return free / total < PURGE_BELOW_FREE


def pick_events(events: list[dict], free_bytes: int, total_bytes: int) -> list[dict]:
    """Oldest verified events first, until deleting them would reach the target.

    ``events`` carry ``event_dir`` (a timestamp, so it sorts by age) and ``bytes``.
    """
    goal = PURGE_TARGET_FREE * total_bytes - free_bytes
    picked, freed = [], 0
    for ev in sorted(events, key=lambda e: e["event_dir"]):
        if freed >= goal:
            break
        picked.append(ev)
        freed += ev["bytes"]
    return picked


def matches_nas_copy(cam_file: str, nas_file: str) -> bool:
    """Cheap size + mtime check, used to pick candidates while the gadget is up."""
    try:
        cam, nas = os.stat(cam_file), os.stat(nas_file)
    except OSError:
        return False
    return cam.st_size == nas.st_size and abs(cam.st_mtime - nas.st_mtime) <= MTIME_SLACK_SEC


def fingerprint(path: str) -> tuple[int, float, str, str]:
    """(size, mtime, sha256 of the first 64 KiB, sha256 of the last 64 KiB).

    Files up to 128 KiB are hashed whole (both hashes cover the whole file). Raises
    OSError if the file can't be read. Catches a torn or stale copy that has the
    right size and mtime but wrong bytes at either end."""
    with open(path, "rb") as fh:
        st = os.fstat(fh.fileno())
        size = st.st_size
        if size <= 2 * HASH_CHUNK:
            head = tail = hashlib.sha256(fh.read()).hexdigest()
        else:
            head = hashlib.sha256(fh.read(HASH_CHUNK)).hexdigest()
            fh.seek(size - HASH_CHUNK)
            tail = hashlib.sha256(fh.read(HASH_CHUNK)).hexdigest()
    return size, st.st_mtime, head, tail


def same_content(cam_fp: tuple, nas_fp: tuple) -> bool:
    return (
        cam_fp[0] == nas_fp[0]
        and abs(cam_fp[1] - nas_fp[1]) <= MTIME_SLACK_SEC
        and cam_fp[2] == nas_fp[2]
        and cam_fp[3] == nas_fp[3]
    )


def snapshot_event(nas_root: str, ev: dict) -> dict[str, tuple]:
    """Fingerprint every NAS file of one event. Raises OSError on any read failure."""
    return {
        name: fingerprint(os.path.join(nas_root, ev["event_type"], ev["event_dir"], name))
        for name in ev["files"]
    }


async def snapshot_nas(nas_root: str, chosen: list[dict]) -> tuple[list[dict], dict]:
    """Read the NAS side of every chosen event while the car still has its drives.

    Returns the events whose NAS copies could all be read, and a snapshot keyed by
    (event_type, event_dir, file). An event with an unreadable file is dropped. A
    timeout means the share is hanging: the thread can't be cancelled, so stop
    reading and keep only what was already captured."""
    kept, snap = [], {}
    for ev in chosen:
        try:
            fps = await asyncio.wait_for(
                asyncio.to_thread(snapshot_event, nas_root, ev), NAS_SNAPSHOT_TIMEOUT_SEC,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Cam purge: reading the NAS copy of %s/%s timed out; not deleting it or anything after it",
                ev["event_type"], ev["event_dir"],
            )
            break
        except OSError as exc:
            logger.warning(
                "Cam purge: could not read the NAS copy of %s/%s (%s); keeping the event",
                ev["event_type"], ev["event_dir"], exc,
            )
            continue
        for name, fp in fps.items():
            snap[(ev["event_type"], ev["event_dir"], name)] = fp
        kept.append(ev)
    return kept, snap


async def _archived_set(db_path: str) -> set[tuple[str, str, str]]:
    async with database.connect(db_path) as db:
        async with db.execute(
            "SELECT event_type, event_dir, clip_file FROM dashcam_archived_clips"
        ) as cursor:
            return {tuple(row) async for row in cursor}


def verified_events(cam_root: str, nas_root: str, archived: set) -> list[dict]:
    """Saved/Sentry event dirs whose every file is archived and matches the NAS."""
    events = []
    for event_type in da.ARCHIVE_DIRS:
        base = os.path.join(cam_root, "TeslaCam", event_type)
        if not os.path.isdir(base):
            continue
        for event_dir in os.listdir(base):
            path = os.path.join(base, event_dir)
            if not os.path.isdir(path):
                continue
            files = os.listdir(path)
            if not files:
                continue
            total = 0
            for name in files:
                cam_file = os.path.join(path, name)
                nas_file = os.path.join(nas_root, event_type, event_dir, name)
                if (
                    not os.path.isfile(cam_file)
                    or (event_type, event_dir, name) not in archived
                    or not matches_nas_copy(cam_file, nas_file)
                ):
                    break
                total += os.path.getsize(cam_file)
            else:
                events.append({
                    "event_type": event_type, "event_dir": event_dir,
                    "files": files, "bytes": total,
                })
    return events


def delete_event(cam_root: str, archived: set, snapshot: dict, ev: dict) -> int:
    """Delete one event's files, checking each against the NAS snapshot first.

    Runs with the gadget down, so it reads only the local cam image; the NAS side
    comes from ``snapshot`` (taken by snapshot_nas while the gadget was up). Returns
    bytes freed. Every file is checked before any is removed, so a mismatch keeps the
    whole event rather than leaving half of it."""
    path = os.path.join(cam_root, "TeslaCam", ev["event_type"], ev["event_dir"])
    sizes = []
    for name in ev["files"]:
        key = (ev["event_type"], ev["event_dir"], name)
        cam_file = os.path.join(path, name)
        nas_fp = snapshot.get(key)
        try:
            cam_fp = fingerprint(cam_file)
        except OSError:
            cam_fp = None
        if key not in archived or nas_fp is None or cam_fp is None or not same_content(cam_fp, nas_fp):
            logger.warning("Cam purge: %s does not match its NAS copy; keeping the event", cam_file)
            return 0
        sizes.append((cam_file, cam_fp[0]))
    freed = 0
    for cam_file, size in sizes:
        os.remove(cam_file)
        freed += size
    try:
        os.rmdir(path)
    except OSError as exc:
        logger.warning("Cam purge: could not remove %s: %s", path, exc)
    return freed


def set_hold(reason: str) -> bool:
    """Block every gadget enable until a human clears GADGET_HOLD_FILE or reboots.

    Returns False if the hold could not be written."""
    try:
        os.makedirs(os.path.dirname(GADGET_HOLD_FILE), exist_ok=True)
        with open(GADGET_HOLD_FILE, "w") as fh:
            fh.write(f"{_now()} {reason}\n")
    except OSError as exc:
        logger.error("Cam purge: could not write the gadget hold %s: %s", GADGET_HOLD_FILE, exc)
        return False
    return True


def clear_hold() -> None:
    try:
        os.remove(GADGET_HOLD_FILE)
    except FileNotFoundError:
        pass


def hold_reason() -> str | None:
    try:
        with open(GADGET_HOLD_FILE) as fh:
            return fh.read().strip() or "(no reason recorded)"
    except FileNotFoundError:
        return None
    except OSError as exc:
        return f"(unreadable: {exc})"


FSCK_OK = "ok"            # clean, or errors fixed: safe to write and to hand back
FSCK_NOT_RUN = "not_run"  # fsck never touched the image: don't write, safe to hand back
FSCK_UNSAFE = "unsafe"    # killed, timed out or failed mid-repair: keep the gadget down


async def _fsck(loop_dev: str) -> str:
    """Repair the filesystem before writing to it, as upstream teslausb does: the car
    may have been unplugged mid-write.

    0 = clean and 1 = errors fixed are the only results we write after. A fsck that
    never ran (unknown filesystem, binary missing, dosfsck's 2 = usage error, image
    not accessed) leaves the image as the car had it. Anything else (killed by our
    timeout or a signal, "errors left uncorrected", operational error) may have
    stopped halfway through rewriting the FAT, so the image must not go back to the
    car until someone checks it."""
    res = await script_runner.run("blkid", ["-o", "value", "-s", "TYPE", loop_dev], timeout=10)
    fstype = res.stdout.strip()
    if fstype == "exfat":
        cmd, args = "fsck.exfat", ["-p", loop_dev]
    elif fstype == "vfat":
        cmd, args = "fsck.vfat", ["-a", loop_dev]
    else:
        logger.error("Cam purge: unexpected filesystem %r on the cam image", fstype)
        return FSCK_NOT_RUN
    res = await script_runner.run(cmd, args, timeout=600)
    rc = res.returncode
    if rc in (0, 1):
        return FSCK_OK
    timed_out = getattr(res, "timed_out", False)
    if rc == -1 and not timed_out:
        # script_runner's "could not start" (not found / OSError): nothing ran.
        logger.error("Cam purge: %s could not run: %s", cmd, res.stderr.strip()[:300])
        return FSCK_NOT_RUN
    if fstype == "vfat" and rc == 2:
        logger.error("Cam purge: %s usage error, filesystem not touched: %s", cmd, res.stderr.strip()[:300])
        return FSCK_NOT_RUN
    logger.critical(
        "Cam purge: %s %s (rc=%d); the cam filesystem may be half-repaired: %s",
        cmd, "timed out and was killed" if timed_out else "failed", rc, res.stderr.strip()[:300],
    )
    return FSCK_UNSAFE


async def run() -> dict:
    """Free space if the last archive pass found the drive short of it.

    Caller (the auto-sync loop) ensures no archive is running. Returns last_purge.
    """
    if not needs_purge(da.cam_space) or settings.dev_mode:
        return last_purge
    if music_sync._active_sync["job_id"] is not None or da._active_archive["job_id"] is not None:
        return last_purge
    reason = hold_reason()
    if reason is not None:
        logger.warning("Cam purge: skipped, gadget hold is set: %s", reason)
        last_purge.update(at=_now(), events=0, bytes=0, error=f"USB drives held offline: {reason}")
        return last_purge

    da.purge_active["running"] = True
    try:
        await _purge(str(settings.database_path))
    except Exception as exc:
        logger.error("Cam purge failed: %s", exc)
        last_purge.update(at=_now(), events=0, bytes=0, error=str(exc))
    finally:
        da.purge_active["running"] = False
    return last_purge


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


async def _mount_nas() -> bool:
    """Mount the archive share read-only at ARCHIVE_MOUNT. True if we mounted it."""
    if await share_browser.is_mounted(da.ARCHIVE_MOUNT):
        return False
    cfg = da._get_archive_share_config()
    if not cfg:
        raise RuntimeError("Archive share not configured")
    ok = await share_browser.mount_share(
        share_type=cfg["share_type"], server=cfg["server"], path=cfg["share_name"],
        mountpoint=da.ARCHIVE_MOUNT, username=cfg["username"], password=cfg["password"],
        domain=cfg["domain"], read_only=True,
        mount_options=NFS_MOUNT_OPTIONS if cfg["share_type"] == "nfs" else "",
    )
    if not ok:
        raise RuntimeError("Could not mount the archive share")
    return True


async def _purge(db_path: str) -> None:
    archived = await _archived_set(db_path)
    nas_mounted = await _mount_nas()
    try:
        # Choose with the gadget still up, from a read-only mount, so the car keeps its
        # drives unless there is something to delete.
        res = await script_runner.run("mount", ["-o", "ro,loop", da.CAM_IMAGE, da.CAM_MOUNT], timeout=15)
        if res.returncode != 0:
            raise RuntimeError(f"Failed to mount cam image read-only: {res.stderr}")
        try:
            st = os.statvfs(da.CAM_MOUNT)
            free, total = st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize
            try:
                candidates = await asyncio.wait_for(
                    asyncio.to_thread(verified_events, da.CAM_MOUNT, da.ARCHIVE_MOUNT, archived),
                    VERIFY_TIMEOUT_SEC,
                )
            except asyncio.TimeoutError:
                raise RuntimeError(
                    f"Checking dashcam events against the NAS timed out after "
                    f"{VERIFY_TIMEOUT_SEC:.0f} s (share not responding); nothing deleted"
                ) from None
            chosen = pick_events(candidates, free, total)
        finally:
            if not await music_sync._ensure_image_unmounted(
                "Cam purge (scan)", image=da.CAM_IMAGE, mount=da.CAM_MOUNT,
            ):
                pending = sys.exc_info()[1]
                msg = "Could not release the read-only cam mount"
                raise RuntimeError(f"{msg} (after: {pending})" if pending else msg)

        if not chosen:
            logger.info(
                "Cam purge: %.0f%% free but no event is verified on the NAS yet; nothing deleted",
                100 * free / total,
            )
            last_purge.update(at=_now(), events=0, bytes=0, error=None)
            return

        # Read the NAS side now, while the car still has its drives: once the gadget is
        # down nothing may wait on the share.
        chosen, snapshot = await snapshot_nas(da.ARCHIVE_MOUNT, chosen)
        if not chosen:
            logger.warning("Cam purge: could not read the NAS copies; nothing deleted")
            last_purge.update(at=_now(), events=0, bytes=0, error="Could not read the NAS copies; nothing deleted")
            return

        logger.info(
            "Cam purge: %.0f%% free; deleting %d archived event(s), oldest %s",
            100 * free / total, len(chosen), chosen[0]["event_dir"],
        )
        events, freed, enable_error = await _delete_with_gadget_down(chosen, archived, snapshot)
        last_purge.update(at=_now(), events=events, bytes=freed, error=enable_error)
        da.cam_space.update(free_bytes=free + freed, total_bytes=total, checked_at=_now())
        logger.info("Cam purge: deleted %d event(s), %.1f GB", events, freed / 1e9)
    finally:
        if nas_mounted:
            await share_browser.unmount_share(da.ARCHIVE_MOUNT)


async def _delete_with_gadget_down(
    chosen: list[dict], archived: set, snapshot: dict,
) -> tuple[int, int, str | None]:
    """Returns (events deleted, bytes freed, error from re-enabling the gadget or None)."""
    async with da.gadget_lock:
        return await _delete_locked(chosen, archived, snapshot)


async def _delete_locked(
    chosen: list[dict], archived: set, snapshot: dict,
) -> tuple[int, int, str | None]:
    res = await script_runner.run("bash", [music_sync.GADGET_DISABLE], timeout=15)
    if res.returncode != 0:
        # Non-zero means the gadget still owns the image: the car can write it.
        raise RuntimeError(f"USB gadget disable failed (rc={res.returncode}); nothing deleted")

    fsck_unsafe = False
    enable_error = None
    try:
        res = await script_runner.run("losetup", ["--find", "--show", da.CAM_IMAGE], timeout=10)
        loop_dev = res.stdout.strip()
        if res.returncode != 0 or not loop_dev.startswith("/dev/loop"):
            raise RuntimeError(f"losetup failed: {res.stderr.strip()}")
        # Hold first: if this process dies mid-fsck (OOM, restart), the hold survives
        # in /run and startup recovery won't hand a half-repaired image to the car.
        # Without the hold that protection is gone, so don't start fsck at all.
        if not set_hold("cam fsck in progress (cleared when it finishes cleanly)"):
            raise RuntimeError(
                f"Could not write the gadget hold {GADGET_HOLD_FILE}; fsck not run, nothing deleted"
            )
        result = await _fsck(loop_dev)
        if result == FSCK_UNSAFE:
            fsck_unsafe = True
            set_hold("cam fsck was killed or failed mid-repair; check cam_disk.bin before re-enabling")
            raise RuntimeError(
                "Cam filesystem check was interrupted or failed; nothing deleted. USB drives "
                "left offline because the filesystem may be half-repaired."
            )
        clear_hold()
        if result != FSCK_OK:
            raise RuntimeError("Cam filesystem check failed; nothing deleted")
        res = await script_runner.run("mount", [loop_dev, da.CAM_MOUNT], timeout=15)
        if res.returncode != 0:
            raise RuntimeError(f"Failed to mount cam image read-write: {res.stderr}")

        events, freed = 0, 0
        for ev in chosen:
            n = await asyncio.to_thread(delete_event, da.CAM_MOUNT, archived, snapshot, ev)
            freed += n
            if n == ev["bytes"]:
                events += 1
    finally:
        released = await music_sync._ensure_image_unmounted(
            "Cam purge", image=da.CAM_IMAGE, mount=da.CAM_MOUNT,
        )
        if not released:
            set_hold("cam image could not be unmounted after a purge")
            logger.critical(
                "Cam purge: cam image could NOT be released; leaving the USB gadget down "
                "to avoid corrupting the drive. Reboot or unmount %s by hand.", da.CAM_MOUNT,
            )
            raise RuntimeError(
                "Cam image could not be unmounted after freeing space; USB drives left "
                "offline to prevent corruption. Reboot the Pi."
            )
        if fsck_unsafe:
            logger.critical(
                "Cam purge: leaving the USB gadget down; fsck may have left cam_disk.bin "
                "half-repaired. Check it, then remove %s (or reboot).", GADGET_HOLD_FILE,
            )
        else:
            res = await script_runner.run("bash", [music_sync.GADGET_ENABLE], timeout=15)
            if res.returncode != 0:
                detail = (res.stderr or "").strip()[:300]
                logger.error("Cam purge: gadget enable refused (rc=%d): %s", res.returncode, detail)
                enable_error = (
                    f"USB gadget enable failed after the purge (rc={res.returncode}); "
                    f"the car has no drives: {detail}"
                )
    return events, freed, enable_error
