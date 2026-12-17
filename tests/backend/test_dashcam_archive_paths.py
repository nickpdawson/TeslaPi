"""Phase 2c (L1): lock the archive source/dest layout so it can't re-drift.

The old code pre-created ARCHIVE_MOUNT/TeslaCam/<event_type> in "Step 4" but the writer
copied to ARCHIVE_MOUNT/<event_type> at the share root — leaving stray empty dirs and a
confusing mismatch. Source reads from TeslaCam/<event_type>; dest writes to <event_type>.
"""
from backend.services import dashcam_archive as da


def test_clip_src_path_reads_from_teslacam_tree():
    p = da._clip_src_path("SavedClips", "2024-01-02_03-04-05", "front.mp4")
    assert p == f"{da.CAM_MOUNT}/TeslaCam/SavedClips/2024-01-02_03-04-05/front.mp4"


def test_clip_dest_dir_writes_to_share_root_without_teslacam():
    d = da._clip_dest_dir("SentryClips", "2024-01-02_03-04-05")
    assert d == f"{da.ARCHIVE_MOUNT}/SentryClips/2024-01-02_03-04-05"
    # the mismatch guard: dest must NOT carry the TeslaCam/ prefix the source uses
    assert "TeslaCam" not in d


def test_src_and_dest_share_event_type_and_dir():
    # same logical clip -> same event_type/event_dir tail on both sides
    src = da._clip_src_path("SavedClips", "evt", "f.mp4")
    dst = da._clip_dest_dir("SavedClips", "evt")
    assert src.endswith("SavedClips/evt/f.mp4")
    assert dst.endswith("SavedClips/evt")


# --- Encrypted clips (Tesla firmware mid-2026) --------------------------------------
# The car now writes TeslaCam/EncryptedClips/<type>/<event>/ and leaves only a README
# in TeslaCam/<type>/. Archiving only the plain folders silently stopped all dashcam
# archiving from 2026-07-20.

import asyncio
import sqlite3


def _make_cam(tmp_path):
    tc = tmp_path / "TeslaCam"
    (tc / "SentryClips").mkdir(parents=True)
    (tc / "SentryClips" / "-README_en.txt").write_text("see EncryptedClips")
    ev = tc / "EncryptedClips" / "SentryClips" / "2026-10-23_18-58-04"
    ev.mkdir(parents=True)
    (ev / "2026-10-23_18-58-04-front.mp4").write_bytes(b"x" * 10)
    (ev / "event.json").write_text("{}")
    (tc / "EncryptedClips" / "SentryClips" / "-README_en.txt").write_text("readme")
    rc = tc / "EncryptedClips" / "RecentClips"
    rc.mkdir()
    (rc / "2026-10-26_12-52-33-front.mp4").write_bytes(b"r")
    return tc


def test_discovers_encrypted_events_but_not_recent_or_readmes(tmp_path, db_path, client, monkeypatch):
    _make_cam(tmp_path)
    monkeypatch.setattr(da, "CAM_MOUNT", str(tmp_path))
    found = asyncio.run(da._discover_unarchived(db_path))
    assert sorted((c["event_type"], c["clip_file"]) for c in found) == [
        ("EncryptedClips/SentryClips", "2026-10-23_18-58-04-front.mp4"),
        ("EncryptedClips/SentryClips", "event.json"),
    ]


def test_already_archived_encrypted_clip_is_skipped(tmp_path, db_path, client, monkeypatch):
    _make_cam(tmp_path)
    monkeypatch.setattr(da, "CAM_MOUNT", str(tmp_path))
    con = sqlite3.connect(db_path)
    con.execute(
        "INSERT INTO dashcam_archived_clips (event_type, event_dir, clip_file, size_bytes) "
        "VALUES (?,?,?,?)",
        ("EncryptedClips/SentryClips", "2026-10-23_18-58-04", "event.json", 2),
    )
    con.commit()
    con.close()
    found = asyncio.run(da._discover_unarchived(db_path))
    assert [c["clip_file"] for c in found] == ["2026-10-23_18-58-04-front.mp4"]


def test_encrypted_clips_land_in_their_own_tree_on_the_share():
    d = da._clip_dest_dir("EncryptedClips/SentryClips", "evt")
    assert d == f"{da.ARCHIVE_MOUNT}/EncryptedClips/SentryClips/evt"
    assert da.is_encrypted_type("EncryptedClips/SavedClips")
    assert not da.is_encrypted_type("SavedClips")


# --- M1: a clip archived mid-write is re-archived once the car finishes it ----------

def _record(db_path, size, clip="2026-10-23_18-58-04-front.mp4"):
    con = sqlite3.connect(db_path)
    con.execute(
        "INSERT INTO dashcam_archived_clips (event_type, event_dir, clip_file, size_bytes) "
        "VALUES (?,?,?,?)",
        ("EncryptedClips/SentryClips", "2026-10-23_18-58-04", clip, size),
    )
    con.commit()
    con.close()


def test_clip_that_grew_after_archiving_is_rediscovered(tmp_path, db_path, client, monkeypatch):
    _make_cam(tmp_path)                      # front.mp4 is 10 bytes on the cam
    monkeypatch.setattr(da, "CAM_MOUNT", str(tmp_path))
    _record(db_path, 4)                      # rsync caught it at 4 bytes
    _record(db_path, 2, clip="event.json")   # unchanged
    found = asyncio.run(da._discover_unarchived(db_path))
    assert [(c["clip_file"], c["size_bytes"]) for c in found] == [
        ("2026-10-23_18-58-04-front.mp4", 10),
    ]


def test_clip_with_matching_size_is_not_rearchived(tmp_path, db_path, client, monkeypatch):
    _make_cam(tmp_path)
    monkeypatch.setattr(da, "CAM_MOUNT", str(tmp_path))
    _record(db_path, 10)
    _record(db_path, 2, clip="event.json")
    assert asyncio.run(da._discover_unarchived(db_path)) == []


def test_rearchive_updates_the_recorded_size(tmp_path, db_path, client):
    _record(db_path, 4)
    con = sqlite3.connect(db_path)
    con.execute("UPDATE dashcam_archived_clips SET archived_at = '2000-01-01 00:00:00'")
    con.commit()
    clip = {"event_type": "EncryptedClips/SentryClips", "event_dir": "2026-10-23_18-58-04",
            "clip_file": "2026-10-23_18-58-04-front.mp4", "size_bytes": 10}
    asyncio.run(da._record_archived(db_path, clip, 7))
    rows = con.execute(
        "SELECT size_bytes, archive_job_id, archived_at FROM dashcam_archived_clips"
    ).fetchall()
    con.close()
    assert len(rows) == 1
    size, job, at = rows[0]
    assert (size, job) == (10, 7)
    assert not at.startswith("2000")


def test_record_archived_inserts_new_rows(tmp_path, db_path, client):
    clip = {"event_type": "SavedClips", "event_dir": "e", "clip_file": "f.mp4", "size_bytes": 3}
    asyncio.run(da._record_archived(db_path, clip, 1))
    con = sqlite3.connect(db_path)
    assert con.execute("SELECT size_bytes FROM dashcam_archived_clips").fetchall() == [(3,)]
    con.close()
