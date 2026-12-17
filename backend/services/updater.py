"""TeslaPi OTA update service.

Manages checking for updates, downloading, applying, and rolling back
software updates.  Works with the read-only rootfs by remounting rw
only during writes and restoring ro afterward.

Applying an update restarts teslapi.service, which kills every process in
its cgroup. So the install, health check and rollback run in deploy/update.sh
inside a transient systemd unit (systemd-run), and report through STATUS_FILE.

In dev mode every operation returns mock data and simulates delays so
the frontend can be developed without a real Pi.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

from backend.config import settings
from backend.services import script_runner

logger = logging.getLogger(__name__)


class UpdateBusyError(RuntimeError):
    """A detached update is still running; leave its status file alone."""


# ---------------------------------------------------------------------------
# Data classes (plain dicts would work, but these keep the API surface tidy)
# ---------------------------------------------------------------------------

class Updater:
    """Manages TeslaPi software updates."""

    GITHUB_REPO = "nickpdawson/TeslaPi"
    CURRENT_VERSION_FILE = "/opt/teslapi/VERSION"
    BACKUP_DIR = "/mutable/teslapi/rollback"
    UPDATE_DIR = "/tmp/teslapi-update"
    HISTORY_FILE = "/mutable/teslapi/update-history.json"
    AUTO_UPDATE_FILE = "/mutable/teslapi/auto-update.json"
    # Written by deploy/update.sh running in its own transient systemd unit, so the
    # result survives the teslapi.service restart that install.sh performs.
    STATUS_FILE = "/mutable/teslapi/update-status.json"
    # A "running" status older than this means the runner died without a result
    # (power loss, OOM). It must not block new updates forever.
    STATUS_STALE_SECONDS = 1800
    # A root-owned update.sh installed by install.sh is preferred over the one
    # shipped inside the package being applied.
    INSTALLED_UPDATE_SH = "/opt/teslapi/deploy/update.sh"
    MOUNTINFO_FILE = "/proc/self/mountinfo"
    SYSTEMD_RUN = "systemd-run"
    SYSTEMCTL = "/bin/systemctl"
    BASH = "/bin/bash"

    _TERMINAL_STATES = ("completed", "rolled_back", "failed", "rollback_failed")
    _RUNNING_PROGRESS = {
        "starting": 0.1, "backing_up": 0.2, "installing": 0.5,
        "verifying": 0.9, "rolling_back": 0.95,
    }

    # Paths that get backed up / restored during rollback
    INSTALL_PATHS = {
        "backend": "/opt/teslapi/backend",
        "frontend": "/var/www/teslapi",
        "version": "/opt/teslapi/VERSION",
    }

    def __init__(self) -> None:
        self._status: dict = {
            "in_progress": False,
            "stage": None,
            "progress": 0.0,
            "message": None,
        }
        self._lock = asyncio.Lock()
        # Status-file results already copied into history this process lifetime,
        # in case rewriting the status file with history_recorded fails.
        self._recorded_results: set[tuple] = set()

    # ------------------------------------------------------------------
    # Status helpers
    # ------------------------------------------------------------------

    def _set_status(
        self,
        in_progress: bool,
        stage: str | None = None,
        progress: float = 0.0,
        message: str | None = None,
    ) -> None:
        self._status = {
            "in_progress": in_progress,
            "stage": stage,
            "progress": progress,
            "message": message,
        }

    def get_status(self) -> dict:
        """Current update status.

        While this process drives an operation, the in-memory status wins. Otherwise
        the status file written by the detached runner is consulted, so after
        teslapi.service restarts the UI still sees "running", then "completed" or
        "rolled_back".
        """
        if self._status["in_progress"] or settings.dev_mode:
            return dict(self._status)
        persisted = self._read_persisted_status()
        if persisted is None:
            return dict(self._status)
        self._reconcile_history(persisted)
        return self._status_from_persisted(persisted)

    # Alias matching the router's name for the endpoint.
    def get_update_status(self) -> dict:
        return self.get_status()

    def _read_persisted_status(self) -> dict | None:
        """Read and validate the runner's status file; None if absent or unusable."""
        try:
            path = Path(self.STATUS_FILE)
            if not path.is_file():
                return None
            data = json.loads(path.read_text())
        except Exception as exc:
            logger.warning("Ignoring unreadable update status file: %s", exc)
            return None
        if not isinstance(data, dict):
            logger.warning("Ignoring update status file: not a JSON object")
            return None
        state = data.get("state")
        if state != "running" and state not in self._TERMINAL_STATES:
            logger.warning("Ignoring update status file: unknown state %r", state)
            return None
        for key in ("stage", "message", "from_version", "to_version", "method",
                    "unit", "timestamp"):
            value = data.get(key)
            if value is not None and not isinstance(value, str):
                data[key] = str(value)
        if state == "running" and self._is_stale(data.get("timestamp")):
            data = dict(data)
            data["state"] = "failed"
            data["stale"] = True
            data["message"] = (
                "The update runner stopped without reporting a result. "
                "Check the installed version and journalctl"
                + (f" -u {data['unit']}" if data.get("unit") else "") + "."
            )
        return data

    def _is_stale(self, timestamp: str | None) -> bool:
        if not timestamp:
            return True
        try:
            ts = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError:
            return True
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age = (datetime.now(timezone.utc) - ts).total_seconds()
        return age > self.STATUS_STALE_SECONDS

    def _status_from_persisted(self, data: dict) -> dict:
        state = data["state"]
        running = state == "running"
        stage = (data.get("stage") or "starting") if running else None
        if running:
            progress = self._RUNNING_PROGRESS.get(stage, 0.5)
        else:
            progress = 1.0 if state == "completed" else 0.0
        return {
            "in_progress": running,
            "stage": stage,
            "progress": progress,
            "message": data.get("message"),
            "result": state,
            "from_version": data.get("from_version"),
            "to_version": data.get("to_version"),
            "timestamp": data.get("timestamp"),
            "unit": data.get("unit") or None,
        }

    def _persisted_update_running(self) -> bool:
        if settings.dev_mode:
            return False
        data = self._read_persisted_status()
        return bool(data and data["state"] == "running")

    def _write_persisted_status(self, data: dict) -> None:
        """Atomically replace the status file."""
        path = Path(self.STATUS_FILE)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2))
        os.replace(tmp, path)

    def _reconcile_history(self, data: dict) -> None:
        """Copy a finished detached result into update history exactly once, and
        drop staging left behind by finished runs."""
        state = data["state"]
        if state not in self._TERMINAL_STATES:
            return
        self._cleanup_finished_runs()
        if data.get("history_recorded"):
            return
        key = (data.get("unit"), data.get("timestamp"), state)
        if key in self._recorded_results:
            return
        self._recorded_results.add(key)
        records = self._load_history()
        records.append({
            "version": data.get("to_version") or "unknown",
            "from_version": data.get("from_version") or "unknown",
            "timestamp": data.get("timestamp") or datetime.now(timezone.utc).isoformat(),
            "success": state == "completed",
            "method": data.get("method") or "github",
            "message": data.get("message") or state,
        })
        self._save_history(records[-50:])
        if data.get("stale"):
            # Persist the stale "running" file as failed so it is not re-counted.
            data = {k: v for k, v in data.items() if k != "stale"}
        try:
            self._write_persisted_status({**data, "history_recorded": True})
        except Exception as exc:
            logger.warning("Could not mark update status as recorded: %s", exc)

    def _reconcile_persisted(self) -> dict | None:
        """Read the status file and record a finished result before anyone
        overwrites it. Returns the (validated) persisted status."""
        persisted = self._read_persisted_status()
        if persisted is not None:
            self._reconcile_history(persisted)
        return persisted

    def _cleanup_finished_runs(self) -> None:
        """Remove per-run staging dirs (UPDATE_DIR/<unit>) and the legacy
        UPDATE_DIR/extract. Only called once the status file is terminal, so no
        runner is using them. Uploads and downloads live at the top level of
        UPDATE_DIR and are left alone."""
        if self._status["in_progress"]:
            return
        try:
            names = os.listdir(self.UPDATE_DIR)
        except OSError:
            return
        for name in names:
            if name != "extract" and not (
                    name.startswith("teslapi-updater-") and self._UNIT_RE.match(name)):
                continue
            path = os.path.join(self.UPDATE_DIR, name)
            if os.path.islink(path) or not os.path.isdir(path):
                continue
            shutil.rmtree(path, ignore_errors=True)

    # ------------------------------------------------------------------
    # Version helpers
    # ------------------------------------------------------------------

    async def get_current_version(self) -> str:
        """Read the installed version string from the VERSION file."""
        if settings.dev_mode:
            return "1.0.0"

        try:
            path = Path(self.CURRENT_VERSION_FILE)
            if path.exists():
                text = path.read_text().strip()
                # VERSION file may have version on first line, commit hash on second
                return text.splitlines()[0]
        except Exception as exc:
            logger.warning("Could not read VERSION file: %s", exc)
        return "0.0.0"

    @staticmethod
    def _parse_semver(version: str) -> tuple[int, ...]:
        """Parse a semver string like '1.2.3' into a comparable tuple."""
        # Strip leading 'v' if present
        version = version.lstrip("vV").strip()
        parts = []
        for part in version.split(".")[:3]:
            # Handle pre-release suffixes like 1.0.0-beta by taking only digits
            digits = ""
            for ch in part:
                if ch.isdigit():
                    digits += ch
                else:
                    break
            parts.append(int(digits) if digits else 0)
        while len(parts) < 3:
            parts.append(0)
        return tuple(parts)

    # ------------------------------------------------------------------
    # Check for updates
    # ------------------------------------------------------------------

    async def check_for_updates(self) -> dict:
        """Check GitHub releases API for a newer version.

        Returns a dict matching the UpdateInfo schema.
        """
        current = await self.get_current_version()

        if settings.dev_mode:
            return {
                "available": True,
                "status": "update_available",
                "current_version": current,
                "latest_version": "1.1.0",
                "changelog": (
                    "## What's New in v1.1.0\n\n"
                    "- OTA update system with rollback support\n"
                    "- Improved dashcam event viewer performance\n"
                    "- Fixed WiFi reconnection after sleep\n"
                    "- Updated dependencies"
                ),
                "download_url": "https://github.com/nickpdawson/TeslaPi/releases/download/v1.1.0/teslapi.tar.gz",
                "published_at": "2026-04-08T12:00:00Z",
                "size_bytes": 4_500_000,
            }

        url = f"https://api.github.com/repos/{self.GITHUB_REPO}/releases/latest"
        try:
            async with httpx.AsyncClient(timeout=15) as client:
                resp = await client.get(url, headers={"Accept": "application/vnd.github+json"})
                resp.raise_for_status()
                data = resp.json()
        except httpx.HTTPStatusError as exc:
            # 404 on /releases/latest is ambiguous: either the repo has no releases
            # yet, or it's misconfigured/inaccessible. So it's NEITHER a confident
            # "up to date" (don't assert a positive check) NOR a transient error to
            # retry-storm. Mark it distinctly ("no_releases") so the loop skips it to
            # the next scheduled check without stamping last_check or backing off.
            if exc.response is not None and exc.response.status_code == 404:
                logger.info("GitHub: /releases/latest returned 404 (no releases or repo inaccessible)")
                return {
                    "available": False,
                    "status": "no_releases",
                    "current_version": current,
                    "latest_version": None,
                    "changelog": None,
                    "download_url": None,
                    "published_at": None,
                    "size_bytes": None,
                    "no_releases": True,
                }
            logger.error("GitHub release check failed: %s", exc)
            return {
                "available": False, "status": "error", "current_version": current,
                "latest_version": None, "changelog": None, "download_url": None,
                "published_at": None, "size_bytes": None, "error": str(exc),
            }
        except Exception as exc:
            # Network / timeout / JSON decode — a real, transient failure.
            logger.error("GitHub release check failed: %s", exc)
            return {
                "available": False,
                "status": "error",
                "current_version": current,
                "latest_version": None,
                "changelog": None,
                "download_url": None,
                "published_at": None,
                "size_bytes": None,
                # Explicit failure marker: this dict looks like "up to date" but the
                # check did NOT succeed. Callers (the auto-check loop) must not treat
                # it as a successful check.
                "error": str(exc),
            }

        latest_tag = data.get("tag_name", "0.0.0")
        latest_parsed = self._parse_semver(latest_tag)
        current_parsed = self._parse_semver(current)

        # Find the tarball asset
        download_url: str | None = None
        size_bytes: int | None = None
        for asset in data.get("assets", []):
            name = asset.get("name", "")
            if name.endswith(".tar.gz") or name.endswith(".tgz"):
                download_url = asset.get("browser_download_url")
                size_bytes = asset.get("size")
                break

        is_available = latest_parsed > current_parsed
        return {
            "available": is_available,
            "status": "update_available" if is_available else "up_to_date",
            "current_version": current,
            "latest_version": latest_tag,
            "changelog": data.get("body"),
            "download_url": download_url,
            "published_at": data.get("published_at"),
            "size_bytes": size_bytes,
        }

    # ------------------------------------------------------------------
    # Download
    # ------------------------------------------------------------------

    async def download_update(self, url: str, version: str) -> str:
        """Download a release tarball to a temporary directory.

        Returns the path to the downloaded file.
        """
        if settings.dev_mode:
            # Simulate download with progress
            for pct in (0.1, 0.3, 0.5, 0.7, 0.9, 1.0):
                self._set_status(True, "downloading", pct, f"Downloading v{version}...")
                await asyncio.sleep(0.4)
            fake_path = os.path.join(self.UPDATE_DIR, "teslapi.tar.gz")
            os.makedirs(self.UPDATE_DIR, exist_ok=True)
            Path(fake_path).write_text("mock-tarball")
            return fake_path

        os.makedirs(self.UPDATE_DIR, exist_ok=True)
        dest = os.path.join(self.UPDATE_DIR, f"teslapi-{version}.tar.gz")

        try:
            async with httpx.AsyncClient(timeout=300, follow_redirects=True) as client:
                async with client.stream("GET", url) as resp:
                    resp.raise_for_status()
                    total = int(resp.headers.get("content-length", 0))
                    downloaded = 0
                    with open(dest, "wb") as fh:
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            fh.write(chunk)
                            downloaded += len(chunk)
                            if total > 0:
                                pct = downloaded / total
                            else:
                                pct = 0.0
                            self._set_status(
                                True, "downloading", pct,
                                f"Downloading v{version}... ({downloaded // 1024}KB)",
                            )
        except Exception as exc:
            logger.error("Download failed: %s", exc)
            raise RuntimeError(f"Failed to download update: {exc}") from exc

        # Verify file was written
        if not os.path.isfile(dest) or os.path.getsize(dest) == 0:
            raise RuntimeError("Downloaded file is empty or missing")

        return dest

    # ------------------------------------------------------------------
    # Backup / Rollback
    # ------------------------------------------------------------------

    async def create_backup(self) -> str:
        """Backup the current installation to the rollback directory.

        Returns the backup directory path.
        """
        self._set_status(True, "backing_up", 0.0, "Backing up current installation...")

        if settings.dev_mode:
            await asyncio.sleep(0.5)
            self._set_status(True, "backing_up", 1.0, "Backup complete")
            return self.BACKUP_DIR

        backup = self.BACKUP_DIR
        # Wipe previous backup
        if os.path.exists(backup):
            shutil.rmtree(backup)
        os.makedirs(backup, exist_ok=True)

        # Copy each install path
        for label, src in self.INSTALL_PATHS.items():
            dst = os.path.join(backup, label)
            if os.path.isdir(src):
                shutil.copytree(src, dst)
            elif os.path.isfile(src):
                shutil.copy2(src, dst)
            else:
                logger.warning("Backup: source %s does not exist, skipping", src)

        self._set_status(True, "backing_up", 1.0, "Backup complete")
        return backup

    async def rollback(self) -> bool:
        """Restore the backed-up version.

        Returns True on success. Raises UpdateBusyError while a detached update
        is still running.
        """
        if settings.dev_mode:
            self._set_status(True, "rolling_back", 0.5, "Rolling back (dev mode)...")
            await asyncio.sleep(1)
            self._set_status(False, None, 0, "Rollback simulated")
            return True

        async with self._lock:
            persisted = self._reconcile_persisted()
            if persisted is not None and persisted["state"] == "running":
                raise UpdateBusyError("An update is running; rollback refused")
            try:
                backup = self._validate_backup_dir(self.BACKUP_DIR, must_exist=True)
            except ValueError as exc:
                logger.error("Rollback refused: %s", exc)
                return False

            self._set_status(True, "rolling_back", 0.5, "Restoring the previous version...")
            message = "Rollback failed"
            try:
                ok, message = await self._rollback_locked(backup)
                return ok
            finally:
                self._set_status(False, None, 1.0 if message.startswith("Rolled back") else 0.0,
                                 message)

    async def _rollback_locked(self, backup: str) -> tuple[bool, str]:
        from_version = await self.get_current_version()
        rollback_version = "unknown"
        try:
            vfile = Path(self._backup_entry(backup, "version"))
            if vfile.is_file():
                rollback_version = vfile.read_text().strip().splitlines()[0]
        except Exception:
            pass

        # Only touch the mount if / is actually read-only now; remounting a
        # read-write root read-only afterwards would break the running system.
        root_was_ro = await self._root_is_readonly()
        try:
            if root_was_ro:
                await self._remount_rw()
            for label, dst in self.INSTALL_PATHS.items():
                src = self._backup_entry(backup, label)
                if not os.path.exists(src):
                    continue
                if os.path.isdir(dst):
                    shutil.rmtree(dst)
                elif os.path.isfile(dst):
                    os.remove(dst)
                if os.path.isdir(src):
                    shutil.copytree(src, dst)
                else:
                    shutil.copy2(src, dst)
        except Exception as exc:
            logger.error("Rollback failed: %s", exc)
            return False, f"Rollback failed: {exc}"
        finally:
            if root_was_ro:
                await self._remount_ro()

        # Files are restored. Restart from a transient unit outside this service's
        # cgroup: an in-cgroup `systemctl restart teslapi` kills this process
        # mid-call. Record the result first; the restarted service reads it back.
        unit = self._unit_name("teslapi-rollback")
        message = f"Rolled back from {from_version} to {rollback_version}."
        try:
            self._write_persisted_status({
                "state": "rolled_back",
                "stage": "",
                "message": message,
                "from_version": from_version,
                "to_version": rollback_version,
                "method": "rollback",
                "unit": unit,
                "timestamp": self._now_z(),
            })
        except Exception as exc:
            logger.warning("Could not write rollback status: %s", exc)

        res = await script_runner.run(
            self.SYSTEMD_RUN,
            [
                f"--unit={unit}", "--no-block", "--collect", "--quiet",
                "--description=TeslaPi rollback restart",
                self.SYSTEMCTL, "restart", "teslapi.service",
            ],
            timeout=30,
        )
        if res.returncode != 0:
            logger.error("Rollback restored files but could not start the restart unit: %s",
                         res.stderr)
            message = ("Rollback restored the files but could not restart "
                       "teslapi.service. Restart it manually.")
            try:
                self._write_persisted_status({
                    "state": "failed",
                    "stage": "",
                    "message": message,
                    "from_version": from_version,
                    "to_version": rollback_version,
                    "method": "rollback",
                    "unit": unit,
                    "timestamp": self._now_z(),
                })
            except Exception as exc:
                logger.warning("Could not write rollback status: %s", exc)
            return False, message
        return True, message

    # ------------------------------------------------------------------
    # Apply update
    # ------------------------------------------------------------------

    async def apply_update(self, tarball_path: str, method: str = "github") -> dict:
        """Apply an update from a tarball staged under UPDATE_DIR.

        In production this only validates the package and starts deploy/update.sh
        in its own transient systemd unit, then returns. The runner installs,
        restarts teslapi.service, checks health, rolls back if needed and records
        the outcome in STATUS_FILE; get_status() reports it after the restart.
        Returns an UpdateResult dict (``pending`` is True once the runner started).
        """
        async with self._lock:
            return await self._apply_update_inner(tarball_path, method)

    async def _apply_update_inner(self, tarball_path: str, method: str = "github") -> dict:
        from_version = await self.get_current_version()

        if settings.dev_mode:
            return await self._apply_update_dev(from_version, method)

        to_version = "unknown"
        launched = False
        busy = False
        try:
            # Record a finished detached result before this run overwrites it.
            persisted = self._reconcile_persisted()
            if persisted is not None and persisted["state"] == "running":
                busy = True
                raise UpdateBusyError("An update is already running")

            tarball = self._validate_tarball_path(tarball_path)
            backup_dir = self._validate_backup_dir(self.BACKUP_DIR, must_exist=False)

            # --- 1. Stage into UPDATE_DIR/<unit>; update.sh removes it when done ---
            self._set_status(True, "installing", 0.1, "Checking update package...")
            unit = self._unit_name("teslapi-updater")
            run_dir = os.path.join(os.path.realpath(self.UPDATE_DIR), unit)
            os.makedirs(run_dir)
            staged = os.path.join(run_dir, os.path.basename(tarball))
            os.replace(tarball, staged)
            tarball = staged
            extract_dir = os.path.join(run_dir, "extract")
            os.makedirs(extract_dir)

            res = await script_runner.run(
                "tar", ["xzf", tarball, "-C", extract_dir],
                timeout=120,
            )
            if res.returncode != 0:
                raise RuntimeError(f"Tarball extraction failed: {res.stderr}")

            install_sh = self._find_install_sh(extract_dir)
            if not install_sh:
                raise RuntimeError("install.sh not found in update package")
            pkg_dir = os.path.dirname(install_sh)
            update_sh = self._select_update_sh(pkg_dir)
            cleanup_dir = None
            if self._script_supports(update_sh, "--cleanup-dir"):
                cleanup_dir = os.path.join(self.UPDATE_DIR, unit)

            version_file = os.path.join(pkg_dir, "VERSION")
            if os.path.isfile(version_file):
                lines = Path(version_file).read_text().strip().splitlines()
                if lines:
                    to_version = lines[0]

            # --- 2. Hand off to a survivor unit outside teslapi.service ---
            self._write_persisted_status({
                "state": "running",
                "stage": "starting",
                "message": f"Starting update to {to_version}...",
                "from_version": from_version,
                "to_version": to_version,
                "method": method,
                "unit": unit,
                "timestamp": self._now_z(),
            })
            self._set_status(True, "installing", 0.2, f"Starting update to {to_version}...")
            res = await script_runner.run(
                self.SYSTEMD_RUN,
                self._updater_unit_argv(unit, update_sh, tarball, backup_dir, method,
                                        cleanup_dir),
                timeout=30,
            )
            if res.returncode != 0:
                raise RuntimeError(
                    f"Could not start the update unit (exit {res.returncode}): "
                    f"{res.stderr.strip()}"
                )
            launched = True

            message = (
                f"Update to {to_version} started in {unit}. TeslaPi will restart, "
                "check its health, and roll back automatically if it fails."
            )
            self._set_status(False, None, 0.2, message)
            return {
                "success": True,
                "pending": True,
                "from_version": from_version,
                "to_version": to_version,
                "message": message,
                "rolled_back": False,
                "unit": unit,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }

        except Exception as exc:
            # Nothing was installed and the service was not restarted, so there is
            # nothing to roll back.
            logger.error("Update failed before install: %s", exc)
            result = {
                "success": False,
                "from_version": from_version,
                "to_version": to_version,
                "message": str(exc),
                "rolled_back": False,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            if not busy:
                try:
                    self._write_persisted_status({
                        "state": "failed",
                        "stage": "",
                        "message": f"Update not started: {exc}",
                        "from_version": from_version,
                        "to_version": to_version,
                        "method": method,
                        "unit": "",
                        "timestamp": self._now_z(),
                        "history_recorded": True,
                    })
                except Exception as write_exc:
                    logger.warning("Could not write update status: %s", write_exc)
                await self._record_history(result, method=method)
            self._set_status(False, None, 0, str(exc))
            return result

        finally:
            # The runner still needs the tarball and its update.sh/rollback.sh, so
            # only clean staging when nothing was launched. A busy refusal must not
            # touch it either: the running update is using it.
            if not launched and not busy:
                try:
                    if os.path.exists(self.UPDATE_DIR):
                        shutil.rmtree(self.UPDATE_DIR)
                except Exception:
                    pass

    async def _apply_update_dev(self, from_version: str, method: str) -> dict:
        """Simulated update for dev mode. Never calls systemd-run."""
        try:
            await self.create_backup()
            for stage, pct, msg, delay in [
                ("installing", 0.2, "Extracting update...", 0.5),
                ("installing", 0.5, "Running installer...", 1.0),
                ("restarting", 0.7, "Restarting services...", 0.8),
                ("verifying", 0.9, "Verifying health...", 0.5),
            ]:
                self._set_status(True, stage, pct, msg)
                await asyncio.sleep(delay)

            result = {
                "success": True,
                "from_version": from_version,
                "to_version": "1.1.0",
                "message": "Update applied successfully (dev mode)",
                "rolled_back": False,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            await self._record_history(result, method=method)
            self._set_status(False, None, 1.0, "Update complete!")
            return result
        finally:
            try:
                if os.path.exists(self.UPDATE_DIR):
                    shutil.rmtree(self.UPDATE_DIR)
            except Exception:
                pass

    def _updater_unit_argv(
        self, unit: str, update_sh: str, tarball: str, backup_dir: str, method: str,
        cleanup_dir: str | None = None,
    ) -> list[str]:
        """argv for systemd-run. Every value is a separate argument; no shell."""
        argv = [
            f"--unit={unit}",
            "--no-block",
            "--collect",
            "--quiet",
            "--description=TeslaPi OTA update",
            self.BASH, update_sh,
            "--status-file", self.STATUS_FILE,
            "--method", method,
            "--unit", unit,
        ]
        if cleanup_dir:
            argv += ["--cleanup-dir", cleanup_dir]
        return argv + ["--", tarball, backup_dir]

    async def apply_uploaded_update(self, tarball_path: str) -> dict:
        """Apply an update from an already-saved uploaded tarball.

        The router streams the upload to ``tarball_path`` (under UPDATE_DIR, with a
        size cap and a basename-sanitized filename); apply_update re-validates that
        the path is inside UPDATE_DIR before using it.
        """
        return await self.apply_update(tarball_path, method="upload")

    # ------------------------------------------------------------------
    # Download-and-apply combo
    # ------------------------------------------------------------------

    async def download_and_apply(self) -> dict:
        """Check for update, download it, and apply it."""
        info = await self.check_for_updates()
        if not info["available"] or not info.get("download_url"):
            # Report the check outcome honestly rather than a blanket "no update":
            # an errored or no-releases check is NOT the same as "you're up to date".
            status = info.get("status")
            if status == "error":
                message = f"Could not check for updates: {info.get('error', 'unknown error')}"
            elif status == "no_releases":
                message = "No releases found (repository may have no releases or be inaccessible)"
            elif not info["available"]:
                message = "No update available"
            else:
                message = "No download URL found"
            return {
                "success": False,
                "from_version": info["current_version"],
                "to_version": info.get("latest_version", "unknown"),
                "message": message,
                "rolled_back": False,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }

        tarball = await self.download_update(info["download_url"], info["latest_version"])
        return await self.apply_update(tarball)

    # ------------------------------------------------------------------
    # History
    # ------------------------------------------------------------------

    async def get_update_history(self) -> list[dict]:
        """Return the list of past update records."""
        if settings.dev_mode:
            return [
                {
                    "version": "1.0.0",
                    "from_version": "0.9.0",
                    "timestamp": "2026-04-01T10:00:00Z",
                    "success": True,
                    "method": "github",
                    "message": "Updated from 0.9.0 to 1.0.0",
                },
            ]
        # A detached result may have finished without get_status() being polled.
        self._reconcile_persisted()
        return self._load_history()

    def _load_history(self) -> list[dict]:
        try:
            path = Path(self.HISTORY_FILE)
            if path.exists():
                data = json.loads(path.read_text())
                if isinstance(data, list):
                    return data
                logger.warning("Update history is not a list; ignoring it")
        except Exception as exc:
            logger.warning("Could not read update history: %s", exc)
        return []

    def _save_history(self, records: list[dict]) -> None:
        try:
            path = Path(self.HISTORY_FILE)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(records, indent=2))
        except Exception as exc:
            logger.warning("Could not write update history: %s", exc)

    async def _write_history(self, records: list[dict]) -> None:
        self._save_history(records)

    async def _record_history(self, result: dict, method: str) -> None:
        records = await self.get_update_history()
        records.append({
            "version": result["to_version"],
            "from_version": result["from_version"],
            "timestamp": result["timestamp"],
            "success": result["success"],
            "method": method,
            "message": result["message"],
        })
        # Keep last 50 entries
        records = records[-50:]
        await self._write_history(records)

    # ------------------------------------------------------------------
    # Auto-update config
    # ------------------------------------------------------------------

    # Backoff between retries after a FAILED auto-check (short — don't wait the full
    # interval when the last attempt errored).
    AUTO_CHECK_RETRY_SECONDS = 900  # 15 minutes

    def _auto_update_defaults(self) -> dict:
        return {
            "enabled": False,
            "interval_hours": 24,
            "last_check": None,       # time of last SUCCESSFUL check
            "update_available": False,
            "latest_version": None,
        }

    async def get_auto_update_config(self) -> dict:
        if settings.dev_mode:
            return self._auto_update_defaults()
        cfg = self._auto_update_defaults()
        try:
            path = Path(self.AUTO_UPDATE_FILE)
            if path.exists():
                cfg.update(json.loads(path.read_text()))
        except Exception as exc:
            logger.warning("Could not read auto-update config: %s", exc)
        return cfg

    def _write_auto_update_config(self, cfg: dict) -> None:
        if settings.dev_mode:
            return
        try:
            path = Path(self.AUTO_UPDATE_FILE)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(cfg, indent=2))
        except Exception as exc:
            logger.warning("Could not write auto-update config: %s", exc)

    async def set_auto_update_config(self, enabled: bool, interval_hours: int) -> dict:
        # Merge over existing so last_check / update_available / latest_version survive
        # a toggle change (previously a save reset them).
        cfg = await self.get_auto_update_config()
        cfg["enabled"] = enabled
        cfg["interval_hours"] = interval_hours
        self._write_auto_update_config(cfg)
        return cfg

    async def _record_auto_check_result(self, info: dict) -> None:
        """Persist a SUCCESSFUL auto-check so the UI (via GET /updates/auto-check)
        can surface it: last_check time plus whether an update is available."""
        cfg = await self.get_auto_update_config()
        cfg["last_check"] = datetime.now(timezone.utc).isoformat()
        cfg["update_available"] = bool(info.get("available"))
        cfg["latest_version"] = info.get("latest_version")
        self._write_auto_update_config(cfg)

    async def run_auto_check_loop(self) -> None:
        """Background loop that periodically checks for updates per the persisted
        config. CHECKS ONLY — never auto-applies (unattended root updates are unsafe;
        applying stays a manual, explicit action). Persists the result (surfaced by
        GET /updates/auto-check) and logs when an update is available. On a failed
        check it retries after a short backoff rather than waiting the full interval.
        Started once from the app lifespan.
        """
        logger.info("Auto-update-check loop started")
        try:
            while True:
                cfg = await self.get_auto_update_config()
                try:
                    interval_hours = max(1, int(cfg.get("interval_hours", 24)))
                except (TypeError, ValueError):
                    interval_hours = 24
                interval_seconds = interval_hours * 3600

                if not (cfg.get("enabled") and not settings.dev_mode):
                    # Disabled — re-read the config hourly so a re-enable is picked up.
                    await asyncio.sleep(min(3600, interval_seconds))
                    continue

                backoff = min(self.AUTO_CHECK_RETRY_SECONDS, interval_seconds)
                try:
                    info = await self.check_for_updates()
                except Exception as exc:
                    # Retry-correct: a transient failure backs off briefly instead of
                    # blocking the next attempt for the full interval.
                    logger.warning("Auto-check failed: %s; retrying in %ds", exc, backoff)
                    await asyncio.sleep(backoff)
                    continue

                # check_for_updates swallows GitHub errors and returns a dict with an
                # "error" marker (looks like "up to date" but isn't a real result) —
                # treat that as a failed check, NOT a successful one.
                if info.get("error"):
                    logger.warning("Auto-check: GitHub check failed: %s; retrying in %ds",
                                   info["error"], backoff)
                    await asyncio.sleep(backoff)
                    continue

                # 404/no-releases is indeterminate — don't record it as a successful
                # "up to date" check, but don't retry-storm either. Wait for the next
                # scheduled interval.
                if info.get("no_releases"):
                    logger.info("Auto-check: no releases to compare against; next check in %dh", interval_hours)
                    await asyncio.sleep(interval_seconds)
                    continue

                await self._record_auto_check_result(info)
                if info.get("available"):
                    logger.info(
                        "Auto-check: update %s available (current %s)",
                        info.get("latest_version"), info.get("current_version"),
                    )
                await asyncio.sleep(interval_seconds)
        except asyncio.CancelledError:
            logger.info("Auto-update-check loop cancelled")
            raise

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    _UNIT_RE = re.compile(r"^[a-z-]+-[0-9]{14}-[0-9]{1,7}$")

    @classmethod
    def _unit_name(cls, prefix: str) -> str:
        stamp = time.strftime("%Y%m%d%H%M%S", time.gmtime())
        unit = f"{prefix}-{stamp}-{time.time_ns() % 10_000_000}"
        if not cls._UNIT_RE.match(unit):
            raise ValueError(f"Bad unit name: {unit!r}")
        return unit

    @staticmethod
    def _backup_entry(backup: str, label: str) -> str:
        """Path of one backed-up item. create_backup() writes "version";
        deploy/update.sh writes "VERSION" (same as rollback.sh expects)."""
        path = os.path.join(backup, label)
        if label == "version" and not os.path.exists(path):
            upper = os.path.join(backup, "VERSION")
            if os.path.exists(upper):
                return upper
        return path

    @staticmethod
    def _now_z() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def _reject_unsafe_path(path: str, what: str) -> None:
        if not isinstance(path, str) or not path:
            raise ValueError(f"{what}: empty path")
        if "\x00" in path or any(ord(c) < 32 for c in path):
            raise ValueError(f"{what}: control characters in path")
        if not os.path.isabs(path):
            raise ValueError(f"{what}: path must be absolute")
        if ".." in Path(path).parts:
            raise ValueError(f"{what}: path must not contain '..'")

    def _inside_update_dir(self, path: str, what: str) -> str:
        self._reject_unsafe_path(path, what)
        root = os.path.realpath(self.UPDATE_DIR)
        real = os.path.realpath(path)
        if real == root or os.path.commonpath([real, root]) != root:
            raise ValueError(f"{what}: must be inside {self.UPDATE_DIR}")
        return real

    def _validate_tarball_path(self, path: str) -> str:
        """Return the resolved tarball path, or raise ValueError."""
        real = self._inside_update_dir(path, "Update package")
        if not (real.endswith(".tar.gz") or real.endswith(".tgz")):
            raise ValueError("Update package: must be a .tar.gz or .tgz file")
        if not os.path.isfile(real):
            raise ValueError("Update package: file not found")
        return real

    def _validate_staged_file(self, path: str) -> str:
        real = self._inside_update_dir(path, "update.sh")
        if not os.path.isfile(real):
            raise ValueError("update.sh not found in update package")
        return real

    @staticmethod
    def _script_supports(path: str, option: str) -> bool:
        """True if update.sh parses `option` (a case arm like `--status-file)`)."""
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                text = fh.read(512 * 1024)
        except OSError:
            return False
        return re.search(rf"^\s*{re.escape(option)}\)", text, re.MULTILINE) is not None

    def _select_update_sh(self, pkg_dir: str) -> str:
        """Pick the runner: the installed update.sh, else the package's own.

        Whichever is used must parse --status-file. A legacy positional-only
        update.sh would read "--status-file" as the tarball and STATUS_FILE as
        the backup dir, then rm -rf and recreate it as a directory.
        """
        candidates = []
        installed = self.INSTALLED_UPDATE_SH
        if installed and os.path.isfile(installed) and not os.path.islink(installed):
            candidates.append(installed)
        staged = os.path.join(pkg_dir, "update.sh")
        if os.path.isfile(staged):
            candidates.append(self._validate_staged_file(staged))
        if not candidates:
            raise ValueError("update.sh not found in update package")
        for path in candidates:
            if self._script_supports(path, "--status-file"):
                return path
        raise RuntimeError(
            "update.sh does not support --status-file (legacy runner): "
            + ", ".join(candidates)
            + ". Refusing to start. Apply a package that ships a current update.sh, "
            "or run deploy/update.sh by hand."
        )

    def _validate_backup_dir(self, path: str, must_exist: bool) -> str:
        """The backup dir is wiped and restored as root: allow only BACKUP_DIR."""
        self._reject_unsafe_path(path, "Backup dir")
        if os.path.islink(path):
            raise ValueError("Backup dir: must not be a symlink")
        real = os.path.realpath(path)
        if real != os.path.realpath(self.BACKUP_DIR):
            raise ValueError(f"Backup dir: must be {self.BACKUP_DIR}")
        if must_exist:
            if not os.path.isdir(real):
                raise ValueError(f"No rollback backup found at {self.BACKUP_DIR}")
            if not any(os.path.exists(os.path.join(real, label))
                       for label in ("backend", "frontend")):
                raise ValueError("Backup has no backend or frontend")
        return real

    # Same search as deploy/update.sh: `find -maxdepth 3`, shallowest first,
    # then by name, so both pick the same install.sh.
    INSTALL_SH_MAX_DEPTH = 3

    @classmethod
    def _find_install_sh(cls, extract_dir: str) -> str | None:
        """Locate install.sh inside an extracted tarball directory."""
        found = []
        for root, dirs, files in os.walk(extract_dir):
            rel = os.path.relpath(root, extract_dir)
            depth = 1 if rel == "." else len(Path(rel).parts) + 1
            if depth >= cls.INSTALL_SH_MAX_DEPTH:
                dirs[:] = []
            if depth > cls.INSTALL_SH_MAX_DEPTH:
                continue
            path = os.path.join(root, "install.sh")
            if "install.sh" in files and os.path.isfile(path) and not os.path.islink(path):
                found.append((depth, path))
        return min(found)[1] if found else None

    async def _root_is_readonly(self) -> bool:
        """True if / is mounted read-only (the `ro` mount option, not the `ro`
        inside `errors=remount-ro`)."""
        opts = ""
        try:
            with open(self.MOUNTINFO_FILE, encoding="utf-8") as fh:
                for line in fh:
                    fields = line.split()
                    # id parent maj:min root mountpoint options ...; last match wins
                    if len(fields) > 5 and fields[4] == "/":
                        opts = fields[5]
        except OSError:
            res = await script_runner.run("findmnt", ["-no", "OPTIONS", "/"], timeout=10)
            if res.returncode == 0 and res.stdout.strip():
                opts = res.stdout.strip().splitlines()[-1]
        return "ro" in opts.strip().split(",")

    @staticmethod
    async def _remount_rw() -> None:
        res = await script_runner.run("sudo", ["mount", "-o", "remount,rw", "/"], timeout=10)
        if res.returncode != 0:
            raise RuntimeError(f"Failed to remount rootfs rw: {res.stderr}")

    @staticmethod
    async def _remount_ro() -> None:
        res = await script_runner.run("sudo", ["mount", "-o", "remount,ro", "/"], timeout=10)
        if res.returncode != 0:
            logger.warning("Could not remount rootfs ro: %s", res.stderr)


# Module-level singleton
updater = Updater()
