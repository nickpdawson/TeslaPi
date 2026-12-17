# Iteration 87 at-home acceptance

Run with the car parked at home, on Wi-Fi, NAS up. Pi: `pi@10.15.9.222`. Deploy from the `fix/sync-reliability` branch:

    ./deploy/deploy-to-pi.sh 10.15.9.222 pi

Optional: turn music off for the first archive pass so the two can be checked one at a time:

    curl -s -X PUT http://10.15.9.222/api/auto-sync/config -H 'Content-Type: application/json' -d '{"music_enabled":false}'

## 1. Leftover unit is gone

    ssh pi@10.15.9.222 'systemctl is-enabled teslausb; systemctl is-active teslausb'

Expect `disabled` / `inactive`.

## 2. Encrypted clips archive

Within 5 minutes of the restart the loop starts a job that finds the ~31 encrypted events.

    curl -s http://10.15.9.222/api/archive/status

Expect `clips_total` > 0 on the latest job, then `completed` (or `partial` with a reason). Throughput is roughly 4 MB/s, so 60 GB takes a few hours. On the NAS, `//matterhorn.dzsec.net/teslamedia/EncryptedClips/SentryClips/<date>/` should fill in. Spot-check one clip's size against the car's copy.

In the UI, Dashcam shows the October events with an "Encrypted" badge; opening one lists downloadable files. One file dropped into dashcam.tesla.com should play.

## 3. Dashcam space is freed

Runs on the first check after the encrypted backlog finishes archiving (drive was 93% full, so it qualifies).

    curl -s http://10.15.9.222/api/auto-sync/status | python3 -m json.tool

Expect `last_purge` with `events` > 0 and no `error`. The oldest events go first (the June and earlier plain `SavedClips`, already on the NAS). The car's drives drop for about a minute, then come back. `curl -s http://10.15.9.222/api/archive/status` then shows `cam_free_bytes` near 30% of `cam_total_bytes`.

Check one deleted event still exists, complete, on the NAS. If `events` is 0 with no error, nothing passed verification: compare a clip's size and mtime on the car (read-only mount) against the NAS before touching anything.

To hold it off: `curl -s -X PUT http://10.15.9.222/api/auto-sync/config -H 'Content-Type: application/json' -d '{"purge_enabled":false}'`

## 4. Music resumes

Turn music back on if it was off. After the archive backlog finishes, the next check (5 min) starts a job with mode `new`.

    curl -s http://10.15.9.222/api/music/sync/status

Expect `mode: "new"`, `files_total` near the unsynced count (~10.9k tracks, ~350 GB), not 30k / 1 TB. `files_copied` climbs in steps of 50.

## 5. Drive-away

Leave mid-sync. Within ~4 minutes the car's USB drives come back (dashcam icon). The job ends `failed` with "music share unreachable for 120s". On return, the first check at least 30 minutes after it failed starts a new `new` job that skips everything already copied.

## 6. User cancel is respected

Cancel a running sync in the UI. It must not restart on its own. Start one by hand ("Sync New") to re-arm.
