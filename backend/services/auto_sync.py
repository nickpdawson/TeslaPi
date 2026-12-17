"""Auto-sync background service.

When the archive server is reachable (the car is home), each check archives new
dashcam clips, frees dashcam space by deleting events already verified on the NAS
if the drive is running low, and then, if music auto-sync is on, re-indexes the
music share when the index is over a day old and copies any indexed music that
isn't on the drive yet. A music job cut short by a drive-away resumes this way.
"""

import asyncio
import logging
import os
import time
from datetime import datetime, timezone

from backend import database
from backend.config import settings
from backend.services import cam_purge, dashcam_archive, music_index, music_sync, script_runner

logger = logging.getLogger(__name__)

# Keys in the app_settings persistence store.
_SETTING_ENABLED = "auto_sync_enabled"
_SETTING_INTERVAL = "auto_sync_check_interval"
_SETTING_MUSIC = "auto_sync_music_enabled"
_SETTING_PURGE = "auto_sync_purge_enabled"

# Wait this long after a music job ends badly before starting another, so a NAS that
# flaps or a file that always fails can't bounce the USB gadget every few minutes.
MUSIC_RETRY_AFTER_SEC = 30 * 60
# A job that ended partial without copying anything is likely a file that can't be
# read; try again much later instead of every half hour.
MUSIC_RETRY_AFTER_STUCK_SEC = 6 * 60 * 60
# Re-index the music library when the last full index is older than this. Nothing
# else re-indexes on its own, and a stale index keeps asking for files the NAS no
# longer has while never seeing new ones.
MUSIC_REINDEX_INTERVAL_SEC = 24 * 60 * 60
# After a re-index attempt (good or bad), wait this long before another, so a share
# that fails to mount or an index that stays incomplete is not retried every check.
MUSIC_REINDEX_RETRY_SEC = 2 * 60 * 60
# app_settings keys describing the last index run.
_SETTING_INDEX_COMPLETED_AT = "music_index_last_completed_at"
_SETTING_INDEX_COMPLETE = "music_index_complete"
# How long one check waits for the dashcam archive it started before moving on.
ARCHIVE_WAIT_SEC = 15 * 60

# Runtime state. `enabled`/`check_interval` are the DEFAULTS until load_persisted()
# overlays any saved values — so a user's choice survives a reboot (SOL-021).
_state: dict = {
    "enabled": True,
    "check_interval": 300,  # seconds
    "music_enabled": True,
    "purge_enabled": True,
    "running": False,
    "last_check_at": None,
    "last_action": None,
    "last_action_at": None,
    "last_reindex_attempt_at": None,  # time.monotonic() of the last re-index start
    "task": None,
}


async def load_persisted() -> None:
    """Overlay saved enabled/interval from app_settings onto the in-memory state.
    Called at start() so the loop honors the user's persisted choice instead of
    resetting to the enabled-by-default state on every boot."""
    enabled = await database.get_setting(_SETTING_ENABLED)
    if enabled is not None:
        _state["enabled"] = enabled == "true"
    interval = await database.get_setting(_SETTING_INTERVAL)
    if interval is not None:
        try:
            _state["check_interval"] = max(60, int(interval))
        except ValueError:
            logger.warning("Ignoring invalid persisted auto-sync interval: %r", interval)
    music = await database.get_setting(_SETTING_MUSIC)
    if music is not None:
        _state["music_enabled"] = music == "true"
    purge = await database.get_setting(_SETTING_PURGE)
    if purge is not None:
        _state["purge_enabled"] = purge == "true"


def get_status() -> dict:
    """Return the current auto-sync status."""
    return {
        "enabled": _state["enabled"],
        "check_interval": _state["check_interval"],
        "music_enabled": _state["music_enabled"],
        "purge_enabled": _state["purge_enabled"],
        "last_purge": dict(cam_purge.last_purge),
        "running": _state["running"],
        "last_check_at": _state["last_check_at"],
        "last_action": _state["last_action"],
        "last_action_at": _state["last_action_at"],
    }


async def configure(
    enabled: bool | None = None,
    check_interval: int | None = None,
    music_enabled: bool | None = None,
    purge_enabled: bool | None = None,
) -> dict:
    """Update auto-sync configuration and persist it so it survives a reboot.

    Args:
        enabled: Enable or disable auto-sync.
        check_interval: Seconds between checks (minimum 60).
        music_enabled: Copy unsynced music after each archive check.
        purge_enabled: Delete NAS-verified events when the dashcam drive runs low.

    Returns:
        Updated status dict.
    """
    if enabled is not None:
        _state["enabled"] = enabled
        await database.set_setting(_SETTING_ENABLED, "true" if enabled else "false")
        logger.info("Auto-sync %s", "enabled" if enabled else "disabled")

    if check_interval is not None:
        _state["check_interval"] = max(60, check_interval)
        await database.set_setting(_SETTING_INTERVAL, str(_state["check_interval"]))
        logger.info("Auto-sync interval set to %ds", _state["check_interval"])

    if music_enabled is not None:
        _state["music_enabled"] = music_enabled
        await database.set_setting(_SETTING_MUSIC, "true" if music_enabled else "false")
        logger.info("Music auto-sync %s", "enabled" if music_enabled else "disabled")

    if purge_enabled is not None:
        _state["purge_enabled"] = purge_enabled
        await database.set_setting(_SETTING_PURGE, "true" if purge_enabled else "false")
        logger.info("Dashcam auto-purge %s", "enabled" if purge_enabled else "disabled")

    return get_status()


async def start() -> None:
    """Start the auto-sync background loop.

    This should be called once from the application lifespan.  The loop
    runs indefinitely, checking every ``check_interval`` seconds whether
    conditions are right to trigger an automatic dashcam archive.
    """
    if _state["running"]:
        logger.warning("Auto-sync loop already running")
        return

    # Honor the persisted enabled/interval choice rather than the enabled-by-default.
    await load_persisted()

    _state["running"] = True
    logger.info(
        "Auto-sync loop started (enabled=%s, interval=%ds)",
        _state["enabled"],
        _state["check_interval"],
    )

    try:
        while True:
            await asyncio.sleep(_state["check_interval"])
            if _state["enabled"]:
                try:
                    await _check_and_sync()
                except Exception as exc:
                    logger.error("Auto-sync check failed: %s", exc, exc_info=True)
                    _state["last_action"] = f"error: {exc}"
                    _state["last_action_at"] = datetime.now(timezone.utc).isoformat()
    except asyncio.CancelledError:
        logger.info("Auto-sync loop cancelled")
    finally:
        _state["running"] = False


async def stop() -> None:
    """Cancel the auto-sync background task."""
    task = _state.get("task")
    if task and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
    _state["task"] = None
    _state["running"] = False
    logger.info("Auto-sync loop stopped")


async def _check_and_sync() -> None:
    """Evaluate conditions and trigger archive if appropriate.

    Decision tree:
    1. Is auto-sync enabled?  (already checked by caller)
    2. Is the archive server reachable?
    3. Is an archive already running?
    4. Are there unarchived clips?  (determined by archive service)

    If all conditions pass, start an automatic archive job.
    """
    now = datetime.now(timezone.utc).isoformat()
    _state["last_check_at"] = now

    # Check if archive server is reachable
    reachable = await _is_server_reachable()
    if not reachable:
        _state["last_action"] = "skipped: server unreachable"
        _state["last_action_at"] = now
        logger.debug("Auto-sync: archive server unreachable, skipping")
        return

    # Check if an archive is already running
    if dashcam_archive._active_archive["job_id"] is not None:
        _state["last_action"] = "skipped: archive already running"
        _state["last_action_at"] = now
        logger.debug("Auto-sync: archive already in progress, skipping")
        return

    # Trigger an auto-archive.  The archive service itself will mount the
    # cam image, discover unarchived clips, and handle the full lifecycle.
    # If there are no new clips it completes immediately.
    try:
        logger.info("Auto-sync: triggering automatic dashcam archive")
        job_id = await dashcam_archive.start_archive(trigger="auto")
        _state["last_action"] = f"started archive job {job_id}"
        _state["last_action_at"] = now
    except RuntimeError as exc:
        # e.g. "An archive is already in progress" — race condition guard
        _state["last_action"] = f"skipped: {exc}"
        _state["last_action_at"] = now
        logger.debug("Auto-sync: could not start archive: %s", exc)
        return
    except Exception as exc:
        _state["last_action"] = f"error: {exc}"
        _state["last_action_at"] = now
        logger.error("Auto-sync: unexpected error starting archive: %s", exc)
        return

    # Dashcam first: the music sync takes the USB gadget down for its whole run.
    if not await _wait_for_archive(ARCHIVE_WAIT_SEC):
        return

    # Free space before music: both take the gadget down, and a full dashcam drive
    # stops the car saving events.
    if _state["purge_enabled"]:
        await cam_purge.run()

    if _state["music_enabled"]:
        await _maybe_reindex_music()
        await _maybe_sync_music()


async def _wait_for_archive(timeout: float) -> bool:
    """Wait for the running archive job to finish. False if it is still going."""
    deadline = asyncio.get_running_loop().time() + timeout
    while dashcam_archive._active_archive["job_id"] is not None:
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(2)
    return True


async def _maybe_sync_music() -> None:
    """Start a "new" music sync if music is waiting and nothing says to hold off."""
    if music_sync._active_sync["job_id"] is not None:
        return
    if music_index.get_indexing_status().get("active"):
        return

    db_path = str(settings.database_path)
    wait = await _music_retry_wait(db_path)
    if wait is not None:
        logger.debug("Auto-sync: music on hold (%s)", wait)
        return

    if not await music_sync.unsynced_album_paths(db_path):
        return
    if not await _is_music_share_reachable():
        return

    now = datetime.now(timezone.utc).isoformat()
    try:
        job_id = await music_sync.start_sync(paths=[], mode="new", db_path=db_path)
    except RuntimeError as exc:
        logger.debug("Auto-sync: could not start music sync: %s", exc)
        return
    logger.info("Auto-sync: started music sync job %d", job_id)
    _state["last_action"] = f"started music sync job {job_id}"
    _state["last_action_at"] = now


async def _reindex_needed(db_path: str) -> str | None:
    """Why the music index needs a fresh run, or None if it is current."""
    async with database.connect(db_path) as db:
        async with db.execute("SELECT COUNT(*) FROM music_files") as cursor:
            (count,) = await cursor.fetchone()
        async with db.execute(
            "SELECT key, value FROM app_settings WHERE key IN (?, ?)",
            (_SETTING_INDEX_COMPLETED_AT, _SETTING_INDEX_COMPLETE),
        ) as cursor:
            meta = {key: value async for key, value in cursor}

    if not count:
        return "index is empty"
    if meta.get(_SETTING_INDEX_COMPLETE) == "false":
        return "last index did not finish"
    completed_at = meta.get(_SETTING_INDEX_COMPLETED_AT)
    if not completed_at:
        # Indexes from before this key existed, like a walk cut off part way.
        return "no record of a finished index"
    try:
        ended = datetime.fromisoformat(completed_at)
    except ValueError:
        return "unreadable index timestamp"
    if ended.tzinfo is None:
        ended = ended.replace(tzinfo=timezone.utc)
    age = (datetime.now(timezone.utc) - ended).total_seconds()
    if age >= MUSIC_REINDEX_INTERVAL_SEC:
        return f"index is {int(age // 3600)}h old"
    return None


async def _get_setting_at(db_path: str, key: str) -> str | None:
    async with database.connect(db_path) as db:
        async with db.execute("SELECT value FROM app_settings WHERE key = ?", (key,)) as cursor:
            row = await cursor.fetchone()
    return row[0] if row else None


async def _set_setting_at(db_path: str, key: str, value: str) -> None:
    async with database.connect(db_path) as db:
        await db.execute(
            "INSERT INTO app_settings (key, value, updated_at) "
            "VALUES (?, ?, CURRENT_TIMESTAMP) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
            "updated_at = CURRENT_TIMESTAMP",
            (key, value),
        )
        await db.commit()


def _mount_has_entries(path: str) -> bool:
    try:
        with os.scandir(path) as it:
            return any(True for _ in it)
    except OSError:
        return False


async def _maybe_reindex_music(db_path: str | None = None) -> bool:
    """Re-index the music library when the index is empty, unfinished or stale.

    Reads the NAS share only; the USB gadget stays up. Returns True if an index run
    was started (whether or not it then succeeded).
    """
    from backend.services import share_browser

    if music_sync._active_sync["job_id"] is not None:
        return False
    if music_index.get_indexing_status().get("active"):
        return False

    db_path = db_path or str(settings.database_path)
    reason = await _reindex_needed(db_path)
    if reason is None:
        return False

    last = _state.get("last_reindex_attempt_at")
    if last is not None and time.monotonic() - last < MUSIC_REINDEX_RETRY_SEC:
        logger.debug("Auto-sync: music re-index on hold (%s; tried recently)", reason)
        return False

    if not await _is_music_share_reachable():
        return False
    # A user sync may have started while the ping ran.
    if music_sync._active_sync["job_id"] is not None:
        return False
    if not music_index.try_claim_indexing():
        return False

    _state["last_reindex_attempt_at"] = time.monotonic()
    logger.info("Auto-sync: re-indexing music library (%s)", reason)
    mountpoint = music_sync.SHARE_MOUNT
    we_mounted = False
    before = await _get_setting_at(db_path, _SETTING_INDEX_COMPLETED_AT)
    started_at = datetime.now(timezone.utc).isoformat()
    try:
        if not await share_browser.is_mounted(mountpoint):
            cfg = share_browser.get_music_share_config()
            if not cfg:
                raise RuntimeError("music share not configured")
            os.makedirs(mountpoint, exist_ok=True)
            if not await share_browser.mount_share(
                share_type=cfg.get("share_type", "cifs"),
                server=cfg.get("server", ""),
                path=cfg.get("share_name", ""),
                mountpoint=mountpoint,
                username=cfg.get("username", ""),
                password=cfg.get("password", ""),
                domain=cfg.get("domain", ""),
            ):
                raise RuntimeError("could not mount music share")
            we_mounted = True
        # index_library deletes every row it does not find, so an empty mount would
        # wipe the index.
        if not settings.dev_mode and not await asyncio.to_thread(_mount_has_entries, mountpoint):
            raise RuntimeError(f"{mountpoint} is empty; not indexing")
        stats = await music_index.index_library(mountpoint, db_path) or {}
        total = stats.get("total_files", 0)
        if stats.get("complete") is False:
            # index_library left the completed-at stamp alone on purpose; writing
            # it here would mark a cut-off walk as current.
            logger.warning("Auto-sync: music re-index did not finish (%d files)", total)
            _state["last_action"] = f"music re-index incomplete ({total} files)"
        else:
            # Older index code does not record when it finished; record it here so
            # a good index is not redone every retry interval.
            if await _get_setting_at(db_path, _SETTING_INDEX_COMPLETED_AT) == before:
                await _set_setting_at(db_path, _SETTING_INDEX_COMPLETED_AT, started_at)
            _state["last_action"] = f"re-indexed music library ({total} files)"
    except Exception as exc:
        logger.warning("Auto-sync: music re-index failed: %s", exc)
        _state["last_action"] = f"music re-index failed: {exc}"
    finally:
        # We hold the claim; release it even if the mount failed before
        # index_library ran (index_library clears it itself once it starts).
        music_index._indexing_state["active"] = False
        if we_mounted and music_sync._active_sync["job_id"] is None:
            try:
                await share_browser.unmount_share(mountpoint)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Auto-sync: unmount of %s failed: %s", mountpoint, exc)
        _state["last_action_at"] = datetime.now(timezone.utc).isoformat()
    return True


async def _music_retry_wait(db_path: str) -> str | None:
    """Why the last music job says not to start another yet, or None to go ahead."""
    async with database.connect(db_path) as db:
        async with db.execute(
            "SELECT status, files_copied, bytes_copied, bytes_total, completed_at "
            "FROM music_sync_jobs ORDER BY id DESC LIMIT 1"
        ) as cursor:
            row = await cursor.fetchone()
    if row is None:
        return None
    status, files_copied, bytes_copied, bytes_total, completed_at = row
    if status == "cancelled":
        # The user stopped it. Wait for them to start the next one by hand.
        return "last music sync was cancelled"
    if status not in ("failed", "partial"):
        return None
    # A partial job that moved no bytes made no progress, whatever files_copied says.
    stuck = not files_copied or (bytes_total and bytes_total > 0 and not bytes_copied)
    if status == "partial" and stuck:
        delay = MUSIC_RETRY_AFTER_STUCK_SEC
    else:
        delay = MUSIC_RETRY_AFTER_SEC
    try:
        ended = datetime.fromisoformat(completed_at)
    except (TypeError, ValueError):
        return None
    if ended.tzinfo is None:
        ended = ended.replace(tzinfo=timezone.utc)
    elapsed = (datetime.now(timezone.utc) - ended).total_seconds()
    if elapsed < delay:
        return f"last music sync {status} {int(elapsed)}s ago"
    return None


async def _is_music_share_reachable() -> bool:
    if settings.dev_mode:
        return True
    from backend.services import share_browser
    cfg = share_browser.get_music_share_config()
    if not cfg or not cfg.get("server"):
        return False
    result = await script_runner.run(
        "ping", ["-c", "1", "-W", "2", cfg["server"]], timeout=5,
    )
    return result.returncode == 0


async def _is_server_reachable() -> bool:
    """Quick ping test to the archive server."""
    if settings.dev_mode:
        return True

    share_cfg = dashcam_archive._get_archive_share_config()
    if not share_cfg or not share_cfg.get("server"):
        return False

    result = await script_runner.run(
        "ping", ["-c", "1", "-W", "2", share_cfg["server"]], timeout=5,
    )
    return result.returncode == 0
