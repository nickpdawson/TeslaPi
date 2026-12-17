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
from backend.services.updater import Updater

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


def make_package(dest_dir: Path, name="teslapi-0.5.0.tar.gz", version="0.5.0",
                 with_update_sh=True) -> Path:
    dest_dir.parent.mkdir(parents=True, exist_ok=True)
    src = Path(tempfile.mkdtemp(prefix="pkgsrc-", dir=dest_dir.parent))
    pkg = src / "teslapi"
    pkg.mkdir(parents=True)
    (pkg / "install.sh").write_text("#!/bin/bash\nexit 0\n")
    (pkg / "VERSION").write_text(f"{version}\ndeadbee\n")
    if with_update_sh:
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
    staged_update_sh = os.path.realpath(
        os.path.join(prod.UPDATE_DIR, "extract", "teslapi", "update.sh"))
    assert cmd[1] == staged_update_sh
    assert cmd[cmd.index("--status-file") + 1] == prod.STATUS_FILE
    assert cmd[cmd.index("--method") + 1] == "github"
    assert cmd[cmd.index("--unit") + 1] == unit
    assert cmd[-2:] == [os.path.realpath(tarball), os.path.realpath(prod.BACKUP_DIR)]
    assert "-c" not in argv
    assert_no_in_cgroup_restart(runner)

    # The runner still needs the tarball and update.sh: staging is kept.
    assert tarball.exists()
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
    assert os.path.realpath(tarball) in argv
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
    # The running status is left alone.
    assert json.loads(Path(prod.STATUS_FILE).read_text())["state"] == "running"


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
    assert run(prod.rollback()) is False
    assert runner.calls == []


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
    assert (marks / "restart").exists()


@needs_tools
def test_update_sh_installer_failure_rolls_back(sh_env):
    tarball = make_package(sh_env["tmp"] / "pkg")
    proc = _run_update_sh(sh_env, tarball, install_rc=7)
    assert proc.returncode == 2, proc.stderr
    st = _status(sh_env)
    assert st["state"] == "rolled_back"
    assert "Installer failed (exit 7)" in st["message"]
    assert (sh_env["marks"] / "rollback").exists()
    assert (sh_env["marks"] / "restart").exists()


@needs_tools
def test_update_sh_rollback_that_stays_unhealthy(sh_env):
    tarball = make_package(sh_env["tmp"] / "pkg")
    proc = _run_update_sh(sh_env, tarball, install_rc=1, rollback_heals=False)
    assert proc.returncode == 3, proc.stderr
    assert _status(sh_env)["state"] == "rollback_failed"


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
