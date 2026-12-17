# TeslaPi PM / CEO Decisions

Numbered, dated CEO rulings. Newest entry supersedes older docs on conflicts.

## D-01 — 2026-12-17 — GitLab tracking namespace & governance bootstrap
- **Decision:** Track TeslaPi issues and Kanban board in GitLab CE under `shift-human/teslapi` (Project ID `11`), while keeping GitHub (`nickpdawson/TeslaPi`) as `origin` for CI and in-app OTA releases.
- **Ruling by:** Nick (CEO)

## D-02 — 2026-12-17 — Parallel Claude Code execution authority
- **Decision:** Central DevOps Lead is cleared to run parallel isolated `claude --dangerously-skip-permissions` feature/review lanes in `~/teslapi-work/`, verify tests and independent adversarial reviews, merge cleanly to `main`, push, and cut builds as needed to clear the issue backlog.
- **Ruling by:** Nick (CEO)

## D-03 — 2026-12-17 — P0 priority on music sync reliability & completeness
- **Decision:** Prioritize root-cause diagnosis and fixes for incomplete music library (indexer killed at 5m idle unmount, truncating 1,989 NAS artists at #349) and stuck music syncing (1,141 consecutive partial sync loops, missing auto-reindex, `MUSIC_*` config drift, and silent UI status), alongside adversarial review of `fix/sync-reliability` (Lane A) and Phase 6a nav/wizard/touch fixes (Lane B).
- **Ruling by:** Nick (CEO)
