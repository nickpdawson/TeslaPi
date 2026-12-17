"""Phase 1f: OTA apply/rollback run outside teslapi.service's cgroup.

Python side: apply/rollback must hand the restart to `systemd-run` with a plain
argv, refuse paths outside the staging/backup dirs, and read the detached
runner's status file back after the restart.

Shell side: deploy/update.sh is run as a subprocess with test overrides to check
the health-check, rollback and status-file logic.
"""

import asyncio
import http.server
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from backend.config import settings
from backend.services import script_runner
from backend.services import updater as updater_mod
from backend.services.script_runner import ScriptResult
from backend.services.updater import Updater, UpdateBusyError

REPO = Path(__file__).resolve().parents[2]
UPDATE_SH = REPO / "deploy" / "update.sh"
ROLLBACK_SH = REPO / "deploy" / "rollback.sh"


# ---------------------------------------------------------------------------
# Python fixtures
# ---------------------------------------------------------------------------

class FakeRunner:
    """Records script_runner.run calls. Runs `tar` for real; everything else
    returns the configured result without executing."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str]]] = []
        self.results: dict[str, ScriptResult] = {}

    async def run(self, script, args=None, timeout=30, cwd=None, env=None, input_data=None):
        args = list(args or [])
        self.calls.append((script, args))
        if script == "tar":
            proc = subprocess.run([script, *args], capture_output=True, text=True)
            return ScriptResult(proc.returncode, proc.stdout, proc.stderr, 0.0)
        return self.results.get(script, ScriptResult(0, "", "", 0.0))

    def calls_to(self, script):
        return [a for s, a in self.calls if s == script]


@pytest.fixture
def runner(monkeypatch):
    fake = FakeRunner()
    monkeypatch.setattr(script_runner, "run", fake.run)
    return fake


@pytest.fixture
def prod(tmp_path, monkeypatch, runner):
    """An Updater in production mode with every path under tmp_path."""
    monkeypatch.setattr(settings, "dev_mode", False)
    u = Updater()
    u.UPDATE_DIR = str(tmp_path / "staging")
    u.BACKUP_DIR = str(tmp_path / "mutable" / "rollback")
    u.STATUS_FILE = str(tmp_path / "mutable" / "update-status.json")
    u.HISTORY_FILE = str(tmp_path / "mutable" / "update-history.json")
    u.INSTALLED_UPDATE_SH = str(tmp_path / "opt" / "deploy" / "update.sh")  # absent
    u.MOUNTINFO_FILE = str(tmp_path / "no-mountinfo")  # falls back to findmnt
    version = tmp_path / "opt" / "VERSION"
    version.parent.mkdir(parents=True)
    version.write_text("0.4.0\nabc123\n")
    u.CURRENT_VERSION_FILE = str(version)
    install = tmp_path / "install"
    u.INSTALL_PATHS = {
        "backend": str(install / "backend"),
        "frontend": str(install / "www"),
        "version": str(version),
    }
    return u


LEGACY_UPDATE_SH = """#!/bin/bash
# positional-only runner from before the detached restart
set -euo pipefail
TARBALL="$1"
BACKUP_DIR="$2"
rm -rf "$BACKUP_DIR"
mkdir -p "$BACKUP_DIR"
"""


def make_package(dest_dir: Path, name="teslapi-0.5.0.tar.gz", version="0.5.0",
                 with_update_sh=True, legacy_update_sh=False, with_install_sh=True,
                 ) -> Path:
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    src = Path(tempfile.mkdtemp(prefix="pkgsrc-", dir=dest_dir.parent))
    pkg = src / "teslapi"
    pkg.mkdir(parents=True)
    if with_install_sh:
        (pkg / "install.sh").write_text("#!/bin/bash\nexit 0\n")
    (pkg / "VERSION").write_text(f"{version}\ndeadbee\n")
    if legacy_update_sh:
        (pkg / "update.sh").write_text(LEGACY_UPDATE_SH)
    elif with_update_sh:
        shutil.copy(UPDATE_SH, pkg / "update.sh")
        shutil.copy(ROLLBACK_SH, pkg / "rollback.sh")
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = dest_dir / name
    with tarfile.open(out, "w:gz") as tf:
        tf.add(pkg, arcname="teslapi")
    return out


def run(coro):
    return asyncio.run(coro)


def write_status(u: Updater, **fields) -> None:
    data = {
        "state": "completed",
        "stage": "",
        "message": "Updated from 0.4.0 to 0.5.0.",
        "from_version": "0.4.0",
        "to_version": "0.5.0",
        "method": "github",
        "unit": "teslapi-updater-20261217120000-1",
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    data.update(fields)
    Path(u.STATUS_FILE).parent.mkdir(parents=True, exist_ok=True)
    Path(u.STATUS_FILE).write_text(json.dumps(data))


def assert_no_in_cgroup_restart(runner: FakeRunner) -> None:
    for script, args in runner.calls:
        if script == "systemd-run":
            continue
        joined = " ".join([script, *args])
        assert "systemctl" not in joined, f"in-cgroup systemctl call: {joined}"


# ---------------------------------------------------------------------------
# Apply: detached launch
# ---------------------------------------------------------------------------

def test_apply_launches_detached_systemd_run_unit(prod, runner):
    tarball = make_package(Path(prod.UPDATE_DIR))
    result = run(prod.apply_update(str(tarball)))

    assert result["success"] is True
    assert result["pending"] is True
    assert result["to_version"] == "0.5.0"

    launches = runner.calls_to("systemd-run")
    assert len(launches) == 1
    argv = launches[0]
    assert all(isinstance(a, str) for a in argv)
    assert argv[0].startswith("--unit=teslapi-updater-")
    unit = argv[0].split("=", 1)[1]
    assert result["unit"] == unit
    for flag in ("--no-block", "--collect"):
        assert flag in argv
    cmd = argv[argv.index("/bin/bash"):]
    run_dir = os.path.join(os.path.realpath(prod.UPDATE_DIR), unit)
    staged_update_sh = os.path.join(run_dir, "extract", "teslapi", "update.sh")
    staged_tarball = os.path.join(run_dir, tarball.name)
    assert cmd[1] == staged_update_sh
    assert cmd[cmd.index("--status-file") + 1] == prod.STATUS_FILE
    assert cmd[cmd.index("--method") + 1] == "github"
    assert cmd[cmd.index("--unit") + 1] == unit
    assert cmd[cmd.index("--cleanup-dir") + 1] == os.path.join(prod.UPDATE_DIR, unit)
    assert cmd[-2:] == [staged_tarball, os.path.realpath(prod.BACKUP_DIR)]
    assert "-c" not in argv
    assert_no_in_cgroup_restart(runner)

    # The runner still needs the tarball and update.sh: staging is kept, moved
    # into the per-run dir that update.sh deletes on exit.
    assert os.path.isfile(staged_tarball)
    assert os.path.isfile(staged_update_sh)

    # Until the runner reports, the persisted status says "running".
    status = prod.get_status()
    assert status["in_progress"] is True
    assert status["unit"] == unit
    assert status["to_version"] == "0.5.0"


def test_apply_passes_shell_metacharacters_as_one_argv_element(prod, runner):
    name = "x;touch pwned;$(id)`id`.tar.gz"
    tarball = make_package(Path(prod.UPDATE_DIR), name=name)
    result = run(prod.apply_update(str(tarball)))
    assert result["success"] is True
    argv = runner.calls_to("systemd-run")[0]
    assert argv[-2].endswith("/" + name)
    assert "sh" not in argv and "-c" not in argv


@pytest.mark.parametrize("bad", [
    "{staging}/../evil.tar.gz",
    "{tmp}/elsewhere/evil.tar.gz",
    "relative/evil.tar.gz",
    "{staging}/evil.zip",
    "{staging}/missing.tar.gz",
    "",
])
def test_apply_refuses_tarball_outside_staging(prod, runner, tmp_path, bad):
    staging = Path(prod.UPDATE_DIR)
    make_package(tmp_path / "elsewhere", name="evil.tar.gz")
    make_package(tmp_path, name="evil.tar.gz")  # target of the ../ path
    staging.mkdir(parents=True, exist_ok=True)
    (staging / "evil.zip").write_text("x")
    path = bad.format(staging=staging, tmp=tmp_path)

    result = run(prod.apply_update(path))
    assert result["success"] is False
    assert result["rolled_back"] is False
    assert runner.calls_to("systemd-run") == []
    assert runner.calls_to("tar") == []


def test_apply_refuses_symlink_escaping_staging(prod, runner, tmp_path):
    outside = make_package(tmp_path / "elsewhere", name="real.tar.gz")
    staging = Path(prod.UPDATE_DIR)
    staging.mkdir(parents=True)
    link = staging / "link.tar.gz"
    link.symlink_to(outside)
    result = run(prod.apply_update(str(link)))
    assert result["success"] is False
    assert runner.calls_to("systemd-run") == []


def test_apply_refuses_backup_dir_override(prod, runner, tmp_path):
    prod.BACKUP_DIR = str(tmp_path / "mutable" / ".." / "etc")
    tarball = make_package(Path(prod.UPDATE_DIR))
    result = run(prod.apply_update(str(tarball)))
    assert result["success"] is False
    assert runner.calls_to("systemd-run") == []


def test_apply_fails_closed_without_update_sh(prod, runner):
    tarball = make_package(Path(prod.UPDATE_DIR), with_update_sh=False)
    result = run(prod.apply_update(str(tarball)))
    assert result["success"] is False
    assert "update.sh" in result["message"]
    assert runner.calls_to("systemd-run") == []
    assert_no_in_cgroup_restart(runner)


def test_apply_systemd_run_failure_is_reported_once(prod, runner):
    runner.results["systemd-run"] = ScriptResult(1, "", "Failed to start transient unit", 0.0)
    tarball = make_package(Path(prod.UPDATE_DIR))
    result = run(prod.apply_update(str(tarball)))

    assert result["success"] is False
    assert result["rolled_back"] is False
    assert "Failed to start transient unit" in result["message"]
    assert not Path(prod.UPDATE_DIR).exists()  # nothing launched: staging cleaned

    status = prod.get_status()
    assert status["in_progress"] is False
    assert status["result"] == "failed"
    prod.get_status()
    history = run(prod.get_update_history())
    assert len(history) == 1
    assert history[0]["success"] is False


def test_apply_refused_while_detached_update_running(prod, runner):
    write_status(prod, state="running", stage="installing")
    tarball = make_package(Path(prod.UPDATE_DIR))
    result = run(prod.apply_update(str(tarball)))
    assert result["success"] is False
    assert runner.calls_to("systemd-run") == []
    # The running status is left alone, and so is the staging dir it uses.
    assert json.loads(Path(prod.STATUS_FILE).read_text())["state"] == "running"
    assert tarball.exists()


def test_uploaded_update_records_upload_method_without_touching_history(prod, runner):
    prod._save_history([{"version": "0.4.0", "from_version": "0.3.0", "timestamp": "t",
                         "success": True, "method": "github", "message": "old"}])
    tarball = make_package(Path(prod.UPDATE_DIR))
    run(prod.apply_uploaded_update(str(tarball)))
    argv = runner.calls_to("systemd-run")[0]
    assert argv[argv.index("--method") + 1] == "upload"
    history = run(prod.get_update_history())
    assert history == [{"version": "0.4.0", "from_version": "0.3.0", "timestamp": "t",
                        "success": True, "method": "github", "message": "old"}]


def test_dev_mode_never_calls_systemd_run(tmp_path, monkeypatch, runner):
    monkeypatch.setattr(settings, "dev_mode", True)
    monkeypatch.setattr(updater_mod.asyncio, "sleep", _no_sleep)
    u = Updater()
    u.UPDATE_DIR = str(tmp_path / "staging")
    u.HISTORY_FILE = str(tmp_path / "history.json")
    result = run(u.apply_update(str(tmp_path / "whatever.tar.gz")))
    assert result["success"] is True
    assert run(u.rollback()) is True
    assert runner.calls == []


async def _no_sleep(*_a, **_k):
    return None


# ---------------------------------------------------------------------------
# Rollback
# ---------------------------------------------------------------------------

def _seed_backup(u: Updater) -> None:
    b = Path(u.BACKUP_DIR)
    (b / "backend").mkdir(parents=True)
    (b / "backend" / "main.py").write_text("old backend")
    (b / "frontend").mkdir()
    (b / "frontend" / "index.html").write_text("old ui")
    (b / "VERSION").write_text("0.3.9\n")  # update.sh writes upper-case VERSION


def test_rollback_restores_then_restarts_via_systemd_run(prod, runner):
    _seed_backup(prod)
    Path(prod.INSTALL_PATHS["backend"]).mkdir(parents=True)
    Path(prod.INSTALL_PATHS["backend"], "main.py").write_text("new backend")

    assert run(prod.rollback()) is True

    assert Path(prod.INSTALL_PATHS["backend"], "main.py").read_text() == "old backend"
    assert Path(prod.INSTALL_PATHS["frontend"], "index.html").read_text() == "old ui"
    assert Path(prod.INSTALL_PATHS["version"]).read_text() == "0.3.9\n"

    launches = runner.calls_to("systemd-run")
    assert len(launches) == 1
    argv = launches[0]
    assert argv[0].startswith("--unit=teslapi-rollback-")
    assert "--no-block" in argv and "--collect" in argv
    assert argv[-3:] == ["/bin/systemctl", "restart", "teslapi.service"]
    assert_no_in_cgroup_restart(runner)

    status = prod.get_status()
    assert status["result"] == "rolled_back"
    assert status["to_version"] == "0.3.9"
    assert status["from_version"] == "0.4.0"
    history = run(prod.get_update_history())
    assert history[-1]["method"] == "rollback"


@pytest.mark.parametrize("bad", [
    "{tmp}/mutable/../mutable/rollback",
    "relative/rollback",
    "",
])
def test_rollback_refuses_invalid_backup_paths(prod, runner, tmp_path, bad):
    _seed_backup(prod)
    prod.BACKUP_DIR = bad.format(tmp=tmp_path)
    assert run(prod.rollback()) is False
    assert runner.calls == []


@pytest.mark.parametrize("candidate", [
    "{tmp}/other",
    "{tmp}/mutable/rollback/../../other",
    "{tmp}/mutable",
    "{tmp}/mutable/rollback/backend",
    "/",
])
def test_backup_dir_must_be_the_configured_one(prod, tmp_path, candidate):
    _seed_backup(prod)
    (tmp_path / "other" / "backend").mkdir(parents=True)
    with pytest.raises(ValueError):
        prod._validate_backup_dir(candidate.format(tmp=tmp_path), must_exist=True)


def test_backup_dir_symlink_to_elsewhere_is_refused(prod, tmp_path):
    (tmp_path / "other" / "backend").mkdir(parents=True)
    Path(prod.BACKUP_DIR).parent.mkdir(parents=True)
    Path(prod.BACKUP_DIR).symlink_to(tmp_path / "other")
    with pytest.raises(ValueError):
        prod._validate_backup_dir(prod.BACKUP_DIR, must_exist=True)


def test_rollback_refuses_empty_or_missing_backup(prod, runner):
    assert run(prod.rollback()) is False
    Path(prod.BACKUP_DIR).mkdir(parents=True)
    assert run(prod.rollback()) is False
    assert runner.calls == []


def test_rollback_refused_while_detached_update_running(prod, runner):
    _seed_backup(prod)
    write_status(prod, state="running", stage="verifying")
    with pytest.raises(UpdateBusyError):
        run(prod.rollback())
    assert runner.calls == []
    assert prod.get_status()["in_progress"] is True  # still the runner's status


def test_rollback_reports_failure_when_restart_unit_cannot_start(prod, runner):
    _seed_backup(prod)
    runner.results["systemd-run"] = ScriptResult(1, "", "no bus", 0.0)
    assert run(prod.rollback()) is False
    assert prod.get_status()["result"] == "failed"


# ---------------------------------------------------------------------------
# Persisted status readback
# ---------------------------------------------------------------------------

def test_status_completed_is_read_back_and_recorded_once(prod):
    write_status(prod, state="completed")
    status = prod.get_status()
    assert status["in_progress"] is False
    assert status["result"] == "completed"
    assert status["progress"] == 1.0
    assert status["to_version"] == "0.5.0"

    # A second poll, and a fresh process (new Updater), add nothing more.
    prod.get_status()
    again = Updater()
    for attr in ("STATUS_FILE", "HISTORY_FILE"):
        setattr(again, attr, getattr(prod, attr))
    again.get_status()

    history = run(prod.get_update_history())
    assert len(history) == 1
    assert history[0]["success"] is True
    assert history[0]["version"] == "0.5.0"
    assert json.loads(Path(prod.STATUS_FILE).read_text())["history_recorded"] is True


def test_status_rolled_back_is_read_back(prod):
    write_status(prod, state="rolled_back",
                 message="Version 0.5.0 failed the health check after 30s. Rolled back to 0.4.0.")
    status = prod.get_status()
    assert status["in_progress"] is False
    assert status["result"] == "rolled_back"
    assert "Rolled back" in status["message"]
    history = run(prod.get_update_history())
    assert history[-1]["success"] is False


def test_status_running_maps_stage_and_progress(prod):
    write_status(prod, state="running", stage="verifying")
    status = prod.get_status()
    assert status["in_progress"] is True
    assert status["stage"] == "verifying"
    assert status["progress"] == 0.9
    assert run(prod.get_update_history()) == []


def test_stale_running_status_does_not_block_forever(prod):
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    write_status(prod, state="running", stage="installing", timestamp=old)
    status = prod.get_status()
    assert status["in_progress"] is False
    assert status["result"] == "failed"
    assert "stopped without reporting" in status["message"]
    assert json.loads(Path(prod.STATUS_FILE).read_text())["state"] == "failed"


@pytest.mark.parametrize("content", [
    "{not json",
    "[1, 2, 3]",
    json.dumps({"state": "exploded"}),
    "",
])
def test_corrupt_status_file_is_ignored(prod, content):
    Path(prod.STATUS_FILE).parent.mkdir(parents=True, exist_ok=True)
    Path(prod.STATUS_FILE).write_text(content)
    status = prod.get_status()
    assert status == {"in_progress": False, "stage": None, "progress": 0.0, "message": None}


def test_missing_status_file(prod):
    assert prod.get_status()["in_progress"] is False
    assert prod.get_update_status() == prod.get_status()


def test_in_memory_status_wins_while_this_process_is_busy(prod):
    write_status(prod, state="completed")
    prod._set_status(True, "installing", 0.1, "Checking update package...")
    assert prod.get_status()["stage"] == "installing"


def test_dev_mode_ignores_status_file(prod, monkeypatch):
    write_status(prod, state="running", stage="installing")
    monkeypatch.setattr(settings, "dev_mode", True)
    assert prod.get_status()["in_progress"] is False


# ---------------------------------------------------------------------------
# deploy/update.sh subprocess tests
# ---------------------------------------------------------------------------

needs_tools = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("bash", "curl", "tar")),
    reason="needs bash, curl and tar",
)


def test_update_sh_syntax():
    subprocess.run(["bash", "-n", str(UPDATE_SH)], check=True)


class _HealthServer:
    """GET /api/health -> 200 while `flag` exists, else 503."""

    def __init__(self, flag: Path) -> None:
        flag_path = flag

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                code = 200 if flag_path.exists() else 503
                self.send_response(code)
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *_a):
                pass

        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_port}/api/health"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_exc):
        self.httpd.shutdown()
        self.httpd.server_close()


def _script(path: Path, body: str) -> str:
    path.write_text("#!/bin/bash\n" + body + "\n")
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def sh_env(tmp_path):
    """Paths + env for running update.sh without root or real installs."""
    marks = tmp_path / "marks"
    marks.mkdir()
    healthy = tmp_path / "healthy"
    installed = tmp_path / "VERSION.installed"
    installed.write_text("0.4.0\n")
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "TESLAPI_UPDATE_TEST_MODE": "1",
        "TESLAPI_EXTRACT_DIR": str(tmp_path / "extract"),
        "TESLAPI_VERSION_FILE": str(installed),
        "TESLAPI_HEALTH_TIMEOUT": "2",
        "TESLAPI_HEALTH_INTERVAL": "1",
        "TESLAPI_RESTART_CMD": _script(tmp_path / "restart.sh", f'echo restart >> "{marks}/restart"'),
    }
    return {
        "tmp": tmp_path, "marks": marks, "healthy": healthy, "env": env,
        "status": tmp_path / "state" / "update-status.json",
        "backup": tmp_path / "backup" / "rollback",
    }


def _run_update_sh(sh_env, tarball, *, install_rc=0, rollback_heals=True,
                   extra_args=(), backup=None):
    tmp, marks, healthy = sh_env["tmp"], sh_env["marks"], sh_env["healthy"]
    env = dict(sh_env["env"])
    env["TESLAPI_INSTALL_CMD"] = _script(
        tmp / "install.sh",
        f'echo "$1" > "{marks}/install"\n'
        + (f'touch "{healthy}"\n' if install_rc == 0 else "")
        + f"exit {install_rc}",
    )
    env["TESLAPI_ROLLBACK_CMD"] = _script(
        tmp / "rollback.sh",
        f'echo "$1" > "{marks}/rollback"\n' + (f'touch "{healthy}"' if rollback_heals else ""),
    )
    with _HealthServer(healthy) as srv:
        env["TESLAPI_HEALTH_URL"] = srv.url
        return subprocess.run(
            ["bash", str(UPDATE_SH), "--status-file", str(sh_env["status"]),
             "--method", "upload", "--unit", "teslapi-updater-20261217120000-1",
             *extra_args, str(tarball), str(backup or sh_env["backup"])],
            env=env, capture_output=True, text=True, timeout=60,
        )


def _status(sh_env) -> dict:
    return json.loads(sh_env["status"].read_text())


@needs_tools
def test_update_sh_healthy_install_completes(sh_env):
    tarball = make_package(sh_env["tmp"] / "pkg")
    proc = _run_update_sh(sh_env, tarball)
    assert proc.returncode == 0, proc.stderr
    st = _status(sh_env)
    assert st["state"] == "completed"
    assert st["from_version"] == "0.4.0"
    assert st["to_version"] == "0.5.0"
    assert st["method"] == "upload"
    assert st["unit"] == "teslapi-updater-20261217120000-1"
    assert datetime.fromisoformat(st["timestamp"].replace("Z", "+00:00"))
    assert (sh_env["marks"] / "install").read_text().strip().endswith("/teslapi/install.sh")
    assert not (sh_env["marks"] / "rollback").exists()
    assert sh_env["backup"].is_dir()
    assert not (sh_env["tmp"] / "extract").exists()  # cleanup ran


@needs_tools
def test_update_sh_unhealthy_after_install_rolls_back(sh_env):
    tarball = make_package(sh_env["tmp"] / "pkg")
    env_install_ok_but_unhealthy = _script(
        sh_env["tmp"] / "install-unhealthy.sh", 'exit 0')
    sh_env["env"]["TESLAPI_INSTALL_CMD"] = env_install_ok_but_unhealthy
    tmp, marks, healthy = sh_env["tmp"], sh_env["marks"], sh_env["healthy"]
    env = dict(sh_env["env"])
    env["TESLAPI_ROLLBACK_CMD"] = _script(
        tmp / "rollback.sh", f'echo "$1" > "{marks}/rollback"\ntouch "{healthy}"')
    with _HealthServer(healthy) as srv:
        env["TESLAPI_HEALTH_URL"] = srv.url
        proc = subprocess.run(
            ["bash", str(UPDATE_SH), "--status-file", str(sh_env["status"]),
             str(tarball), str(sh_env["backup"])],
            env=env, capture_output=True, text=True, timeout=60,
        )
    assert proc.returncode == 2, proc.stderr
    st = _status(sh_env)
    assert st["state"] == "rolled_back"
    assert "failed the health check" in st["message"]
    assert (marks / "rollback").read_text().strip() == str(sh_env["backup"])
    # rollback.sh restarts teslapi itself; no second restart when it is healthy.
    assert not (marks / "restart").exists()


@needs_tools
def test_update_sh_installer_failure_rolls_back(sh_env):
    tarball = make_package(sh_env["tmp"] / "pkg")
    proc = _run_update_sh(sh_env, tarball, install_rc=7)
    assert proc.returncode == 2, proc.stderr
    st = _status(sh_env)
    assert st["state"] == "rolled_back"
    assert "Installer failed (exit 7)" in st["message"]
    assert (sh_env["marks"] / "rollback").exists()
    assert not (sh_env["marks"] / "restart").exists()


@needs_tools
def test_update_sh_rollback_that_stays_unhealthy(sh_env):
    tarball = make_package(sh_env["tmp"] / "pkg")
    proc = _run_update_sh(sh_env, tarball, install_rc=1, rollback_heals=False)
    assert proc.returncode == 3, proc.stderr
    assert _status(sh_env)["state"] == "rollback_failed"
    # rollback.sh did not bring it back: one explicit restart, then give up.
    assert (sh_env["marks"] / "restart").read_text().splitlines() == ["restart"]


@needs_tools
@pytest.mark.parametrize("backup", ["/", "/tmp", "/tmp/", "/tmp//x", "relative/dir",
                                    "/tmp/../etc/teslapi"])
def test_update_sh_refuses_dangerous_backup_dir(sh_env, backup):
    tarball = make_package(sh_env["tmp"] / "pkg")
    proc = _run_update_sh(sh_env, tarball, backup=backup)
    assert proc.returncode == 1
    assert not (sh_env["marks"] / "install").exists()
    assert not (sh_env["marks"] / "rollback").exists()
    st = _status(sh_env)
    assert st["state"] == "failed"
    assert "Nothing was changed" in st["message"]


@needs_tools
def test_update_sh_bad_tarball_fails_without_rollback(sh_env):
    bad = sh_env["tmp"] / "pkg" / "broken.tar.gz"
    bad.parent.mkdir()
    bad.write_text("not a tarball")
    proc = _run_update_sh(sh_env, bad)
    assert proc.returncode == 1
    assert _status(sh_env)["state"] == "failed"
    assert not (sh_env["marks"] / "install").exists()
    assert not (sh_env["marks"] / "rollback").exists()


@needs_tools
def test_update_sh_status_json_escapes_version_text(sh_env):
    tarball = make_package(sh_env["tmp"] / "pkg", version='0.5.0 "quoted" \\ back\ttab')
    proc = _run_update_sh(sh_env, tarball)
    assert proc.returncode == 0, proc.stderr
    assert _status(sh_env)["to_version"] == '0.5.0 "quoted" \\ backtab'


@needs_tools
def test_update_sh_no_health_check_keeps_old_behaviour(sh_env):
    tarball = make_package(sh_env["tmp"] / "pkg")
    sh_env["env"]["TESLAPI_HEALTH_URL"] = "http://127.0.0.1:9/never"
    proc = _run_update_sh(sh_env, tarball, extra_args=("--no-health-check",))
    assert proc.returncode == 0, proc.stderr
    assert _status(sh_env)["state"] == "completed"


def test_update_sh_requires_root_outside_test_mode(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("running as root")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
    proc = subprocess.run(
        ["bash", str(UPDATE_SH), "--status-file", str(tmp_path / "s.json"),
         str(tmp_path / "x.tar.gz"), str(tmp_path / "b" / "c")],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == 1
    assert "must be run as root" in proc.stderr


def test_update_sh_keeps_legacy_positional_usage():
    proc = subprocess.run(["bash", str(UPDATE_SH)], capture_output=True, text=True)
    assert proc.returncode == 1
    assert "<tarball_path> <backup_dir>" in proc.stderr


# ---------------------------------------------------------------------------
# Review fixes: H1-H3, M4-M8, L9-L11
# ---------------------------------------------------------------------------

def _fake_mountinfo(u: Updater, tmp_path: Path, opts: str) -> None:
    mi = tmp_path / "mountinfo"
    mi.write_text(
        "22 1 179:2 / / " + opts + " shared:1 - ext4 /dev/root rw,errors=remount-ro\n"
        "23 22 0:5 / /dev rw,nosuid - devtmpfs devtmpfs rw\n")
    u.MOUNTINFO_FILE = str(mi)


def test_apply_busy_refusal_keeps_staging_and_runner_files(prod, runner):
    """H1: a refused second apply must not delete UPDATE_DIR under the runner."""
    run_dir = Path(prod.UPDATE_DIR) / "teslapi-updater-20261217120000-1"
    (run_dir / "extract" / "teslapi").mkdir(parents=True)
    (run_dir / "extract" / "teslapi" / "update.sh").write_text("in use")
    write_status(prod, state="running", stage="verifying")
    tarball = make_package(Path(prod.UPDATE_DIR), name="second.tar.gz")

    result = run(prod.apply_update(str(tarball)))

    assert result["success"] is False
    assert tarball.exists()
    assert (run_dir / "extract" / "teslapi" / "update.sh").exists()
    assert run(prod.get_update_history()) == []


def _install_update_sh(prod, content: str | None = None) -> Path:
    path = Path(prod.INSTALLED_UPDATE_SH)
    path.parent.mkdir(parents=True, exist_ok=True)
    if content is None:
        shutil.copy(UPDATE_SH, path)
    else:
        path.write_text(content)
    return path


def test_apply_prefers_installed_update_sh(prod, runner):
    """H2: the installed runner wins over the one inside the package."""
    installed = _install_update_sh(prod)
    tarball = make_package(Path(prod.UPDATE_DIR))
    result = run(prod.apply_update(str(tarball)))
    assert result["success"] is True
    argv = runner.calls_to("systemd-run")[0]
    assert argv[argv.index("/bin/bash") + 1] == str(installed)


def test_apply_skips_legacy_installed_update_sh_for_current_package_one(prod, runner):
    _install_update_sh(prod, LEGACY_UPDATE_SH)
    tarball = make_package(Path(prod.UPDATE_DIR))
    result = run(prod.apply_update(str(tarball)))
    assert result["success"] is True
    argv = runner.calls_to("systemd-run")[0]
    assert argv[argv.index("/bin/bash") + 1].endswith("/extract/teslapi/update.sh")


@pytest.mark.parametrize("installed_legacy", [False, True])
def test_apply_refuses_legacy_update_sh_without_status_file(prod, runner, installed_legacy):
    """H2: never hand --status-file to a positional-only update.sh."""
    if installed_legacy:
        _install_update_sh(prod, LEGACY_UPDATE_SH)
    tarball = make_package(Path(prod.UPDATE_DIR), legacy_update_sh=True)
    result = run(prod.apply_update(str(tarball)))
    assert result["success"] is False
    assert "--status-file" in result["message"]
    assert runner.calls_to("systemd-run") == []
    assert json.loads(Path(prod.STATUS_FILE).read_text())["state"] == "failed"
    assert Path(prod.STATUS_FILE).is_file()


def test_find_install_sh_depth_matches_update_sh(tmp_path):
    """H3: depth <= 3 below the extract dir, shallowest first."""
    (tmp_path / "a" / "b" / "c").mkdir(parents=True)
    (tmp_path / "a" / "b" / "c" / "install.sh").write_text("too deep")
    assert Updater._find_install_sh(str(tmp_path)) is None
    (tmp_path / "a" / "b" / "install.sh").write_text("depth 3")
    assert Updater._find_install_sh(str(tmp_path)) == str(tmp_path / "a" / "b" / "install.sh")
    (tmp_path / "z").mkdir()
    (tmp_path / "z" / "install.sh").write_text("depth 2")
    assert Updater._find_install_sh(str(tmp_path)) == str(tmp_path / "z" / "install.sh")


def test_rollback_holds_lock_and_rejects_busy(prod, runner):
    """M4: rollback waits for an apply in progress and then sees its status."""
    _seed_backup(prod)

    async def scenario():
        await prod._lock.acquire()
        task = asyncio.create_task(prod.rollback())
        await asyncio.sleep(0.05)
        assert not task.done()  # blocked on the lock
        assert runner.calls == []
        write_status(prod, state="running", stage="installing")
        prod._lock.release()
        with pytest.raises(UpdateBusyError):
            await task

    run(scenario())
    assert runner.calls == []


def test_rollback_reports_rolling_back_while_restoring(prod, runner, monkeypatch):
    _seed_backup(prod)
    seen = []
    real_copytree = shutil.copytree

    def spy(src, dst, *a, **k):
        seen.append(prod.get_status())
        return real_copytree(src, dst, *a, **k)

    monkeypatch.setattr(updater_mod.shutil, "copytree", spy)
    assert run(prod.rollback()) is True
    assert seen and all(s["stage"] == "rolling_back" and s["in_progress"] for s in seen)
    assert prod._status["in_progress"] is False


def _mount_calls(runner):
    return [a for a in runner.calls_to("sudo") if a[:1] == ["mount"]]


def test_rollback_leaves_rw_root_alone(prod, runner, tmp_path):
    """M5: a root that started read-write is never remounted read-only."""
    _seed_backup(prod)
    _fake_mountinfo(prod, tmp_path, "rw,relatime")
    assert run(prod.rollback()) is True
    assert _mount_calls(runner) == []


def test_rollback_restores_ro_root(prod, runner, tmp_path):
    _seed_backup(prod)
    _fake_mountinfo(prod, tmp_path, "ro,relatime")
    assert run(prod.rollback()) is True
    assert _mount_calls(runner) == [["mount", "-o", "remount,rw", "/"],
                                    ["mount", "-o", "remount,ro", "/"]]


def test_rollback_failed_copy_restores_ro_only_if_it_was_ro(prod, runner, tmp_path, monkeypatch):
    _seed_backup(prod)
    _fake_mountinfo(prod, tmp_path, "rw")

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(updater_mod.shutil, "copytree", boom)
    assert run(prod.rollback()) is False
    assert _mount_calls(runner) == []
    assert prod.get_status()["in_progress"] is False


def test_root_readonly_falls_back_to_findmnt(prod, runner):
    runner.results["findmnt"] = ScriptResult(0, "ro,relatime,errors=remount-ro\n", "", 0.0)
    assert run(prod._root_is_readonly()) is True
    runner.results["findmnt"] = ScriptResult(0, "rw,relatime,errors=remount-ro\n", "", 0.0)
    assert run(prod._root_is_readonly()) is False


def test_terminal_status_cleans_finished_run_dirs(prod):
    """M6: per-run staging goes once the runner reports; uploads stay."""
    staging = Path(prod.UPDATE_DIR)
    old_run = staging / "teslapi-updater-20261217120000-1"
    (old_run / "extract").mkdir(parents=True)
    (staging / "extract").mkdir()
    upload = staging / "incoming.tar.gz"
    upload.write_text("x")

    write_status(prod, state="running", stage="installing")
    prod.get_status()
    assert old_run.exists()  # still in use

    write_status(prod, state="completed")
    prod.get_status()
    assert not old_run.exists()
    assert not (staging / "extract").exists()
    assert upload.exists()


def test_history_reconciles_without_status_poll(prod):
    """M8: get_update_history() records a finished run nobody polled."""
    write_status(prod, state="rolled_back", message="Rolled back to 0.4.0.")
    history = run(prod.get_update_history())
    assert len(history) == 1
    assert history[0]["success"] is False
    assert len(run(prod.get_update_history())) == 1


def test_apply_reconciles_previous_result_before_overwriting(prod, runner):
    """M8: a new apply must not erase the previous run's unrecorded result."""
    write_status(prod, state="completed", unit="teslapi-updater-20261216120000-1")
    tarball = make_package(Path(prod.UPDATE_DIR), version="0.6.0")
    result = run(prod.apply_update(str(tarball)))
    assert result["success"] is True
    history = run(prod.get_update_history())
    assert [h["version"] for h in history] == ["0.5.0"]
    assert json.loads(Path(prod.STATUS_FILE).read_text())["state"] == "running"


def test_rollback_reconciles_previous_result_before_overwriting(prod, runner):
    _seed_backup(prod)
    write_status(prod, state="failed", message="Update not started: x")
    assert run(prod.rollback()) is True
    history = run(prod.get_update_history())
    assert [h["method"] for h in history] == ["github", "rollback"]


# --- update.sh -------------------------------------------------------------

@needs_tools
@pytest.mark.parametrize("kind", ["corrupt", "no_install_sh"])
def test_update_sh_bad_package_keeps_existing_backup(sh_env, kind):
    """H3: the package is validated before the old backup is touched."""
    backup = sh_env["backup"]
    (backup / "backend").mkdir(parents=True)
    (backup / "backend" / "main.py").write_text("known good")
    if kind == "corrupt":
        tarball = sh_env["tmp"] / "pkg" / "broken.tar.gz"
        tarball.parent.mkdir()
        tarball.write_text("not a tarball")
    else:
        tarball = make_package(sh_env["tmp"] / "pkg", with_install_sh=False)

    proc = _run_update_sh(sh_env, tarball)

    assert proc.returncode == 1, proc.stderr
    assert (backup / "backend" / "main.py").read_text() == "known good"
    assert not Path(str(backup) + ".new").exists()
    assert "Nothing was changed" in _status(sh_env)["message"]
    assert not (sh_env["marks"] / "install").exists()


@needs_tools
def test_update_sh_replaces_backup_after_good_package(sh_env):
    backup = sh_env["backup"]
    (backup / "stale").mkdir(parents=True)
    tarball = make_package(sh_env["tmp"] / "pkg")
    proc = _run_update_sh(sh_env, tarball)
    assert proc.returncode == 0, proc.stderr
    assert backup.is_dir() and not (backup / "stale").exists()
    assert not Path(str(backup) + ".new").exists()
    assert not Path(str(backup) + ".old").exists()


@needs_tools
def test_update_sh_finds_install_sh_two_levels_down(sh_env):
    """H3: same search depth as updater.py (install.sh at depth 3)."""
    src = sh_env["tmp"] / "deep-src"
    pkg = src / "outer" / "teslapi"
    pkg.mkdir(parents=True)
    (pkg / "install.sh").write_text("#!/bin/bash\nexit 0\n")
    (pkg / "VERSION").write_text("0.7.0\n")
    tarball = sh_env["tmp"] / "pkg" / "deep.tar.gz"
    tarball.parent.mkdir()
    with tarfile.open(tarball, "w:gz") as tf:
        tf.add(src / "outer", arcname="outer")
    assert Updater._find_install_sh(str(src)) == str(pkg / "install.sh")

    proc = _run_update_sh(sh_env, tarball)
    assert proc.returncode == 0, proc.stderr
    assert _status(sh_env)["to_version"] == "0.7.0"


def _cleanup_args(sh_env):
    root = sh_env["tmp"] / "stage-root"
    run_dir = root / "teslapi-updater-20261217120000-1"
    (run_dir / "extract").mkdir(parents=True)
    sh_env["env"]["TESLAPI_STAGING_ROOT"] = str(root)
    return root, run_dir


@needs_tools
def test_update_sh_removes_cleanup_dir(sh_env):
    """M6: the runner deletes its own staging dir on exit."""
    root, run_dir = _cleanup_args(sh_env)
    (root / "upload.tar.gz").write_text("keep")
    tarball = make_package(sh_env["tmp"] / "pkg")
    proc = _run_update_sh(sh_env, tarball, extra_args=("--cleanup-dir", str(run_dir)))
    assert proc.returncode == 0, proc.stderr
    assert not run_dir.exists()
    assert (root / "upload.tar.gz").exists()


@needs_tools
@pytest.mark.parametrize("bad", ["{root}", "{root}/../x/teslapi-updater-20261217120000-1",
                                 "{root}/sub/teslapi-updater-20261217120000-1",
                                 "{root}/evil", "/"])
def test_update_sh_refuses_bad_cleanup_dir(sh_env, bad):
    root, run_dir = _cleanup_args(sh_env)
    tarball = make_package(sh_env["tmp"] / "pkg")
    proc = _run_update_sh(sh_env, tarball,
                          extra_args=("--cleanup-dir", bad.format(root=root)))
    assert proc.returncode == 1
    assert root.exists() and run_dir.exists()
    assert not (sh_env["marks"] / "install").exists()


@needs_tools
def test_update_sh_sigterm_runs_cleanup(sh_env):
    """M7: SIGTERM records a result and removes temp dirs."""
    import signal
    import time as _time

    root, run_dir = _cleanup_args(sh_env)
    tmp, marks = sh_env["tmp"], sh_env["marks"]
    env = dict(sh_env["env"])
    env["TESLAPI_HEALTH_TIMEOUT"] = "60"
    env["TESLAPI_INSTALL_CMD"] = _script(tmp / "install-ok.sh", "exit 0")
    env["TESLAPI_ROLLBACK_CMD"] = _script(tmp / "rb.sh", f'touch "{marks}/rollback"')
    tarball = make_package(tmp / "pkg")
    with _HealthServer(sh_env["healthy"]) as srv:  # never healthy
        env["TESLAPI_HEALTH_URL"] = srv.url
        proc = subprocess.Popen(
            ["bash", str(UPDATE_SH), "--status-file", str(sh_env["status"]),
             "--cleanup-dir", str(run_dir), str(tarball), str(sh_env["backup"])],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = _time.time() + 30
            while _time.time() < deadline:
                if sh_env["status"].exists() and _status(sh_env).get("stage") == "verifying":
                    break
                _time.sleep(0.1)
            else:
                pytest.fail("runner never reached the health check")
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
    assert proc.returncode == 143
    st = _status(sh_env)
    assert st["state"] == "failed"
    assert "exit 143" in st["message"]
    assert not (tmp / "extract").exists()
    assert not run_dir.exists()
    assert not (marks / "rollback").exists()


@needs_tools
def test_update_sh_unwritable_status_does_not_abort_cleanup(sh_env):
    """M7: a failing write_status must not stop cleanup or leak temp files."""
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    root, run_dir = _cleanup_args(sh_env)
    status_dir = sh_env["status"].parent
    status_dir.mkdir(parents=True)
    status_dir.chmod(0o555)
    try:
        bad = sh_env["tmp"] / "pkg" / "broken.tar.gz"
        bad.parent.mkdir()
        bad.write_text("not a tarball")
        proc = _run_update_sh(sh_env, bad, extra_args=("--cleanup-dir", str(run_dir)))
    finally:
        status_dir.chmod(0o755)
    assert proc.returncode == 1, proc.stderr
    assert "Could not write status file" in proc.stdout + proc.stderr
    assert not (sh_env["tmp"] / "extract").exists()
    assert not run_dir.exists()
    assert list(status_dir.iterdir()) == []


@needs_tools
def test_update_sh_uses_private_mktemp_extract_dir(sh_env):
    """L10: without the test override the extract dir is a fresh mktemp -d."""
    env_tmp = sh_env["tmp"] / "tmpdir"
    env_tmp.mkdir()
    sh_env["env"].pop("TESLAPI_EXTRACT_DIR")
    sh_env["env"]["TMPDIR"] = str(env_tmp)
    marks = sh_env["marks"]
    tarball = make_package(sh_env["tmp"] / "pkg")
    proc = _run_update_sh(sh_env, tarball)
    assert proc.returncode == 0, proc.stderr
    installed_from = (marks / "install").read_text().strip()
    assert installed_from.startswith(str(env_tmp) + "/teslapi-update-extract.")
    assert list(env_tmp.iterdir()) == []  # removed on exit


@needs_tools
def test_update_sh_rejects_zero_health_interval(sh_env):
    """L11: an interval of 0 would spin curl in a tight loop."""
    sh_env["env"]["TESLAPI_HEALTH_INTERVAL"] = "0"
    tarball = make_package(sh_env["tmp"] / "pkg")
    proc = _run_update_sh(sh_env, tarball)
    assert proc.returncode == 1
    assert "TESLAPI_HEALTH_INTERVAL" in _status(sh_env)["message"]


@needs_tools
def test_update_sh_inline_restore_restarts_once(sh_env, tmp_path):
    """L9: inline restore (no rollback.sh) needs update.sh's own restart."""
    if os.path.exists("/opt/teslapi") or os.path.exists("/var/www/teslapi"):
        pytest.skip("inline restore writes to the real install paths")
    copy_dir = tmp_path / "bare"
    copy_dir.mkdir()
    shutil.copy(UPDATE_SH, copy_dir / "update.sh")  # no rollback.sh next to it
    tmp, marks, healthy = sh_env["tmp"], sh_env["marks"], sh_env["healthy"]
    env = dict(sh_env["env"])
    env["TESLAPI_INSTALL_CMD"] = _script(tmp / "inst.sh", "exit 5")
    env["TESLAPI_RESTART_CMD"] = _script(
        tmp / "restart2.sh", f'echo restart >> "{marks}/restart"\ntouch "{healthy}"')
    tarball = make_package(tmp / "pkg")
    with _HealthServer(healthy) as srv:
        env["TESLAPI_HEALTH_URL"] = srv.url
        proc = subprocess.run(
            ["bash", str(copy_dir / "update.sh"), "--status-file", str(sh_env["status"]),
             str(tarball), str(sh_env["backup"])],
            env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 2, proc.stderr
    assert (marks / "restart").read_text().splitlines() == ["restart"]


# ---------------------------------------------------------------------------
# Router: UpdateBusyError maps to 409 (teslapi#12)
# ---------------------------------------------------------------------------

def _raise_busy(*args, **kwargs):
    async def _coro():
        raise UpdateBusyError("An update is running; rollback refused")
    return _coro()


def test_rollback_endpoint_returns_409_when_updater_reports_busy(client, monkeypatch):
    # The router's in_progress pre-check passes; the updater then finds a running
    # detached update (or a concurrent request won the lock) and raises.
    monkeypatch.setattr(updater_mod.updater, "get_status", lambda: {"in_progress": False})
    monkeypatch.setattr(updater_mod.updater, "rollback", _raise_busy)
    resp = client.post("/api/updates/rollback")
    assert resp.status_code == 409
    assert "rollback refused" in resp.json()["detail"]


def test_download_and_apply_endpoint_returns_409_when_updater_reports_busy(client, monkeypatch):
    monkeypatch.setattr(updater_mod.updater, "get_status", lambda: {"in_progress": False})
    monkeypatch.setattr(updater_mod.updater, "download_and_apply", _raise_busy)
    resp = client.post("/api/updates/download-and-apply")
    assert resp.status_code == 409


def test_upload_endpoint_returns_409_when_updater_reports_busy(client, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "allow_unsigned_updates", True)
    monkeypatch.setattr(updater_mod.updater, "UPDATE_DIR", str(tmp_path / "staging"))
    monkeypatch.setattr(updater_mod.updater, "get_status", lambda: {"in_progress": False})
    monkeypatch.setattr(updater_mod.updater, "apply_uploaded_update", _raise_busy)
    resp = client.post(
        "/api/updates/upload",
        files={"file": ("teslapi.tar.gz", b"not-really-a-tarball", "application/gzip")},
    )
    assert resp.status_code == 409


def test_rollback_endpoint_still_500s_on_plain_failure(client, monkeypatch):
    async def _fail():
        return False
    monkeypatch.setattr(updater_mod.updater, "get_status", lambda: {"in_progress": False})
    monkeypatch.setattr(updater_mod.updater, "rollback", _fail)
    resp = client.post("/api/updates/rollback")
    assert resp.status_code == 500


# ---------------------------------------------------------------------------
# install.sh installs update.sh / rollback.sh for the updater fast-path (teslapi#12)
# ---------------------------------------------------------------------------

INSTALL_SH = REPO / "deploy" / "install.sh"
DEPLOY_SCRIPTS = ("setup-teslapi.sh", "teslapi-gadget-enable.sh",
                  "teslapi-gadget-disable.sh", "update.sh", "rollback.sh")


def test_install_sh_syntax():
    subprocess.run(["bash", "-n", str(INSTALL_SH)], check=True)


def _deploy_scripts_block(opt_dir: Path) -> str:
    """The deploy-scripts section of install.sh, retargeted from /opt/teslapi."""
    text = INSTALL_SH.read_text()
    start = text.index("# Copy deploy scripts")
    end = text.index("# Install nginx config")
    return text[start:end].replace("/opt/teslapi", str(opt_dir))


@pytest.mark.parametrize("layout", ["package", "checkout"])
def test_install_sh_installs_update_and_rollback_sh(tmp_path, layout):
    # package = flat tarball layout from build.sh; checkout = scripts under deploy/.
    src = tmp_path / "src"
    script_home = src if layout == "package" else src / "deploy"
    script_home.mkdir(parents=True)
    for name in DEPLOY_SCRIPTS:
        (script_home / name).write_text(f"#!/bin/bash\n# {name}\n")
        (script_home / name).chmod(0o644)
    opt = tmp_path / "opt"
    script = (
        "set -euo pipefail\nlog() { :; }\n"
        f"SCRIPT_DIR={src}\n" + _deploy_scripts_block(opt)
    )
    subprocess.run(["bash", "-c", script], check=True)
    for name in DEPLOY_SCRIPTS:
        dest = opt / "deploy" / name
        assert dest.read_text() == f"#!/bin/bash\n# {name}\n"
        assert dest.stat().st_mode & 0o777 == 0o755


def test_build_sh_packages_update_and_rollback_sh():
    text = (REPO / "deploy" / "build.sh").read_text()
    for name in ("update.sh", "rollback.sh"):
        assert f'cp "$PROJECT_DIR/deploy/{name}" "$BUILD_DIR/teslapi/"' in text


def test_installed_update_sh_path_matches_install_sh():
    # The updater's fast-path only works if install.sh writes where it looks.
    assert Updater.INSTALLED_UPDATE_SH == "/opt/teslapi/deploy/update.sh"
    assert "/opt/teslapi/deploy/$deploy_script" in INSTALL_SH.read_text()
