#!/bin/bash
# TeslaPi update runner.
#
# Manual use (unchanged):
#   sudo bash update.sh <tarball_path> <backup_dir>
#
# In-app OTA use: backend/services/updater.py starts this script in its own
# transient systemd unit (systemd-run --unit=teslapi-updater-<ts> --collect), so
# install.sh's `systemctl restart teslapi.service` cannot kill it. That keeps the
# post-restart health check and the rollback alive.
#
# Options (before the positional arguments):
#   --status-file PATH   write machine-readable progress/result JSON here
#                        (default: $TESLAPI_STATUS_FILE or
#                        /mutable/teslapi/update-status.json)
#   --method NAME        recorded in the status file (github|upload|manual)
#   --unit NAME          systemd unit name, recorded in the status file
#   --no-health-check    skip the post-install health check and auto-rollback
#                        (pre-1f behaviour)
#
# Flow: back up -> extract -> install.sh (restarts teslapi) -> poll
# /api/health for up to TESLAPI_HEALTH_TIMEOUT seconds. If install.sh fails or
# the service stays unhealthy: rollback from <backup_dir>, restart teslapi,
# poll health again.
#
# Exit codes:
#   0 = success (completed)
#   1 = failed before anything was installed (no rollback needed)
#   2 = failed and rolled back (service healthy on the old version)
#   3 = failed and the rollback did not bring the service back
#
# Environment overrides (tests only; production uses the defaults):
#   TESLAPI_HEALTH_URL       default http://127.0.0.1:8080/api/health
#   TESLAPI_HEALTH_TIMEOUT   seconds, default 30
#   TESLAPI_HEALTH_INTERVAL  seconds, default 1
#   TESLAPI_INSTALL_CMD      executable run as: CMD <install.sh>   (default: bash)
#   TESLAPI_ROLLBACK_CMD     executable run as: CMD <backup_dir>
#                            (default: bash rollback.sh next to this script)
#   TESLAPI_RESTART_CMD      executable run with no args
#                            (default: systemctl restart teslapi.service)
#   TESLAPI_VERSION_FILE     installed VERSION file (default /opt/teslapi/VERSION)
#   TESLAPI_UPDATE_TEST_MODE=1  skip the root check and rootfs remounts, and
#                            honour TESLAPI_EXTRACT_DIR
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EXTRACT_DIR="/tmp/teslapi-update-extract"

STATUS_FILE="${TESLAPI_STATUS_FILE:-/mutable/teslapi/update-status.json}"
METHOD="manual"
UNIT_NAME=""
HEALTH_CHECK=true
FROM_VERSION="unknown"
TO_VERSION="unknown"

HEALTH_URL="${TESLAPI_HEALTH_URL:-http://127.0.0.1:8080/api/health}"
HEALTH_TIMEOUT="${TESLAPI_HEALTH_TIMEOUT:-30}"
HEALTH_INTERVAL="${TESLAPI_HEALTH_INTERVAL:-1}"
INSTALL_CMD="${TESLAPI_INSTALL_CMD:-}"
ROLLBACK_CMD="${TESLAPI_ROLLBACK_CMD:-}"
RESTART_CMD="${TESLAPI_RESTART_CMD:-}"
VERSION_FILE="${TESLAPI_VERSION_FILE:-/opt/teslapi/VERSION}"
TEST_MODE="${TESLAPI_UPDATE_TEST_MODE:-0}"

RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m'

log()   { echo -e "${GREEN}[TeslaPi Update]${NC} $*"; }
warn()  { echo -e "${YELLOW}[TeslaPi Update]${NC} $*"; }
error() { echo -e "${RED}[TeslaPi Update]${NC} $*" >&2; }

usage() {
    error "Usage: update.sh [--status-file PATH] [--method NAME] [--unit NAME] [--no-health-check] <tarball_path> <backup_dir>"
    exit 1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --status-file)     [[ $# -ge 2 ]] || usage; STATUS_FILE="$2"; shift 2 ;;
        --method)          [[ $# -ge 2 ]] || usage; METHOD="$2"; shift 2 ;;
        --unit)            [[ $# -ge 2 ]] || usage; UNIT_NAME="$2"; shift 2 ;;
        --no-health-check) HEALTH_CHECK=false; shift ;;
        --)                shift; break ;;
        -*)                error "Unknown option: $1"; usage ;;
        *)                 break ;;
    esac
done

# --- Status file -----------------------------------------------------------

json_str() {
    local s="$1"
    s="$(printf '%s' "$s" | tr -d '\000-\037')"
    s="${s//\\/\\\\}"
    s="${s//\"/\\\"}"
    printf '"%s"' "$s"
}

# write_status <state> <stage> <message>
# state: running | completed | rolled_back | failed | rollback_failed
write_status() {
    local state="$1" stage="$2" message="$3"
    local dir tmp
    dir="$(dirname "$STATUS_FILE")"
    mkdir -p "$dir" 2>/dev/null || true
    tmp="$(mktemp "$dir/.update-status.XXXXXX" 2>/dev/null)" || {
        warn "Could not write status file $STATUS_FILE"
        return 0
    }
    {
        printf '{'
        printf '"state": %s, ' "$(json_str "$state")"
        printf '"stage": %s, ' "$(json_str "$stage")"
        printf '"message": %s, ' "$(json_str "$message")"
        printf '"from_version": %s, ' "$(json_str "$FROM_VERSION")"
        printf '"to_version": %s, ' "$(json_str "$TO_VERSION")"
        printf '"method": %s, ' "$(json_str "$METHOD")"
        printf '"unit": %s, ' "$(json_str "$UNIT_NAME")"
        printf '"timestamp": %s' "$(json_str "$(date -u +%Y-%m-%dT%H:%M:%SZ)")"
        printf '}\n'
    } > "$tmp"
    chmod 0644 "$tmp" 2>/dev/null || true
    mv -f "$tmp" "$STATUS_FILE" || warn "Could not move status file into place"
}

# early_fail <message>: refuse to start, and record why when the status file
# path itself is usable (the in-app updater waits on that file).
early_fail() {
    error "$1"
    case "$STATUS_FILE" in
        /*) write_status "failed" "" "Update refused: $1. Nothing was changed." ;;
    esac
    exit 1
}

[[ $# -eq 2 ]] || usage
TARBALL="$1"
BACKUP_DIR="$2"

# Values that end up in the status file or in rm -rf must be well-formed.
[[ "$METHOD" =~ ^[a-z]{1,16}$ ]] || early_fail "invalid --method"
[[ -z "$UNIT_NAME" || "$UNIT_NAME" =~ ^[A-Za-z0-9@._-]{1,128}$ ]] || early_fail "invalid --unit"
[[ "$HEALTH_TIMEOUT" =~ ^[0-9]{1,4}$ ]] || early_fail "invalid TESLAPI_HEALTH_TIMEOUT"
[[ "$HEALTH_INTERVAL" =~ ^[0-9]{1,3}$ ]] || early_fail "invalid TESLAPI_HEALTH_INTERVAL"

# BACKUP_DIR is wiped with rm -rf below: refuse anything that is not a plain
# absolute path at least two levels deep.
case "$BACKUP_DIR" in
    *//*|*/) early_fail "backup dir must not contain // or end in /" ;;
    /?*/?*) ;;
    *) early_fail "backup dir must be an absolute path below a top-level directory" ;;
esac
case "/$BACKUP_DIR/" in
    */../*|*/./*) early_fail "backup dir must not contain . or .. components" ;;
esac
case "$STATUS_FILE" in
    /*) ;;
    *) error "Status file must be an absolute path: $STATUS_FILE"; exit 1 ;;
esac

if [[ "$TEST_MODE" != "1" && $EUID -ne 0 ]]; then
    error "This script must be run as root"
    exit 1
fi
if [[ "$TEST_MODE" == "1" && -n "${TESLAPI_EXTRACT_DIR:-}" ]]; then
    EXTRACT_DIR="$TESLAPI_EXTRACT_DIR"
fi

if [[ -f "$VERSION_FILE" ]]; then
    FROM_VERSION="$(head -1 "$VERSION_FILE" 2>/dev/null || echo unknown)"
fi

# --- Rootfs handling ---------------------------------------------------------

ROOT_WAS_RO=false
# Match `ro` only as a standalone mount option, not the `ro` in `errors=remount-ro`
# (see install.sh) — the old pattern remounted a normal rw root read-only on exit.
if [[ "$TEST_MODE" != "1" ]] && mount | grep 'on / ' | grep -qE '\(ro[,)]|,ro[,)]'; then
    ROOT_WAS_RO=true
fi

remount_rw() {
    if $ROOT_WAS_RO; then
        mount -o remount,rw / || warn "Could not remount / read-write"
    fi
}

FINAL_WRITTEN=false

cleanup() {
    local exit_code=$?
    if ! $FINAL_WRITTEN; then
        # Unexpected exit (set -e or a signal) before a result was recorded.
        write_status "failed" "" "Update runner exited unexpectedly (exit $exit_code). Check journalctl${UNIT_NAME:+ -u $UNIT_NAME}."
    fi
    if $ROOT_WAS_RO; then
        log "Remounting root filesystem as read-only..."
        mount -o remount,ro / 2>/dev/null || true
    fi
    rm -rf "$EXTRACT_DIR" 2>/dev/null || true
    exit "$exit_code"
}
trap cleanup EXIT

finish() {
    # finish <exit_code> <state> <message>
    write_status "$2" "" "$3"
    FINAL_WRITTEN=true
    exit "$1"
}

# --- Health / restart / rollback --------------------------------------------

health_ok() {
    local deadline=$((SECONDS + HEALTH_TIMEOUT))
    while true; do
        if curl -fsS --max-time 3 -o /dev/null "$HEALTH_URL" 2>/dev/null; then
            return 0
        fi
        if (( SECONDS >= deadline )); then
            return 1
        fi
        sleep "$HEALTH_INTERVAL"
    done
}

restart_service() {
    if [[ -n "$RESTART_CMD" ]]; then
        "$RESTART_CMD"
    else
        systemctl restart teslapi.service
    fi
}

# Used only when rollback.sh is not next to this script (e.g. a stripped package).
inline_restore() {
    if [[ -d "$BACKUP_DIR/backend" ]]; then
        rm -rf /opt/teslapi/backend
        cp -a "$BACKUP_DIR/backend" /opt/teslapi/backend
    fi
    if [[ -d "$BACKUP_DIR/frontend" ]]; then
        rm -rf /var/www/teslapi/*
        cp -a "$BACKUP_DIR/frontend/"* /var/www/teslapi/
    fi
    if [[ -f "$BACKUP_DIR/VERSION" ]]; then
        cp -a "$BACKUP_DIR/VERSION" /opt/teslapi/VERSION
    fi
}

run_rollback() {
    if [[ -n "$ROLLBACK_CMD" ]]; then
        "$ROLLBACK_CMD" "$BACKUP_DIR"
    elif [[ -f "$SCRIPT_DIR/rollback.sh" ]]; then
        bash "$SCRIPT_DIR/rollback.sh" "$BACKUP_DIR"
    else
        warn "rollback.sh not found next to update.sh; restoring inline"
        inline_restore
    fi
}

# rollback_and_finish <reason>
rollback_and_finish() {
    local reason="$1"
    error "$reason — rolling back..."
    write_status "running" "rolling_back" "$reason. Rolling back..."
    remount_rw
    if ! run_rollback; then
        error "Rollback command failed"
        finish 3 "rollback_failed" "$reason. Rollback failed; the service may be down. Check journalctl -u teslapi."
    fi
    restart_service || warn "Restart after rollback returned non-zero"
    if health_ok; then
        error "Rolled back to $FROM_VERSION"
        finish 2 "rolled_back" "$reason. Rolled back to $FROM_VERSION."
    fi
    finish 3 "rollback_failed" "$reason. Rolled back, but the service did not become healthy within ${HEALTH_TIMEOUT}s."
}

write_status "running" "backing_up" "Backing up current installation..."

# --- Step 1: Backup current installation ---
remount_rw
log "Backing up current installation to $BACKUP_DIR..."
rm -rf "$BACKUP_DIR"
mkdir -p "$BACKUP_DIR"

if [[ -d /opt/teslapi/backend ]]; then
    cp -a /opt/teslapi/backend "$BACKUP_DIR/backend"
fi
if [[ -d /var/www/teslapi ]]; then
    cp -a /var/www/teslapi "$BACKUP_DIR/frontend"
fi
if [[ -f /opt/teslapi/VERSION ]]; then
    cp -a /opt/teslapi/VERSION "$BACKUP_DIR/VERSION"
fi
log "Backup complete"

# --- Step 2: Extract tarball ---
log "Extracting update from $TARBALL..."
rm -rf "$EXTRACT_DIR"
mkdir -p "$EXTRACT_DIR"
if ! tar xzf "$TARBALL" -C "$EXTRACT_DIR"; then
    error "Could not extract $TARBALL"
    finish 1 "failed" "Could not extract the update package. Nothing was changed."
fi

# Find install.sh — it may be inside a subdirectory like teslapi/
INSTALL_SH=""
for candidate in "$EXTRACT_DIR"/install.sh "$EXTRACT_DIR"/*/install.sh; do
    if [[ -f "$candidate" ]]; then
        INSTALL_SH="$candidate"
        break
    fi
done

if [[ -z "$INSTALL_SH" ]]; then
    error "install.sh not found in update package"
    finish 1 "failed" "install.sh not found in the update package. Nothing was changed."
fi

PKG_DIR="$(dirname "$INSTALL_SH")"
if [[ -f "$PKG_DIR/VERSION" ]]; then
    TO_VERSION="$(head -1 "$PKG_DIR/VERSION")"
fi
log "Found installer at: $INSTALL_SH (version $TO_VERSION)"

# --- Step 3: Remount rootfs read-write ---
remount_rw

# --- Step 4: Run the installer (it restarts teslapi.service) ---
write_status "running" "installing" "Installing $TO_VERSION..."
log "Running installer..."
cd "$PKG_DIR"
install_rc=0
if [[ -n "$INSTALL_CMD" ]]; then
    "$INSTALL_CMD" "$INSTALL_SH" || install_rc=$?
else
    bash "$INSTALL_SH" || install_rc=$?
fi

if [[ $install_rc -ne 0 ]]; then
    if ! $HEALTH_CHECK; then
        # Pre-1f behaviour: restore files, leave the service alone.
        error "Installer failed — attempting rollback..."
        remount_rw
        run_rollback || true
        error "Rolled back to previous version"
        finish 2 "rolled_back" "Installer failed (exit $install_rc). Rolled back to $FROM_VERSION."
    fi
    rollback_and_finish "Installer failed (exit $install_rc)"
fi

if ! $HEALTH_CHECK; then
    log "Update applied successfully (health check skipped)"
    finish 0 "completed" "Updated from $FROM_VERSION to $TO_VERSION (health check skipped)."
fi

# --- Step 5: Health check ---
write_status "running" "verifying" "Verifying health of $TO_VERSION..."
log "Waiting up to ${HEALTH_TIMEOUT}s for $HEALTH_URL..."
if health_ok; then
    log "Update applied successfully; backend is healthy"
    finish 0 "completed" "Updated from $FROM_VERSION to $TO_VERSION."
fi

rollback_and_finish "Version $TO_VERSION failed the health check after ${HEALTH_TIMEOUT}s"
