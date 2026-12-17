# TeslaPi DevOps & Board Conventions

## Systems of Record
- **Issue tracker / Kanban board (GitLab CE):** `https://gitlab.dev.dzsec.net/shift-human/teslapi` (Project ID: `11`, namespace `shift-human/teslapi`)
- **Code hosting (`origin`):** `https://github.com/nickpdawson/TeslaPi.git` (public GitHub repo used by CI and the in-app GitHub Releases OTA updater)
- **Local worktrees:** `~/teslapi-work/<slug>` (never `/tmp`, never edit main checkout directly)
- **Live hardware target:** `pi@10.15.9.222` (car-mounted Pi 4, deployed via `./deploy/deploy-to-pi.sh 10.15.9.222 pi`)

## GitLab CLI Helper
`tools/teslapi_gitlab.py` reads `~/private/gitlab_agent_token.txt` without printing it:
```bash
python3 tools/teslapi_gitlab.py board
python3 tools/teslapi_gitlab.py list --status ready
python3 tools/teslapi_gitlab.py nick-queue
python3 tools/teslapi_gitlab.py show <iid>
python3 tools/teslapi_gitlab.py claim <iid> --host <host> --repo TeslaPi --branch <branch> --agent <agent>
python3 tools/teslapi_gitlab.py move <iid> in-review -m "Branch, SHA, test counts, adversarial review PASS"
python3 tools/teslapi_gitlab.py comment <iid> -m "..."
python3 tools/teslapi_gitlab.py close <iid> -m "Merge SHA + verification evidence"
```

## Labels & Milestones
- **Status (mutually exclusive):** `status/ready`, `status/in-progress`, `status/in-review`, `status/device-qa`, `status/blocked` (no status label = backlog)
- **Priority:** `P0/blocker`, `P1/high`, `P2/medium`, `P3/later`
- **Lane:** `lane/backend`, `lane/frontend`, `lane/sync`, `lane/deploy`, `lane/security`, `lane/docs`, `lane/release`, `lane/ceo-decision`
- **Type:** `type/feature`, `type/bug`, `type/gate`, `type/decision`, `type/devops`
- **Milestones:**
  - `v0.4.0 — Sync Reliability & Music Fix`
  - `v0.5.0 — UX Polish & Hardening`
  - `v1.0.0 — Fresh Provisioning & Privilege Drop`

## Branch, Commit & Merge Rules
- Branch naming: `<type>/<iid>-<slug>` (or descriptive `fix/<slug>`, `feat/<slug>`, `devops/<slug>`)
- Commit trailer: `Refs: teslapi#<iid>`
- Single merge authority: Only the Central DevOps Lead merges `--no-ff` into `main`, verifies `git merge-tree --write-tree`, runs post-merge backend + frontend tests + build, pushes `origin/main`, deletes merged branches, and updates GitLab.

## Test & Build Commands
```bash
PYTHONPATH=. .venv/bin/pytest -q
cd frontend && npx vitest run && npx tsc --noEmit && npm run build
bash deploy/build.sh
```
