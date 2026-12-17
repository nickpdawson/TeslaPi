"""Free space on the dashcam drive by deleting events already safe on the NAS.

The car keeps its own RecentClips buffer but never deletes Saved/Sentry events, so
the drive fills and the car stops saving new ones. When free space drops below
PURGE_BELOW_FREE, delete the oldest Saved/Sentry events (plain and encrypted) until
it reaches PURGE_TARGET_FREE.

An event is deleted only if every file in it is recorded as archived AND the NAS
copy has the same size and mtime as the car's copy. Deleting means writing the
image, which must never happen while the car can also write it, so this follows
the music sync's rules: USB gadget down first, fsck, read-write mount, delete,
confirmed unmount, gadget back up. If the image can't be released, the gadget
stays down (car loses its drives until someone looks) rather than risk two
writers on one filesystem.
"""

import asyncio
import logging
import os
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
    try:
        cam, nas = os.stat(cam_file), os.stat(nas_file)
    except OSError:
        return False
    return cam.st_size == nas.st_size and abs(cam.st_mtime - nas.st_mtime) <= MTIME_SLACK_SEC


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


def delete_event(cam_root: str, nas_root: str, archived: set, ev: dict) -> int:
    """Delete one event's files, re-checking each against the NAS first. Returns bytes
    freed. Stops at the first file that no longer matches and keeps the rest."""
    path = os.path.join(cam_root, "TeslaCam", ev["event_type"], ev["event_dir"])
    freed = 0
    for name in ev["files"]:
        cam_file = os.path.join(path, name)
        nas_file = os.path.join(nas_root, ev["event_type"], ev["event_dir"], name)
        if (ev["event_type"], ev["event_dir"], name) not in archived or not matches_nas_copy(cam_file, nas_file):
            logger.warning("Cam purge: %s changed since it was checked; keeping the event", cam_file)
            return freed
        size = os.path.getsize(cam_file)
        os.remove(cam_file)
        freed += size
    try:
        os.rmdir(path)
    except OSError as exc:
        logger.warning("Cam purge: could not remove %s: %s", path, exc)
    return freed


async def _fsck(loop_dev: str) -> bool:
    """Repair the filesystem before writing to it, as upstream teslausb does: the car
    may have been unplugged mid-write. 0 = clean, 1 = errors fixed; anything else
    means we shouldn't write."""
    res = await script_runner.run("blkid", ["-o", "value", "-s", "TYPE", loop_dev], timeout=10)
    fstype = res.stdout.strip()
    if fstype == "exfat":
        cmd, args = "fsck.exfat", ["-p", loop_dev]
    elif fstype == "vfat":
        cmd, args = "fsck.vfat", ["-a", loop_dev]
    else:
        logger.error("Cam purge: unexpected filesystem %r on the cam image", fstype)
        return False
    res = await script_runner.run(cmd, args, timeout=600)
    if res.returncode not in (0, 1):
        logger.error("Cam purge: %s returned %d: %s", cmd, res.returncode, res.stderr.strip()[:300])
        return False
    return True


async def run() -> dict:
    """Free space if the last archive pass found the drive short of it.

    Caller (the auto-sync loop) ensures no archive is running. Returns last_purge.
    """
    if not needs_purge(da.cam_space) or settings.dev_mode:
        return last_purge
    if music_sync._active_sync["job_id"] is not None or da._active_archive["job_id"] is not None:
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
            candidates = await asyncio.to_thread(verified_events, da.CAM_MOUNT, da.ARCHIVE_MOUNT, archived)
            chosen = pick_events(candidates, free, total)
        finally:
            if not await music_sync._ensure_image_unmounted(
                "Cam purge (scan)", image=da.CAM_IMAGE, mount=da.CAM_MOUNT,
            ):
                raise RuntimeError("Could not release the read-only cam mount")

        if not chosen:
            logger.info(
                "Cam purge: %.0f%% free but no event is verified on the NAS yet; nothing deleted",
                100 * free / total,
            )
            last_purge.update(at=_now(), events=0, bytes=0, error=None)
            return

        logger.info(
            "Cam purge: %.0f%% free; deleting %d archived event(s), oldest %s",
            100 * free / total, len(chosen), chosen[0]["event_dir"],
        )
        events, freed = await _delete_with_gadget_down(chosen, archived)
        last_purge.update(at=_now(), events=events, bytes=freed, error=None)
        da.cam_space.update(free_bytes=free + freed, total_bytes=total, checked_at=_now())
        logger.info("Cam purge: deleted %d event(s), %.1f GB", events, freed / 1e9)
    finally:
        if nas_mounted:
            await share_browser.unmount_share(da.ARCHIVE_MOUNT)


async def _delete_with_gadget_down(chosen: list[dict], archived: set) -> tuple[int, int]:
    res = await script_runner.run("bash", [music_sync.GADGET_DISABLE], timeout=15)
    if res.returncode != 0:
        # Non-zero means the gadget still owns the image: the car can write it.
        raise RuntimeError(f"USB gadget disable failed (rc={res.returncode}); nothing deleted")

    try:
        res = await script_runner.run("losetup", ["--find", "--show", da.CAM_IMAGE], timeout=10)
        loop_dev = res.stdout.strip()
        if res.returncode != 0 or not loop_dev.startswith("/dev/loop"):
            raise RuntimeError(f"losetup failed: {res.stderr.strip()}")
        if not await _fsck(loop_dev):
            raise RuntimeError("Cam filesystem check failed; nothing deleted")
        res = await script_runner.run("mount", [loop_dev, da.CAM_MOUNT], timeout=15)
        if res.returncode != 0:
            raise RuntimeError(f"Failed to mount cam image read-write: {res.stderr}")

        events, freed = 0, 0
        for ev in chosen:
            n = await asyncio.to_thread(delete_event, da.CAM_MOUNT, da.ARCHIVE_MOUNT, archived, ev)
            freed += n
            if n == ev["bytes"]:
                events += 1
        return events, freed
    finally:
        released = await music_sync._ensure_image_unmounted(
            "Cam purge", image=da.CAM_IMAGE, mount=da.CAM_MOUNT,
        )
        if released:
            await script_runner.run("bash", [music_sync.GADGET_ENABLE], timeout=15)
        else:
            logger.critical(
                "Cam purge: cam image could NOT be released; leaving the USB gadget down "
                "to avoid corrupting the drive. Reboot or unmount %s by hand.", da.CAM_MOUNT,
            )
            raise RuntimeError(
                "Cam image could not be unmounted after freeing space; USB drives left "
                "offline to prevent corruption. Reboot the Pi."
            )
