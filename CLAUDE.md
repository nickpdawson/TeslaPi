# Claude Code Instructions — TeslaPi

Read and follow `AGENTS.md` in full — it is the single canonical set of operating rules for all agents in this repository.

Quick reminders:
- Work in an isolated git worktree under `~/teslapi-work/<slug>`; never merge to `main`.
- Respect your declared file scope strictly.
- Run backend tests via `PYTHONPATH=. /Users/ndawson/Development/TeslaPi/.venv/bin/pytest -q` and frontend checks via `cd frontend && npx vitest run && npx tsc --noEmit && npm run build`.
- Track issues via `python3 tools/teslapi_gitlab.py` (never print `~/private/gitlab_agent_token.txt`).
- Append a `Did / Why / State / Next / Gates` entry to `developer_log.md` (or report to the integrator for single-file log integration) before finishing.
