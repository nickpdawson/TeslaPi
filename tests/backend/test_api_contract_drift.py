"""Contract guards between the frontend and the backend.

- Route paths: every literal frontend API path must resolve to a backend route, so a
  frontend call to an endpoint the backend doesn't define (404/405) fails here instead
  of on the car. Template-literal paths with runtime variables are skipped since they
  can't be matched statically.
- Response shapes: OpenAPI schemas and runtime responses for the status and dashcam
  endpoints must carry the expected fields and use snake_case keys.
- Tesla browser CSS: stylesheets must not use `backdrop-filter`, or flexbox `gap`,
  `row-gap` and `column-gap` outside the exempt grid files.
"""
import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def _backend_routes() -> set[str]:
    routes = set()
    for f in (REPO / "backend" / "routers").glob("*.py"):
        txt = f.read_text()
        m = re.search(r'APIRouter\(prefix="([^"]*)"', txt)
        prefix = m.group(1) if m else ""
        for _meth, path in re.findall(r'@router\.(get|post|put|delete)\("([^"]*)"', txt):
            full = (prefix + path).rstrip("/") or "/"
            routes.add(full)
    return routes


def _frontend_paths() -> set[str]:
    paths = set()
    pat = re.compile(r"\b(?:get|post|put|del)\s*(?:<[^>]*>)?\(\s*'(/[^']*)'")
    for f in (REPO / "frontend" / "src").rglob("*.ts*"):
        for m in pat.finditer(f.read_text()):
            p = m.group(1)
            if "${" in p or p == "/":   # skip runtime-templated paths
                continue
            p = p.split("?", 1)[0]      # query string is not part of the route path
            paths.add(p.rstrip("/") or "/")
    return paths


def _matches(fp: str, routes: set[str]) -> bool:
    for bp in routes:
        rx = "^" + re.sub(r"\\\{[^}]+\\\}", r"[^/]+", re.escape(bp)) + "$"
        if re.match(rx, fp):
            return True
    return False


def test_no_frontend_api_path_is_missing_a_backend_route():
    routes = _backend_routes()
    assert routes, "no backend routes parsed — parser broke"
    fe = _frontend_paths()
    assert fe, "no frontend API paths parsed — parser broke"
    missing = sorted(fp for fp in fe if not _matches(fp, routes))
    assert not missing, (
        "Frontend calls backend endpoints that don't exist (contract drift):\n  "
        + "\n  ".join(missing)
    )


# --- OpenAPI + response-shape contracts (Phase 7) ---------------------------
#
# The path guard above can't see field names. These pin the snake_case keys the
# frontend reads (see frontend/src/api/types.ts and AutoSyncSettings.tsx), so a
# camelCase rename or dropped field fails CI instead of blanking a UI panel.

_SNAKE = re.compile(r"^[a-z][a-z0-9_]*$")


def _non_snake_keys(obj, where="$") -> list[str]:
    bad = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not _SNAKE.match(str(k)):
                bad.append(f"{where}.{k}")
            bad += _non_snake_keys(v, f"{where}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            bad += _non_snake_keys(v, f"{where}[{i}]")
    return bad


def test_openapi_schema_generates():
    from backend.main import app
    schema = app.openapi()
    assert schema["openapi"].startswith("3.")
    paths = schema["paths"]
    for p in (
        "/api/health",
        "/api/music/library/stats",
        "/api/music/sync/status",
        "/api/auto-sync/status",
        "/api/dashcam/events",
    ):
        assert p in paths and "get" in paths[p], f"{p} missing from OpenAPI schema"


# Pre-existing camelCase fields the frontend reads under these exact names
# (frontend/src/api/types.ts). Renaming them is a coordinated backend+frontend
# change; until then they are pinned here so no NEW camelCase field slips in.
_KNOWN_CAMEL = {
    "EventDetailResponse.totalDuration",
    "FileEntry.isDirectory",
    "SetupStatus.detectedConfig",
    "SetupStatus.hasExistingConfig",
    "SetupStatus.setupComplete",
}


def test_openapi_typed_models_are_snake_case():
    from backend.main import app
    components = app.openapi().get("components", {}).get("schemas", {})
    assert components, "no component schemas — response_model coverage regressed"
    bad = [
        f"{name}.{prop}"
        for name, s in components.items()
        for prop in s.get("properties", {})
        if not _SNAKE.match(prop) and f"{name}.{prop}" not in _KNOWN_CAMEL
    ]
    assert not bad, "camelCase fields in API models: " + ", ".join(sorted(bad))


def test_dashcam_events_schema_contract():
    from backend.main import app
    schema = app.openapi()
    resp = schema["paths"]["/api/dashcam/events"]["get"]["responses"]["200"]
    items = resp["content"]["application/json"]["schema"]["items"]["$ref"]
    model = schema["components"]["schemas"][items.rsplit("/", 1)[-1]]
    for field in ("id", "type", "timestamp", "cameras", "archived", "encrypted"):
        assert field in model["properties"], f"EventResponse lost '{field}'"


_REQUIRED_KEYS = {
    "/api/health": {"status", "version", "dev_mode"},
    "/api/music/library/stats": {
        "total_artists", "total_albums", "total_tracks", "total_size",
        "synced_tracks", "unsynced_tracks", "last_indexed_at", "index_complete",
    },
    "/api/music/sync/status": {"status", "job"},
    "/api/auto-sync/status": {
        "enabled", "check_interval", "music_enabled", "purge_enabled",
        "last_purge", "running", "last_check_at", "last_action", "last_action_at",
    },
}


def test_untyped_endpoint_responses_keep_snake_case_contract(client):
    for path, keys in _REQUIRED_KEYS.items():
        r = client.get(path)
        assert r.status_code == 200, f"{path} -> {r.status_code}"
        body = r.json()
        missing = keys - body.keys()
        assert not missing, f"{path} missing keys: {sorted(missing)}"
        assert not _non_snake_keys(body), f"{path} non-snake keys: {_non_snake_keys(body)}"
    purge = client.get("/api/auto-sync/status").json()["last_purge"]
    assert {"at", "events", "bytes", "error"} <= purge.keys()


def test_dashcam_events_response_is_snake_case(client):
    events = client.get("/api/dashcam/events").json()
    assert isinstance(events, list) and events, "dev-mode mock events missing"
    for ev in events:
        assert {"id", "type", "timestamp", "cameras", "archived", "encrypted"} <= ev.keys()
    assert not _non_snake_keys(events)


# --- Tesla browser CSS guard -------------------------------------------------
#
# The Tesla browser has no flexbox `gap` and no `backdrop-filter`. dashcam.css still
# uses `gap:` on its CSS grid layouts (grid gap is supported there), so it is
# exempt from the gap check until those layouts are reworked; every other
# stylesheet must stay gap-free. backdrop-filter is banned everywhere.

_STYLES = REPO / "frontend" / "src" / "styles"
_GAP_EXEMPT = {"dashcam.css"}
# Matches gap/row-gap/column-gap only as a declaration (after `{`, `;` or at line
# start), so selectors such as `.gap:hover` don't trip it.
_GAP_RE = re.compile(r"(?:^|[{;])\s*(?:(?:row|column)-)?gap\s*:", re.M)


def _css_without_comments(path: Path) -> str:
    return re.sub(r"/\*.*?\*/", "", path.read_text(), flags=re.S)


def test_stylesheets_have_no_backdrop_filter():
    files = sorted(_STYLES.glob("*.css"))
    assert files, "no stylesheets found — path moved?"
    bad = [f.name for f in files if "backdrop-filter" in _css_without_comments(f)]
    assert not bad, f"backdrop-filter is unsupported in the Tesla browser: {bad}"


def test_stylesheets_have_no_css_gap_outside_exempt_files():
    bad = [
        f.name
        for f in sorted(_STYLES.glob("*.css"))
        if f.name not in _GAP_EXEMPT and _GAP_RE.search(_css_without_comments(f))
    ]
    assert not bad, f"CSS `gap:` breaks the Tesla browser; use margins: {bad}"
