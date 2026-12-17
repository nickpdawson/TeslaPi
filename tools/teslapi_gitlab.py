#!/usr/bin/env python3
"""TeslaPi GitLab board CLI for agents and developers.

Reads ~/private/gitlab_agent_token.txt (or GITLAB_TOKEN_FILE) and talks to
https://gitlab.dev.dzsec.net/api/v4 for project shift-human/teslapi (ID 11).
Never prints or logs the token.
"""

import argparse
import json
import os
import pathlib
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = os.environ.get("TESLAPI_GITLAB_URL", "https://gitlab.dev.dzsec.net/api/v4")
PROJECT_ID = urllib.parse.quote(
    os.environ.get("TESLAPI_GITLAB_PROJECT", "shift-human/teslapi"), safe=""
)
TOKEN_FILE = pathlib.Path(
    os.environ.get(
        "GITLAB_TOKEN_FILE",
        str(pathlib.Path.home() / "private" / "gitlab_agent_token.txt"),
    )
)

STATUS_LABELS = [
    "status/ready",
    "status/in-progress",
    "status/in-review",
    "status/device-qa",
    "status/blocked",
]
STATUS_MAP = {
    "ready": "status/ready",
    "in-progress": "status/in-progress",
    "in-review": "status/in-review",
    "device-qa": "status/device-qa",
    "blocked": "status/blocked",
    "backlog": None,
}
PRIORITY_MAP = {
    "P0": "P0/blocker",
    "P1": "P1/high",
    "P2": "P2/medium",
    "P3": "P3/later",
}
LANE_MAP = {
    "backend": "lane/backend",
    "frontend": "lane/frontend",
    "sync": "lane/sync",
    "deploy": "lane/deploy",
    "security": "lane/security",
    "docs": "lane/docs",
    "release": "lane/release",
    "ceo-decision": "lane/ceo-decision",
}
TYPE_MAP = {
    "feature": "type/feature",
    "bug": "type/bug",
    "gate": "type/gate",
    "decision": "type/decision",
    "devops": "type/devops",
}


class Client:
    def __init__(self):
        if not TOKEN_FILE.is_file():
            sys.exit(f"Token file not found: {TOKEN_FILE}")
        token = TOKEN_FILE.read_text().strip()
        if not token:
            sys.exit(f"Token file is empty: {TOKEN_FILE}")
        self._headers = {
            "PRIVATE-TOKEN": token,
            "Content-Type": "application/json",
        }

    def req(self, method: str, path: str, body=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        r = urllib.request.Request(
            f"{BASE}{path}", data=data, headers=self._headers, method=method
        )
        try:
            with urllib.request.urlopen(r, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            err = e.read().decode("utf-8", errors="replace")
            sys.exit(f"GitLab API error {method} {path}: HTTP {e.code}: {err}")

    def paginate(self, path: str):
        sep = "&" if "?" in path else "?"
        out = []
        page = 1
        while True:
            chunk = self.req("GET", f"{path}{sep}per_page=100&page={page}")
            if not chunk:
                break
            out.extend(chunk)
            if len(chunk) < 100:
                break
            page += 1
        return out


def issue_status(issue) -> str:
    for lbl in issue.get("labels", []):
        if lbl in STATUS_LABELS:
            return lbl
    return "backlog"


def issue_priority(issue) -> str:
    for lbl in issue.get("labels", []):
        if lbl.startswith("P"):
            return lbl
    return "P9"


def format_issue_line(issue) -> str:
    pri = issue_priority(issue)
    ms = (issue.get("milestone") or {}).get("title", "-")
    ms_short = ms.split("—")[0].strip() if "—" in ms else ms
    lanes = [
        lbl.split("/", 1)[1]
        for lbl in issue.get("labels", [])
        if lbl.startswith("lane/")
    ]
    assignees = [a["username"] for a in issue.get("assignees", [])]
    who = f" @{','.join(assignees)}" if assignees else ""
    return f"  #{issue['iid']:<3} [{pri:<10}] [{ms_short:<6}] [{','.join(lanes) or '-'}]{who} {issue['title']}"


def filter_issues(issues, args):
    out = issues
    if getattr(args, "milestone", None):
        want = args.milestone.lower()
        out = [
            i
            for i in out
            if ((i.get("milestone") or {}).get("title", "").lower().startswith(want))
        ]
    if getattr(args, "lane", None):
        lbl = LANE_MAP.get(args.lane, args.lane)
        out = [i for i in out if lbl in i.get("labels", [])]
    if getattr(args, "priority", None):
        lbl = PRIORITY_MAP.get(args.priority.upper(), args.priority)
        out = [i for i in out if lbl in i.get("labels", [])]
    if getattr(args, "status", None):
        want = STATUS_MAP.get(args.status, args.status)
        if want is None:
            out = [i for i in out if issue_status(i) == "backlog"]
        else:
            out = [i for i in out if want in i.get("labels", [])]
    if getattr(args, "assignee", None):
        out = [
            i
            for i in out
            if any(a["username"] == args.assignee for a in i.get("assignees", []))
        ]
    return out


def cmd_board(cl: Client, args):
    issues = filter_issues(
        cl.paginate(f"/projects/{PROJECT_ID}/issues?state=opened"), args
    )
    cols = [
        "status/ready",
        "status/in-progress",
        "status/in-review",
        "status/device-qa",
        "status/blocked",
        "backlog",
    ]
    grouped = {c: [] for c in cols}
    for i in issues:
        grouped[issue_status(i)].append(i)
    for col in cols:
        items = sorted(grouped[col], key=lambda x: (issue_priority(x), x["iid"]))
        print(f"\n=== {col.upper()} ({len(items)}) ===")
        for it in items:
            print(format_issue_line(it))


def cmd_list(cl: Client, args):
    issues = filter_issues(
        cl.paginate(f"/projects/{PROJECT_ID}/issues?state={args.state}"), args
    )
    issues.sort(
        key=lambda x: (
            (x.get("milestone") or {}).get("title", "Z"),
            issue_priority(x),
            x["iid"],
        )
    )
    print(f"Issues ({len(issues)}):")
    for it in issues:
        st = issue_status(it).replace("status/", "")
        print(f"{format_issue_line(it)}  ({st})")


def cmd_nick_queue(cl: Client, args):
    issues = cl.paginate(f"/projects/{PROJECT_ID}/issues?state=opened")
    q = [
        i
        for i in issues
        if "lane/ceo-decision" in i.get("labels", [])
        or "status/device-qa" in i.get("labels", [])
        or "status/blocked" in i.get("labels", [])
        or any(a["username"] == "ndawson" for a in i.get("assignees", []))
    ]
    q.sort(
        key=lambda x: (
            (x.get("milestone") or {}).get("title", "Z"),
            issue_priority(x),
            x["iid"],
        )
    )
    print(f"Nick queue ({len(q)} open items):")
    for it in q:
        st = issue_status(it).replace("status/", "")
        print(f"{format_issue_line(it)}  ({st})")


def cmd_show(cl: Client, args):
    i = cl.req("GET", f"/projects/{PROJECT_ID}/issues/{args.iid}")
    notes = cl.paginate(f"/projects/{PROJECT_ID}/issues/{args.iid}/notes?sort=asc")
    print(f"#{i['iid']} [{i['state']}] {i['title']}")
    print(f"URL: {i['web_url']}")
    print(f"Milestone: {(i.get('milestone') or {}).get('title', '-')}")
    print(f"Labels: {', '.join(i.get('labels', []))}")
    print(
        f"Assignees: {', '.join(a['username'] for a in i.get('assignees', [])) or '-'}"
    )
    print(f"Due: {i.get('due_date') or '-'}\n")
    print(i.get("description") or "")
    user_notes = [n for n in notes if not n.get("system")]
    if user_notes:
        print("\n--- Comments ---")
        for n in user_notes[-10:]:
            print(f"[{n['created_at'][:16]} @{n['author']['username']}] {n['body']}\n")


def set_status(cl: Client, iid: int, target_status: str):
    if target_status not in STATUS_MAP:
        sys.exit(
            f"Unknown status '{target_status}'. Choose from: {', '.join(STATUS_MAP)}"
        )
    issue = cl.req("GET", f"/projects/{PROJECT_ID}/issues/{iid}")
    labels = [lbl for lbl in issue.get("labels", []) if lbl not in STATUS_LABELS]
    new_lbl = STATUS_MAP[target_status]
    if new_lbl:
        labels.append(new_lbl)
    cl.req("PUT", f"/projects/{PROJECT_ID}/issues/{iid}", {"labels": ",".join(labels)})


def cmd_claim(cl: Client, args):
    set_status(cl, args.iid, "in-progress")
    body = (
        f"Claimed by `{args.agent}` on `{args.host}`.\n"
        f"- Repo: `{args.repo}`\n"
        f"- Branch: `{args.branch}`"
    )
    if args.message:
        body += f"\n- Note: {args.message}"
    cl.req("POST", f"/projects/{PROJECT_ID}/issues/{args.iid}/notes", {"body": body})
    print(f"Claimed #{args.iid} -> status/in-progress")


def cmd_move(cl: Client, args):
    set_status(cl, args.iid, args.status)
    if args.message:
        cl.req(
            "POST",
            f"/projects/{PROJECT_ID}/issues/{args.iid}/notes",
            {"body": args.message},
        )
    print(f"Moved #{args.iid} -> {args.status}")


def cmd_comment(cl: Client, args):
    cl.req(
        "POST",
        f"/projects/{PROJECT_ID}/issues/{args.iid}/notes",
        {"body": args.message},
    )
    print(f"Commented on #{args.iid}")


def cmd_close(cl: Client, args):
    issue = cl.req("GET", f"/projects/{PROJECT_ID}/issues/{args.iid}")
    labels = [lbl for lbl in issue.get("labels", []) if lbl not in STATUS_LABELS]
    if args.message:
        cl.req(
            "POST",
            f"/projects/{PROJECT_ID}/issues/{args.iid}/notes",
            {"body": f"Closing evidence:\n{args.message}"},
        )
    cl.req(
        "PUT",
        f"/projects/{PROJECT_ID}/issues/{args.iid}",
        {"labels": ",".join(labels), "state_event": "close"},
    )
    print(f"Closed #{args.iid}")


def cmd_create(cl: Client, args):
    labels = []
    if args.priority:
        labels.append(PRIORITY_MAP.get(args.priority.upper(), args.priority))
    for ln in args.lane or []:
        labels.append(LANE_MAP.get(ln, ln))
    if args.type:
        labels.append(TYPE_MAP.get(args.type, args.type))
    if args.status and STATUS_MAP.get(args.status):
        labels.append(STATUS_MAP[args.status])

    payload = {"title": args.title, "labels": ",".join(labels)}
    if args.body_file:
        payload["description"] = pathlib.Path(args.body_file).read_text()
    elif args.body:
        payload["description"] = args.body

    if args.milestone:
        ms_list = cl.paginate(f"/projects/{PROJECT_ID}/milestones?state=active")
        match = [
            m
            for m in ms_list
            if m["title"].lower().startswith(args.milestone.lower())
        ]
        if not match:
            sys.exit(f"Milestone not found matching '{args.milestone}'")
        payload["milestone_id"] = match[0]["id"]

    created = cl.req("POST", f"/projects/{PROJECT_ID}/issues", payload)
    print(f"Created #{created['iid']}: {created['title']}\n{created['web_url']}")


def main():
    p = argparse.ArgumentParser(description="TeslaPi GitLab board helper")
    sub = p.add_subparsers(dest="cmd", required=True)

    pb = sub.add_parser("board", help="Show Kanban board columns")
    pb.add_argument("--milestone", help="Milestone prefix (e.g. v0.4.0, v0.5.0)")
    pb.add_argument("--lane", choices=sorted(LANE_MAP))
    pb.add_argument("--priority", choices=sorted(PRIORITY_MAP))
    pb.add_argument("--assignee")
    pb.set_defaults(func=cmd_board)

    pl = sub.add_parser("list", help="List issues")
    pl.add_argument("--state", default="opened", choices=["opened", "closed", "all"])
    pl.add_argument("--milestone")
    pl.add_argument("--lane", choices=sorted(LANE_MAP))
    pl.add_argument("--priority", choices=sorted(PRIORITY_MAP))
    pl.add_argument("--status", choices=sorted(STATUS_MAP))
    pl.add_argument("--assignee")
    pl.set_defaults(func=cmd_list)

    pn = sub.add_parser(
        "nick-queue", help="List CEO decisions, blocked items, and device QA queue"
    )
    pn.set_defaults(func=cmd_nick_queue)

    ps = sub.add_parser("show", help="Show issue details and comments")
    ps.add_argument("iid", type=int)
    ps.set_defaults(func=cmd_show)

    pc = sub.add_parser("claim", help="Claim an issue (moves to status/in-progress)")
    pc.add_argument("iid", type=int)
    pc.add_argument("--host", required=True)
    pc.add_argument("--repo", required=True)
    pc.add_argument("--branch", required=True)
    pc.add_argument("--agent", default="agent")
    pc.add_argument("-m", "--message", default="")
    pc.set_defaults(func=cmd_claim)

    pm = sub.add_parser("move", help="Move an issue to a board column")
    pm.add_argument("iid", type=int)
    pm.add_argument("status", choices=sorted(STATUS_MAP))
    pm.add_argument("-m", "--message", default="")
    pm.set_defaults(func=cmd_move)

    pcm = sub.add_parser("comment", help="Add a comment to an issue")
    pcm.add_argument("iid", type=int)
    pcm.add_argument("-m", "--message", required=True)
    pcm.set_defaults(func=cmd_comment)

    px = sub.add_parser("close", help="Close an issue with evidence")
    px.add_argument("iid", type=int)
    px.add_argument("-m", "--message", required=True)
    px.set_defaults(func=cmd_close)

    pcr = sub.add_parser("create", help="Create a new issue")
    pcr.add_argument("--title", required=True)
    pcr.add_argument("--milestone", help="e.g. v0.4.0, v0.5.0, v1.0.0")
    pcr.add_argument("--lane", action="append", choices=sorted(LANE_MAP))
    pcr.add_argument("--priority", choices=sorted(PRIORITY_MAP), default="P1")
    pcr.add_argument("--type", choices=sorted(TYPE_MAP), default="feature")
    pcr.add_argument("--status", choices=sorted(STATUS_MAP), default="ready")
    pcr.add_argument("--body", default="")
    pcr.add_argument("--body-file")
    pcr.set_defaults(func=cmd_create)

    args = p.parse_args()
    args.func(Client(), args)


if __name__ == "__main__":
    main()
