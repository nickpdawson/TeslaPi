# TeslaPi

A complete, modern replacement for [teslausb](https://github.com/marcone/teslausb) that turns a Raspberry Pi into a smart USB drive for your Tesla.

TeslaPi handles everything: USB drive provisioning, dashcam recording, automatic archiving to your NAS, music syncing from network shares, Home Assistant integration, and remote access via WireGuard. It installs on a standard Raspberry Pi OS image with no custom flashing required, and all configuration is done through a modern web UI that works on your phone, laptop, or the Tesla's built-in browser.

Inspired by marcone/teslausb's proven USB gadget approach, TeslaPi is built from the ground up with a Preact frontend and Python FastAPI backend. The production UI is about 88 KB gzipped (JS + CSS); CI fails the build above 200 KB.

## Screenshots

Both screenshots show the Music page and predate v0.4.0 (the "50 / 0 files" counter in the first one is a since-fixed bug).

| Music: sync in progress | Music: library search |
|-------------------------|-----------------------|
| ![Music sync in progress](Screenshots/Music.png) | ![Music library search](Screenshots/settings.png) |

## Features

### Navigation and access
- Header nav on every page: Dashboard, Dashcam, Music, Files, Network, Settings (44px targets)
- Optional login gate: set a password in **Settings → Security** and every page and API call needs a session. Off until a password is set.

### Dashboard
- Real-time status display with animated status ring (idle, archiving, syncing)
- Storage capacity bars for dashcam, music, and external drives with color-coded thresholds
- System health monitoring: CPU temperature, RAM usage, uptime, WiFi signal strength
- Latest dashcam events at a glance
- Archive and music sync status summaries

### Dashcam Viewer
- Multi-angle synchronized playback across all 6 Tesla cameras
- Six layout modes: 2x3 grid, 3x2 grid, front-focus, single camera, side-by-side, picture-in-picture
- Timeline with clip boundaries and sentry event markers
- Transport controls with variable speed (0.5x--2x) and fullscreen support
- Event browser with date grouping and type filters (Sentry, Saved, Recent)
- Archived clips stream from the NAS share with HTTP Range seeking
- Encrypted clips (newer Tesla firmware writes `TeslaCam/EncryptedClips/`) are archived and flagged in the viewer; the browser can't decode them, so the viewer offers the files for dashcam.tesla.com

### Dashcam archive and cam space
- Clips (plain and encrypted) are archived to a CIFS or NFS share when the car is parked at home
- Auto-purge, on by default: when the cam drive drops under 20% free, the oldest Saved/Sentry events are deleted until 30% is free. An event is deleted only when every file is recorded as archived and its NAS copy matches size, mtime and a SHA-256 of its first and last 64 KiB. RecentClips are never touched.
- The purge reads the NAS before taking the USB gadget down, runs fsck before writing, and re-presents the drive only after the image is unmounted and its loop devices detached. If any of that fails, the gadget stays down and a hold file stops anything else from re-enabling it.

### Music Sync
- Browse CIFS and NFS network shares directly from the web UI
- SQLite FTS5-powered search across 50,000+ tracks with sub-200ms response
- Virtual-scrolled artist/album tree with checkbox selection for selective sync
- Real-time sync progress with rsync, automatic USB gadget lifecycle management
- Sync queue with size estimates and cancellation support
- Fail-closed indexer: the share is walked one artist at a time and stale rows are pruned only after a complete walk of a live mount, so a dropped share or unreadable folder never wipes the index
- Automatic re-index when the index is empty, incomplete, or over 24 hours old (2-hour back-off after a failure)
- Auto-sync copies unsynced music after each archive check and resumes an interrupted sync on the next pass
- rsync runs in batches of 50 files; a batch that ends partial is settled file by file, so files deleted from the NAS no longer cause a retry loop
- The Music page shows partial, failed and interrupted syncs and incomplete indexes as they are, never as "Idle"
- The music share can have its own server and credentials (`MUSIC_SERVER`, `MUSIC_SHARE_NAME`, `MUSIC_SHARE_TYPE`, `MUSIC_USER`, `MUSIC_PASSWORD`, `MUSIC_DOMAIN`); otherwise it falls back to the archive server
- Optional format preference (`MUSIC_PREFER_AAC`, off by default): copy a FLAC only when the share has no M4A/AAC of the same track in the same folder

### File Manager
- Split-pane browser with tabs for Music, Light Show, and Boombox drives
- Lazy-loading directory tree with sortable file list and multi-select
- Drag-and-drop upload with progress tracking
- Inline audio playback and context menus
- Keyboard navigation support
- On phones the folder tree opens as a drawer; long-press and touch-cancel are handled

### Home Assistant Integration

**Recommended:** Install the [TeslaPi HACS Component](https://github.com/nickpdawson/TeslaPi_HACS) for full Home Assistant integration. It provides:
- 10 sensors (status, CPU temp, storage, WiFi signal, archive/sync timestamps, artist count)
- 6 binary sensors (online, gadget active, archive running, music syncing, server reachable, auto-sync)
- 3 buttons (Archive Now, Sync Music, Reboot)
- 2 switches (USB Gadget, Auto-Sync)
- Media browser for dashcam clips (browse and play from HA Media panel)
- Custom services with full parameter control
- Config flow with auto-discovery

Install via HACS or manually. See the [TeslaPi_HACS repository](https://github.com/nickpdawson/TeslaPi_HACS) for setup instructions.

The TeslaPi backend also supports direct REST API integration:
- Push 8 sensor entities to Home Assistant via REST API (status, storage, temperature, timestamps)
- Optional MQTT with auto-discovery
- Background state push every 30 seconds
- Event push on archive completion, sync completion, errors, and storage warnings

### Network and Connectivity
- Multi-WiFi management with priority ordering
- Hotspot failover for initial setup and mobile access
- WireGuard tunnel configuration for remote access to home network shares
- Network diagnostics and signal monitoring

### Notifications
- Unified dispatcher supporting Telegram, Discord, Slack, Matrix, email (SMTP), SNS, and Home Assistant
- Configurable event-to-channel routing matrix (8 event types)
- Per-channel test buttons and notification history

### Settings
- All configuration manageable through the web UI -- no manual `.conf` editing required
- General settings (hostname, timezone, WiFi), network shares, drive configuration, notification channels, Home Assistant setup, and system administration
- First-run wizard that detects existing `teslausb_setup_variables.conf` and pre-fills settings

### Design
- Dark mode by default with light mode toggle
- Responsive layout: single column on mobile, multi-column on desktop
- Tesla browser compatible (1200x600 viewport, no backdrop-filter, touch targets at least 44px on the main controls; see [Known limitations](#known-limitations))
- Skeleton loading states, toast notifications, smooth CSS transitions
- Progressive Web App support for mobile "Add to Home Screen"

## Architecture

```
                    +----------------------------------+
                    |         Nginx (port 80)          |
                    |  /  -> Preact SPA (static)       |
                    |  /api/* -> FastAPI (:8080)       |
                    |  /TeslaCam/* -> fancyindex        |
                    +--------------+-------------------+
                                   |
                    +--------------v-------------------+
                    |      FastAPI (uvicorn :8080)      |
                    |                                   |
                    |  Routers:                         |
                    |   /api/status    /api/files       |
                    |   /api/config    /api/music       |
                    |   /api/shares    /api/ha          |
                    |   /api/dashcam   /api/archive     |
                    |   /api/gadget    /api/system      |
                    |   /api/auto-sync /api/auth        |
                    |   /api/network   /api/setup       |
                    |   /api/updates   /api/diagnostics |
                    |   /api/notifications              |
                    |   /api/customization              |
                    |                                   |
                    |  Services:                        |
                    |   ScriptRunner -> bash scripts    |
                    |   ConfigManager -> .conf files    |
                    |   ShareBrowser -> mount/browse    |
                    |   MusicSync -> rsync selective    |
                    |   MusicIndex -> SQLite FTS5       |
                    |   DashcamArchive -> NAS copy      |
                    |   CamPurge -> verified delete     |
                    |   AutoSync -> archive/music loop  |
                    |   HAClient -> REST/MQTT           |
                    |   NotifyService -> unified        |
                    |   GadgetManager -> USB state      |
                    +-----------------------------------+
```

The frontend is a Preact SPA (TypeScript, Vite, Signals) that communicates with a Python FastAPI backend over REST and WebSocket. uvicorn listens on `127.0.0.1:8080` only; nginx is the sole network listener. The backend wraps teslausb's existing bash scripts via async subprocess calls, preserving all proven infrastructure. State is stored in SQLite with WAL mode on the Pi's writable `/mutable` partition.

On the Pi itself:
- The root filesystem is read-only (standard teslausb behavior)
- Frontend static files live at `/var/www/teslapi/`
- Backend and Python venv live at `/opt/teslapi/`
- Database and mutable state live at `/mutable/teslapi/`
- USB disk images live on the external drive at `/backingfiles/`

## Quick Start

### Prerequisites

- Raspberry Pi 4 Model B (2GB+ RAM recommended)
- MicroSD card (32GB+ recommended) with Raspberry Pi OS Lite (Bookworm, 64-bit)
- External USB drive (recommended for backing files, especially for large music libraries)
- Tesla vehicle with USB port
- On your dev machine: Node.js 22+, Python 3.11+

### Installation

#### Option 1: Deploy to an existing teslausb Pi

If you already have a working teslausb setup on a Pi connected to your network:

```bash
git clone https://github.com/nickpdawson/TeslaPi.git
cd TeslaPi
./deploy/deploy-to-pi.sh <pi-ip-or-hostname>
```

This builds the frontend, packages everything into a tarball, uploads it to the Pi, and runs the installer. The Pi's root filesystem is temporarily remounted read-write during installation, then returned to read-only. No data is lost.

#### Option 2: Fresh install on a new SD card

1. Flash Raspberry Pi OS Lite (64-bit, Bookworm) to an SD card using [Raspberry Pi Imager](https://www.raspberrypi.com/software/)

2. Follow the standard [teslausb setup](https://github.com/marcone/teslausb) instructions

3. Before running teslausb setup, replace the web UI script:
   ```bash
   # On the Pi, after cloning teslausb but before running setup:
   cp /path/to/TeslaPi/deploy/configure-web.sh /root/bin/configure-web.sh
   ```

4. Complete the teslausb setup, then deploy TeslaPi on top:
   ```bash
   ./deploy/deploy-to-pi.sh <pi-ip>
   ```

#### Option 3: Development setup

See the [Development](#development) section below.

### Updating

The installer is idempotent and your data on `/mutable/teslapi/` (database, config,
drives.json) persists across every update. Pick whichever path fits:

**Option A — In-app updater (easiest).** Open **Settings → System / Updates** in the
web UI. TeslaPi checks the GitHub releases API, shows the latest version and its
changelog, and applies it on request. The updater backs up the current install first
and has rollback built in, but it restarts `teslapi.service` from inside its own cgroup,
so a failed update may not roll back on its own until that is fixed (`#7`, see
[Known limitations](#known-limitations)). Check the first boot after an update.

**Option B — Deploy from a dev machine.** Builds from source and pushes over SSH:

```bash
git clone https://github.com/nickpdawson/TeslaPi.git   # or: git pull
cd TeslaPi
./deploy/deploy-to-pi.sh <pi-ip-or-hostname>
```

**Option C — Manual, on the Pi.** Download a release tarball and run the update helper
(it backs up, extracts, runs the installer, and rolls back on failure):

```bash
curl -L -o /tmp/teslapi.tar.gz \
  https://github.com/nickpdawson/TeslaPi/releases/latest/download/teslapi.tar.gz
sudo bash deploy/update.sh /tmp/teslapi.tar.gz /tmp/teslapi-backup
# or, if you don't have the repo on the Pi, extract and run install.sh directly:
#   cd /tmp && tar xzf teslapi.tar.gz && sudo bash teslapi/install.sh
```

Any path only restarts `teslapi.service` and `nginx`. The USB gadget is left untouched,
so an update never interrupts dashcam recording or disconnects the car's drives.
`install.sh` disables the legacy `teslausb.service` (upstream's `archiveloop`) because
TeslaPi archives clips itself. After updating, confirm the running version:

```bash
curl -s http://<pi-ip>/api/health   # {"status":"ok","version":"<installed version>",...}
```

## Configuration

All settings are manageable through the web UI at `http://<pi-ip>/settings`. Configuration sections include:

- **General** -- Hostname, timezone, WiFi networks
- **Network Shares** -- CIFS/NFS share configuration for archive and music sources, with connection testing, plus the music format preference (`MUSIC_PREFER_AAC`)
- **Drives** -- Backing file sizes, filesystem type, external drive (`DATA_DRIVE`) settings
- **Notifications** -- Channel setup (Telegram, Discord, email, etc.) with per-event routing
- **Home Assistant** -- URL, long-lived access token, MQTT settings, entity selection
- **System** -- Reboot, log viewer, diagnostics

The underlying `teslausb_setup_variables.conf` file is read and written by the backend, preserving its format for compatibility with the upstream teslausb scripts.

### Music format preference

If your library has both an M4A/AAC and a FLAC copy of the same tracks, set `MUSIC_PREFER_AAC=true` in the config (or turn on **Settings > Network Shares > Prefer M4A/AAC over FLAC**). A FLAC is then copied only when the source share has no `.m4a` or `.aac` file with the same base name in the same folder. The default is off, which copies every file.

The check looks at the source share, not the drive, and syncs never delete anything. FLACs copied before you turned the option on stay on the drive until you delete them in the File Manager. "Sync New" skips FLACs that have an M4A/AAC twin while the option is on. See `teslapi_api.md` for the API details.

## Development

### Frontend

```bash
cd frontend
npm install
npm run dev        # Start Vite dev server with hot reload
npm run build      # Production build to ../dist/frontend/
npm run preview    # Preview production build locally
```

The frontend is built with:
- **Preact** (10.x) -- React-compatible, 3KB gzipped
- **TypeScript** (6.x) with strict mode
- **Vite** (8.x) for bundling
- **Preact Signals** for reactive state management
- **preact-router** for client-side routing
- CSS custom properties for theming (no CSS-in-JS runtime)

### Backend

Run from the repository root (that is where `pyproject.toml` lives):

```bash
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
TESLAPI_DEV_MODE=true uvicorn backend.main:app --reload --host 127.0.0.1 --port 8080
```

The backend is built with:
- **FastAPI** with async endpoints
- **SQLite** with aiosqlite (WAL mode, FTS5 for music search)
- **Pydantic** v2 for validation and settings
- **httpx** for async HTTP (Home Assistant API)
- **websockets** for live log streaming

In development mode, the backend returns mock data so you can work on the UI without a Pi.

### Tests

```bash
PYTHONPATH=. pytest -q          # backend, from the repo root
cd frontend
npm run test
npx tsc --noEmit -p tsconfig.app.json
npm run build                   # output: ../dist/frontend
```

The backend suite runs against a temporary database and config per test. It includes contract tests: every frontend API path must match a backend route, `app.openapi()` must build, the response keys the UI reads must stay snake_case, and stylesheets must not use `backdrop-filter` or (outside the `dashcam.css` grid layouts) CSS `gap:`.

CI (`.github/workflows/ci.yml`) runs on pushes to `main` and on every pull request: backend tests on Python 3.11 and 3.12; frontend tests, typecheck, build and a 200 KB gzipped bundle limit on Node 22; and `bash -n` on every `deploy/*.sh`.

### Building for deployment

```bash
bash deploy/build.sh
```

This builds the frontend, packages the backend and frontend together into `dist/teslapi.tar.gz`, ready to deploy to a Pi.

## Known limitations

- First-run provisioning from a bare SD card (`setup-teslapi.sh`) is not validated on fresh hardware; the tested path is deploying onto a working teslausb Pi.
- The OTA updater restarts `teslapi.service` from inside its own cgroup, so a failed update may not roll back on its own. Check the first boot after an update.
- The web process runs as root; privilege separation is not done.
- Modal accessibility, contrast and dashcam timeline touch targets still need work.
- Encrypted dashcam clips can't be played in the browser.

Open work is tracked in GitLab (`shift-human/teslapi`).

## How It Works

TeslaPi builds on teslausb's USB gadget mode, which presents the Raspberry Pi as a USB mass storage device to the Tesla vehicle.

**The cycle:**

1. **Driving** -- The Pi is in USB gadget mode. The Tesla sees it as a USB drive and writes dashcam footage (TeslaCam) to the cam disk image. Music is available for playback from the music disk image.

2. **Parked at home** -- The Pi detects a known WiFi network and transitions out of gadget mode. It mounts the disk images locally and begins the archive loop:
   - Dashcam clips are archived to the configured network share (CIFS or NFS)
   - If music sync is configured, new tracks are rsynced from the music source share
   - Home Assistant sensors are updated, notifications are sent on completion

3. **Back to driving** -- When WiFi is lost (or on a schedule), the Pi unmounts, returns to gadget mode, and the Tesla can record and play music again.

TeslaPi adds a web dashboard accessible over WiFi during step 2, giving you visibility into the entire process and control over music sync, archive settings, and system configuration.

## Network Architecture

TeslaPi supports flexible network connectivity:

- **Home WiFi** -- Primary connection. When parked at home, the Pi connects to your WiFi network for archiving, music sync, and dashboard access.

- **Hotspot failover** -- Configure your phone as a fallback WiFi network. Useful for initial setup or accessing the dashboard away from home.

- **WireGuard tunnel** -- Optional VPN tunnel back to your home network. Enables remote access to the dashboard and network shares (e.g., music library on a NAS) even when connected via a mobile hotspot or a different WiFi network.

WiFi networks are prioritized in the configuration. The Pi attempts connections in order and falls back through the list. The WireGuard tunnel activates automatically when the Pi has network connectivity, providing a persistent path to home network resources.

## Contributing

Contributions are welcome. To get started:

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/my-feature`)
3. Make your changes and run the backend and frontend tests (see [Tests](#tests))
4. Test on a Pi if possible, or verify with mock data in dev mode
5. Submit a pull request

Please keep the following in mind:
- The frontend must remain Tesla browser compatible (Chromium-based, no backdrop-filter, no CSS gap, touch targets at least 44px)
- Total frontend bundle size should stay under 200KB gzipped
- All existing teslausb bash scripts and configuration format must be preserved
- Backend changes should include mock data fallbacks for development without a Pi

## License

MIT -- forked from [marcone/teslausb](https://github.com/marcone/teslausb)

## Acknowledgments

- [marcone/teslausb](https://github.com/marcone/teslausb) for the proven USB gadget infrastructure, archive loop, and years of community development
