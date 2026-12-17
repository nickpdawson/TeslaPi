# TeslaPi Agent Operating Rules

Every coding agent (Antigravity, Claude Code, Codex, or subagent) working in this repo must follow these rules. `CLAUDE.md` mirrors this file so all agent types behave identically.

## Read This First
Before proposing or writing code, read:
1. `DEVOPS.md` (GitLab project/board/label/branch conventions and `tools/teslapi_gitlab.py`)
2. `pm_decisions.md` (numbered CEO rulings `D-01`, `D-02`, ... — newest wins)
3. `teslapi_fix_plan.md` and `teslapi_api.md` (known issues, API contract, architecture)
4. Tail of `developer_log.md` (last 150 lines — trust the log over chat memory)
5. The target GitLab issue via `python3 tools/teslapi_gitlab.py show <iid>`

## Roles & Single Merge Authority
- **CEO / Product Owner (Nick):** Owns product priorities, UX rulings, physical-car QA, and release/deploy go-ahead.
- **Central DevOps Lead / Integrator:** Single merge authority for `main`. Owns scoping, disjoint lane dispatch, gate verification, `--no-ff` merges, branch cleanup, and release builds. Does not write feature code directly.
- **Feature-lane agents:** Work in isolated git worktrees under `~/teslapi-work/<slug>` off `origin/main` (never `/tmp`, never edit the shared checkout directly). Stay strictly inside declared file scope. Never merge to `main` or delete remote branches. Push feature branch, pass tests + independent adversarial review (0 Blocker / 0 High / 0 Medium), move issue to `status/in-review`, and stop.

## Non-Negotiable Engineering Constraints
1. **USB gadget / FAT filesystem integrity:** Never mount a backing image read-write while the USB gadget is bound to the UDC, and never re-enable the gadget until the image is positively verified unmounted and loop-detached.
2. **Tesla browser compatibility:** No CSS `gap:` in stylesheets (use explicit margins), no `backdrop-filter`, touch targets >= 44px, frontend production bundle stays well under 200 KB gzipped.
3. **Fail-closed safety:** Never wipe or prune DB/index/cam data on an unreadable share or incomplete walk. Never loosen failing tests or safety floors to force a green build — escalate honestly on GitLab.
4. **Upstream teslausb compatibility:** Preserve `teslausb_setup_variables.conf` format and never interrupt active dashcam recording during updates.

## Hosts & Build Hygiene
- **Workstation (macOS):** Runs backend tests (`PYTHONPATH=. .venv/bin/pytest -q`), frontend tests/typecheck/build (`cd frontend && npx vitest run && npx tsc --noEmit && npm run build`), and tarball builds (`bash deploy/build.sh`).
- **Live Pi (`pi@10.15.9.222`, Debian 13 trixie):** Car-mounted Raspberry Pi 4. Read-only diagnostics (`curl`, `journalctl`, read-only SQLite) are safe when parked at home. Never deploy or restart `teslapi.service` without explicit CEO authorization or verified clean build + tests.
- Commit explicit paths (`git commit --only <files>`) and inspect `git show --stat HEAD` immediately afterward to prevent Syncthing race accidents.

## Secrets Policy
- Reference secret files by path only (`~/private/gitlab_agent_token.txt`, `/boot/firmware/teslausb_setup_variables.conf`).
- Never read secrets into output, echo tokens/passwords, copy credentials into the repo, or commit `.conf`, `.pem`, `.key`, or database files.

## `developer_log.md` Entry Format
Append to the bottom of `developer_log.md` at every milestone or stopping point:
```markdown
## YYYY-MM-DD — <host> — <agent/lane>
Did: ...
Why: ...
State: ...
Next: ...
Gates: ... Refs: teslapi#<iid>.
```

## Writing Style
Keep docs, comments, UI copy, commit messages, and issue notes concise, plain, and declarative. State failing gates plainly.
