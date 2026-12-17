# Changelog

## Unreleased

Planned as v0.4.0: music sync and index reliability, dashcam space management,
Phase 6a UI fixes. Merged on `main`; not yet deployed to the car's Pi.

### Added

- **Encrypted dashcam clips are archived.** Tesla firmware now writes clips to
  `TeslaCam/EncryptedClips/<type>/`, and the archiver only scanned the plain folders,
  so nothing was archived after 2026-07-20. Both trees are scanned; encrypted clips
  keep their own tree on the share. The viewer flags encrypted events and offers the
  files for dashcam.tesla.com.
- **Cam auto-purge (on by default).** When the cam drive drops under 20% free, the
  oldest Saved/Sentry events are deleted until 30% is free. An event qualifies only
  when every file is recorded as archived and the NAS copy matches size, mtime and a
  SHA-256 of its first and last 64 KiB; each file is re-checked before deletion and
  RecentClips are never touched. Toggle in Settings.
- **Automatic music re-index.** Auto-sync re-indexes the share when the index is
  empty, incomplete, or over 24 hours old, with a 2-hour back-off after a failure.
- **Music auto-resume.** After each archive check, auto-sync starts a "new" music
  sync when unsynced music exists and the share answers. A user cancel is respected.
- **`MUSIC_*` share config.** `MUSIC_SERVER`, `MUSIC_SHARE_NAME`, `MUSIC_SHARE_TYPE`,
  `MUSIC_USER`, `MUSIC_PASSWORD`/`MUSIC_PASS` and `MUSIC_DOMAIN` are read before the
  archive-share keys. Archive credentials are used for music only when no music
  credential is set and the music share is on the archive server.
- **Music format preference (`MUSIC_PREFER_AAC`, off by default).** When on, a FLAC
  is copied only if the source share has no M4A/AAC file with the same base name in
  the same folder. Works for selective, full and "Sync New" syncs, never deletes
  anything from the drive, and is set in **Settings → Network Shares** or via
  `PUT /api/config`. Ported from the retired teslausb-musicsync script without its
  bugs (it deleted every FLAC each run and still copied FLACs next to their M4As).
- **Persistent header nav** (Dashboard, Dashcam, Music, Files, Network, Settings) with
  44px targets. Files had no entry point before.

### Fixed — music index

- The idle share-unmount no longer fires during a re-index. It unmounted the share
  5 minutes in, every remaining artist failed to list, and stale pruning deleted D–Z
  from the index (on the Pi: 349 of 1,989 artists left).
- The indexer fails closed: stale rows are pruned only after a walk with no skipped
  artists, no stat errors and a live mount root. An unreadable or empty mount root
  over a populated index raises instead of pruning. Each run records whether it was
  complete, and an incomplete run is not stamped as current.
- Commits after every artist, so no SQLite write lock is held across a WAN walk.
- A looping symlink at the top level no longer aborts the whole index.

### Fixed — music sync

- **Endless partial-sync loop.** Jobs #37–#1178 on the Pi ran every 30 minutes, took
  the USB drives offline and copied nothing, because 54 files deleted from the NAS
  failed every 50-file batch. A partial batch is now settled file by file: rows for
  files gone from the share are deleted, files already on the drive at full size are
  marked synced, only the rest stay unsynced. Only `FileNotFoundError` /
  `NotADirectoryError` count as gone; other errors (EIO, ESTALE, EACCES, ENOTCONN)
  prune nothing, and nothing is pruned if the share drops mid-batch.
- Terminal job records carry real `files_copied` / `bytes_copied`, so a stuck job that
  moved 0 bytes is detected and backed off for 6 hours.
- Selective sync runs in bounded batches with a checkpoint per batch, so a large
  "Sync New" no longer trips the stall watchdog and an interrupted sync resumes.
- Selection matched prefix siblings ("Album" pulled in "Album (Deluxe)") and counted
  overlaps twice; "Sync New" sized a 471 GB library at 1.05 TB. Fixed.
- Sync DB writes use a 30 s busy timeout and tolerate lock contention, so a long sync
  is not killed by "database is locked".
- After a drive-away the share wait drops from 3600 s to 120 s, so the car gets its
  drives back in about 4 minutes.

### Fixed — Music UI

- Partial, failed and interrupted syncs show as such; the On Tesla footer no longer
  says "Idle" after a bad run.
- The indexing banner shows artist progress and an amber "incomplete" warning with
  the backend's message; red "Indexing failed" only when nothing was walked.
- Library selection keeps the leading `/` so selected paths match the index.
- Sync and index polls stop on unmount; Sync Selected is disabled while indexing.
- `music.css` uses margins instead of CSS `gap` (Tesla browser).

### Fixed — gadget and filesystem safety

- `teslapi-gadget-enable.sh` refuses to bind while any backing image is mounted
  read-write, attached to a read-write loop, unreadable, or a hold file exists.
- Cam purge reads the NAS before taking the gadget down, runs fsck before writing,
  and re-presents the drive only after the image is unmounted and loop-free. A
  killed, timed-out or failed fsck, or a failed release, leaves the gadget down with
  a hold set. NFS archive mounts are soft with bounded retries and the candidate scan
  is capped at 120 s, so a dead share records an error instead of hanging.
- One lock serializes every gadget-down window (purge, lock-chime upload/remove,
  `/gadget/toggle`); conflicting requests get 409.
- On startup, a gadget left down by a dead run is re-enabled only when every image is
  unmounted and loop-free and no hold is set.
- A clip whose size changed after archiving (copied mid-write) is re-archived.
- `install.sh` disables the leftover `teslausb.service`, which restarted 8,000+ times
  a day.

### Fixed — setup wizard and Files (Phase 6a)

- `/setup/complete` errors are shown, and setup is marked complete only after
  provisioning reports done; a run that stops part-way or never starts is a failure.
- The Storage step names the target device (path, model, size) and requires a
  confirmation checkbox before it can be wiped.
- Files: the folder tree is a drawer on phones (takes focus on open, returns it on close, closes on Escape);
  touch-cancel no longer opens an entry; uploads in flight are aborted on unmount.

### Tests and CI

- 282 backend + 101 frontend tests at the v0.4.0 merge.
- New OpenAPI contract tests: `app.openapi()` builds, typed models and the untyped
  status endpoints keep the snake_case keys the UI reads, and stylesheets are checked
  for `backdrop-filter` and CSS `gap:`.
- Fixed a 1-in-16 flake in `test_session_token_roundtrip_and_expiry`.
- CI: pushes run on `main` only (pull requests on any branch), explicit typecheck
  step, 200 KB gzipped bundle limit, and a `bash -n` job for `deploy/*.sh`.

## v0.3.0 — App auth, archived-clip playback, security hardening

Builds on v0.2.0 with a login gate, watchable archived dashcam footage, and another
round of security hardening. All changes are unit-tested and verified on real
hardware; the whole suite (141 tests) and CI are green.

### Added

- **App authentication (opt-in login gate).** Set a password under **Settings →
  Security** to require sign-in for the whole app. Hashed storage (pbkdf2), stateless
  signed session cookies, a login screen, and set/change/disable controls. Dormant
  until you set a password, so existing installs are unaffected until you opt in.
- **Archived dashcam clip playback.** Previously every archived event 404'd in the
  viewer because playback read the cam image (unmounted while the car owns the USB
  drive). Clips now stream from the NAS archive share (read-only, on demand) with HTTP
  Range seeking — all archived footage is watchable again.

### Security

- The API now binds to `127.0.0.1` only — nginx is the sole public listener. It was
  reachable directly on `:8080` from anywhere on the network, bypassing the front door.
- Locked the local-music delete path against traversal (a crafted `../` path could have
  deleted the NAS source share); added regression tests.

### Fixed

- Dashcam archive wrote clips to the share root but pre-created a mismatched
  `TeslaCam/` directory tree — removed the dead path and pinned the layout.
- Re-indexing the music library now provably prunes files removed from the share and
  resets changed files for re-sync (so a source reorg/de-dupe indexes cleanly); fixed a
  dev-mode-only crash in the mock indexer.
- CI: the frontend job ran on Node 20, too old for the test runner, so it failed to
  execute; bumped to Node 22.

### Tests

- 102 backend + 39 frontend = **141 tests**, including an API contract-drift guard
  (frontend paths must resolve to real backend routes) and coverage of the rsync
  progress/retry accounting.

### Upgrade notes

Your data on `/mutable/teslapi/` persists. See the [Updating section of the
README](README.md#updating). Nothing changes in behavior until you opt into auth via
Settings → Security. Same known limitations as v0.2.0 apply for the not-yet-done items
(provisioning from a bare SD card, OTA restart/rollback, privilege separation).

## v0.2.0 — Sync reliability & data-safety hardening

This release fixes the root cause of syncs silently stalling, hardens the
gadget/mount lifecycle against filesystem corruption, and adds a real automated
test suite (117 tests). All fixes were verified on live hardware.

### Fixed — music/video sync reliability

- **Orphaned syncs no longer pin the dashboard on "syncing" forever.** A sync
  interrupted by a crash or restart was left `status='running'` in the database with
  no process behind it, so the UI reported "syncing" indefinitely and masked that the
  drive was idle. Startup reconciliation now marks orphaned running/pending jobs as
  `interrupted`. This was the root cause behind "nothing has synced in months."
- **rsync partial transfers (exit 23/24) are no longer recorded as success.** They're
  modeled as `partial`, files are only marked synced when actually transferred, and the
  gaps retry on the next sync instead of being skipped forever.
- **Progress counter no longer exceeds 100%.** `files_copied` is pinned to the real
  transferred-file count (rsync's live counter also counts the directories it creates).
- Resilient rsync supervision: stall detection, cumulative-byte accounting across
  retries, a classified exit-code retry policy, and CIFS remount on network failures.

### Fixed — data safety (gadget & filesystem)

- **Gadget disable now fails loudly if the USB controller won't unbind**, and a sync
  aborts before mounting the backing image rather than risking two writers on one FAT
  filesystem (drive corruption). Verified on hardware.
- **`/api/gadget/toggle` works again.** It previously called scripts that were never
  installed (failed 100% on a real device); it now uses the same proven, installed
  gadget scripts as the sync path.
- **The idle share-unmount no longer races an active sync** — it can no longer
  lazy-detach the source share out from under a running rsync.
- The image-release gate before re-enabling the gadget fails safe (never re-presents a
  still-mounted read-write image to the car).

### Fixed — status & API correctness

- Truthful system state (real CPU/temp/RAM; no more stale or invented status).
- Datetime fields (`last_archive_at`, `last_sync_at`, dashcam event timestamps) are
  serialized correctly; one of these would previously crash the Home Assistant push
  loop once an archive had completed.
- Version reporting is now proper semver end-to-end (`pyproject` → `VERSION` →
  `/api/health` → in-app updater), so update detection works.

### Added

- Automated test suite: **81 backend + 36 frontend = 117 tests**, including
  subprocess-level coverage of the gadget-disable safety contract.
- Custom Tesla lock-chime upload; dashcam events grouped into events with camera counts.

### Upgrade notes

No action needed for your data — `/mutable/teslapi/` persists across updates. See the
[Updating section of the README](README.md#updating) for the three upgrade paths
(in-app updater, `deploy-to-pi.sh`, or manual `update.sh`). Updates only restart
`teslapi.service` and `nginx`; dashcam recording and the car's drives are never
interrupted.

If your music library was reorganized on the source share after it was last indexed,
re-index from **Music → Reindex** before syncing so the library paths match the share.

### Known limitations

- App authentication is not yet implemented — keep the UI on a trusted network / behind
  WireGuard.
- First-run provisioning from a bare SD card (`setup-teslapi.sh`) still has rough edges;
  the tested path is deploying onto a working teslausb Pi.
- Dashcam archive lifecycle cleanup (cancellation, `delete_after`, NFS share type) is
  still in progress.
