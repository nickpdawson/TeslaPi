"""Safety contract for deploy/teslapi-gadget-enable.sh (review B1).

The gadget presents every backing image to the car. Whoever calls the enable script
has only released its own image, so the script itself must refuse to bind while ANY
backing image is mounted read-write or attached to a read-write loop, or while the
state can't be read. These tests run the real script against a fake backing dir,
fake mountinfo and a fake losetup, with TESLAPI_GADGET_CHECK_ONLY=1 so nothing under
/sys is touched.
"""
import os
import stat
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "teslapi-gadget-enable.sh"

BASE_MOUNTINFO = (
    "22 1 179:2 / / rw,noatime shared:1 - ext4 /dev/root rw\n"
    "30 22 0:26 / /sys/kernel/config rw,relatime shared:9 - configfs configfs rw\n"
)


def _fake_losetup(tmp_path, body: str) -> Path:
    p = tmp_path / "losetup"
    p.write_text("#!/bin/bash\n" + body)
    p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return p


@pytest.fixture
def env(tmp_path):
    backing = tmp_path / "backingfiles"
    backing.mkdir()
    for name in ("cam", "music", "lightshow", "boombox"):
        (backing / f"{name}_disk.bin").write_bytes(b"\0" * 16)
    mnt = tmp_path / "mnt"
    dirs = []
    for name in ("cam", "music", "lightshow", "boombox"):
        (mnt / name).mkdir(parents=True)
        dirs.append(str(mnt / name))
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(BASE_MOUNTINFO)
    losetup = _fake_losetup(tmp_path, "exit 0\n")  # no loops attached
    return {
        **os.environ,
        "TESLAPI_GADGET_DIR": str(tmp_path / "no-gadget-yet"),
        "GADGET_BACKING_DIR": str(backing),
        "MOUNT_DIRS": " ".join(dirs),
        "LOSETUP_CMD": str(losetup),
        "MOUNTINFO_PATH": str(mountinfo),
        "TESLAPI_GADGET_HOLD_FILE": str(tmp_path / "gadget-hold"),
        "TESLAPI_GADGET_CHECK_ONLY": "1",
        "_backing": str(backing),
        "_mnt": str(mnt),
        "_tmp": str(tmp_path),
    }


def _run(env):
    return subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)


def test_all_released_passes(env):
    r = _run(env)
    assert r.returncode == 0, r.stderr
    assert "safe to enable" in r.stdout


def test_rw_mount_on_cam_mountpoint_refuses(env):
    Path(env["MOUNTINFO_PATH"]).write_text(
        BASE_MOUNTINFO
        + f"40 22 7:5 / {env['_mnt']}/cam rw,relatime shared:20 - vfat /dev/loop5 rw\n"
    )
    r = _run(env)
    assert r.returncode == 1
    assert "mounted read-write" in r.stderr
    assert "refusing" in r.stderr


def test_rw_mount_with_image_as_source_refuses(env):
    img = f"{env['_backing']}/music_disk.bin"
    Path(env["MOUNTINFO_PATH"]).write_text(
        BASE_MOUNTINFO + f"41 22 7:6 / /elsewhere rw,relatime - exfat {img} rw\n"
    )
    r = _run(env)
    assert r.returncode == 1
    assert "read-write" in r.stderr


def test_ro_mount_is_allowed(env):
    # The dashcam archive holds a ro snapshot of cam_disk.bin while the car records.
    Path(env["MOUNTINFO_PATH"]).write_text(
        BASE_MOUNTINFO
        + f"40 22 7:5 / {env['_mnt']}/cam ro,relatime shared:20 - vfat /dev/loop5 ro\n"
    )
    r = _run(env)
    assert r.returncode == 0, r.stderr


def test_rw_loop_on_any_image_refuses(env):
    # Purge's `losetup --find --show cam_disk.bin` leaves a rw loop.
    los = _fake_losetup(
        Path(env["_tmp"]),
        'for a in "$@"; do last="$a"; done\n'
        'case "$last" in *boombox_disk.bin) echo "/dev/loop7 0";; esac\n'
        "exit 0\n",
    )
    env["LOSETUP_CMD"] = str(los)
    r = _run(env)
    assert r.returncode == 1
    assert "boombox_disk.bin" in r.stderr
    assert "/dev/loop7" in r.stderr


def test_ro_loop_is_allowed(env):
    los = _fake_losetup(
        Path(env["_tmp"]),
        'for a in "$@"; do last="$a"; done\n'
        'case "$last" in *cam_disk.bin) echo "/dev/loop5 1";; esac\n'
        "exit 0\n",
    )
    env["LOSETUP_CMD"] = str(los)
    r = _run(env)
    assert r.returncode == 0, r.stderr


def test_losetup_failure_refuses(env):
    env["LOSETUP_CMD"] = str(_fake_losetup(Path(env["_tmp"]), "echo boom >&2; exit 2\n"))
    r = _run(env)
    assert r.returncode == 1
    assert "could not query loop devices" in r.stderr


def test_missing_losetup_refuses(env):
    env["LOSETUP_CMD"] = str(Path(env["_tmp"]) / "does-not-exist")
    r = _run(env)
    assert r.returncode == 1


def test_unreadable_mountinfo_refuses(env):
    env["MOUNTINFO_PATH"] = str(Path(env["_tmp"]) / "missing-mountinfo")
    r = _run(env)
    assert r.returncode == 1
    assert "cannot read" in r.stderr


def test_hold_file_refuses(env):
    Path(env["TESLAPI_GADGET_HOLD_FILE"]).write_text("cam fsck was killed")
    r = _run(env)
    assert r.returncode == 1
    assert "hold" in r.stderr
    assert "cam fsck was killed" in r.stderr


def test_refusal_creates_no_gadget(env):
    Path(env["TESLAPI_GADGET_HOLD_FILE"]).write_text("x")
    env.pop("TESLAPI_GADGET_CHECK_ONLY")
    r = _run(env)
    assert r.returncode == 1
    assert not Path(env["TESLAPI_GADGET_DIR"]).exists()


def test_already_configured_gadget_is_left_alone(env):
    # A live gadget is not re-bound, so the check is not needed (or run).
    Path(env["TESLAPI_GADGET_DIR"]).mkdir()
    Path(env["TESLAPI_GADGET_HOLD_FILE"]).write_text("x")
    r = _run(env)
    assert r.returncode == 0
    assert "already configured" in r.stdout
