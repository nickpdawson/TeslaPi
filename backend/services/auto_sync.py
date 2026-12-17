"""Auto-sync background service.

When the archive server is reachable (the car is home), each check archives new
dashcam clips, frees dashcam space by deleting events already verified on the NAS
if the drive is running low, and then, if music auto-sync is on, copies any
indexed music that isn't on the drive yet. A music job cut short by a drive-away resumes this way.
"""

import asyncio
import logging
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


async def _music_retry_wait(db_path: str) -> str | None:
    """Why the last music job says not to start another yet, or None to go ahead."""
    async with database.connect(db_path) as db:
        async with db.execute(
            "SELECT status, files_copied, completed_at FROM music_sync_jobs "
            "ORDER BY id DESC LIMIT 1"
        ) as cursor:
            row = await cursor.fetchone()
    if row is None:
        return None
    status, files_copied, completed_at = row
    if status == "cancelled":
        # The user stopped it. Wait for them to start the next one by hand.
        return "last music sync was cancelled"
    if status not in ("failed", "partial"):
        return None
    if status == "partial" and not files_copied:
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
