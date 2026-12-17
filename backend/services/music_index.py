"""Music library FTS5 indexer — walks a mounted share and indexes into SQLite."""

import asyncio
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import aiosqlite

from backend.config import settings
from backend import database
from backend.services.share_browser import AUDIO_EXTENSIONS

logger = logging.getLogger(__name__)

# app_settings keys written by every index run.
SETTING_INDEX_COMPLETE = "music_index_complete"
SETTING_INDEX_LAST_COMPLETED = "music_index_last_completed_at"

# Max depth below the mount root (artist/album/disc).
MAX_WALK_DEPTH = 3


def _fresh_state() -> dict:
    return {
        "active": True,
        "total_files": 0,
        "indexed_files": 0,
        "started_at": time.time(),
        "completed_at": None,
        "error": None,
        "walked_artists": 0,
        "total_artists": 0,
        "skipped_artists": 0,
        "stat_errors": 0,
        "skipped_subdirs": 0,
        "complete": None,
    }


# Indexing state (module-level for status polling)
_indexing_state: dict = {**_fresh_state(), "active": False, "started_at": None}


def get_indexing_status() -> dict:
    """Return current indexing progress."""
    return dict(_indexing_state)


def try_claim_indexing() -> bool:
    """Synchronously reserve the indexing slot; returns False if already active.

    Indexing and syncing must not overlap: they contend for the source share and
    both write music_files.synced — a sync marking files synced=1 could otherwise
    clobber a concurrent re-index's synced=0 reset (data loss: a changed file hidden
    from "Sync New"). Callers claim this before starting index_library; start_sync
    refuses while it's held. Being synchronous (no await), the claim is atomic.
    """
    if _indexing_state.get("active"):
        return False
    _indexing_state["active"] = True
    return True


async def _set_setting(db: aiosqlite.Connection, key: str, value: str) -> None:
    """Upsert into app_settings on an open connection (honours a custom db_path)."""
    await db.execute(
        "INSERT INTO app_settings (key, value, updated_at) "
        "VALUES (?, ?, CURRENT_TIMESTAMP) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
        "updated_at = CURRENT_TIMESTAMP",
        (key, value),
    )


async def _record_incomplete(db_path: str) -> None:
    """Best-effort: mark the index incomplete after a failed run."""
    try:
        async with database.connect(db_path) as db:
            await _set_setting(db, SETTING_INDEX_COMPLETE, "false")
            await db.commit()
    except Exception as exc:  # the original failure matters more than this one
        logger.warning("Could not record music_index_complete=false: %s", exc)


def _list_artists(mountpoint: str) -> list[str]:
    """Top-level artist directory names, sorted. Raises RuntimeError if unreadable.

    An unreadable root must never look like an empty share: an empty result would
    let stale pruning wipe the whole index.
    """
    try:
        with os.scandir(mountpoint) as it:
            entries = list(it)
    except OSError as exc:
        raise RuntimeError(f"Music share root {mountpoint} is unreadable: {exc}") from exc

    # follow_symlinks=False: one broken or looping top-level symlink must not abort
    # the whole walk. The root itself was readable, so a per-entry failure is that
    # entry's problem, not the share's.
    names = []
    for e in entries:
        if e.name.startswith("."):
            continue
        try:
            if e.is_dir(follow_symlinks=False):
                names.append(e.name)
        except OSError as exc:
            logger.warning("Skipping unreadable top-level entry %r: %s", e.name, exc)
    return sorted(names, key=str.lower)


def _walk_artist(mountpoint: str, artist_name: str) -> tuple[list[dict], int, int]:
    """Walk one artist directory. Returns (files, stat_error_count, skipped_subdir_count).

    os.walk swallows listing errors by default, which would make a half-read
    artist look complete and let pruning delete the unread part, so errors are
    handled explicitly:

    - The artist directory itself can't be listed: raise OSError (artist skipped).
    - A subfolder fails with a permission error (EACCES/EPERM): log it, count it,
      and keep walking its siblings. One locked album on the share must not cost
      every other album by that artist. The caller still treats the run as
      incomplete and skips pruning.
    - A subfolder fails with any other OSError (ENOTCONN, ESTALE, EIO, ENOENT on a
      lost mount, ...): raise, so a dropped CIFS share stops the artist cleanly.

    Files whose stat() fails are left out rather than recorded as size 0 / mtime 0.
    """
    mount_path = Path(mountpoint)
    artist_path = os.path.join(mountpoint, artist_name)
    files: list[dict] = []
    stat_errors = 0
    skipped_subdirs = 0

    def on_walk_error(exc: OSError) -> None:
        nonlocal skipped_subdirs
        if exc.filename is not None and os.path.normpath(exc.filename) == os.path.normpath(artist_path):
            raise exc
        if isinstance(exc, PermissionError):  # EACCES / EPERM
            logger.warning("Skipping unreadable subfolder %s: %s", exc.filename, exc)
            skipped_subdirs += 1
            return
        raise exc

    for root, dirs, filenames in os.walk(artist_path, onerror=on_walk_error):
        dirs[:] = [d for d in dirs if not d.startswith(".")]

        rel_root = os.path.relpath(root, mountpoint)
        if rel_root.count(os.sep) > MAX_WALK_DEPTH:
            dirs.clear()
            continue

        for fname in filenames:
            if fname.startswith("."):
                continue
            if Path(fname).suffix.lower() not in AUDIO_EXTENSIONS:
                continue

            full = Path(root) / fname
            try:
                st = full.stat()
            except OSError as exc:
                logger.warning("stat failed for %s: %s", full, exc)
                stat_errors += 1
                continue

            parts = full.relative_to(mount_path).parts
            files.append({
                "path": "/" + "/".join(parts),
                "artist": parts[0] if len(parts) >= 2 else "Unknown",
                "album": parts[1] if len(parts) >= 3 else "",
                "filename": fname,
                "size_bytes": st.st_size,
                "modified_at": st.st_mtime,
            })

    return files, stat_errors, skipped_subdirs


async def index_library(mountpoint: str, db_path: str) -> dict:
    """Walk the mount and index artist/album/track into the database.

    Expected structure: /{Artist}/{Album}/{track.ext} or /{Artist}/{track.ext}

    The walk goes artist by artist (breadth-first over artists: os.walk's
    depth-first order over WAN CIFS never reached most of the library) and writes
    each artist's files to SQLite as it goes. Stale rows are pruned only after a
    walk that read every artist and every file; anything less leaves existing rows
    alone and records music_index_complete=false.

    Returns stats dict with counts.
    """
    global _indexing_state
    _indexing_state = _fresh_state()
    state = _indexing_state

    try:
        if settings.dev_mode:
            return await _index_mock(db_path)
        return await _index_share(mountpoint, db_path, state)
    except asyncio.CancelledError:
        state["error"] = "Indexing cancelled"
        state["complete"] = False
        raise
    except Exception as exc:
        logger.error("Indexing failed: %s", exc)
        state["error"] = str(exc)
        state["complete"] = False
        await _record_incomplete(db_path)
        raise
    finally:
        state["active"] = False


async def _index_share(mountpoint: str, db_path: str, state: dict) -> dict:
    logger.info("Starting library walk of %s", mountpoint)
    artists = await asyncio.to_thread(_list_artists, mountpoint)
    state["total_artists"] = len(artists)
    logger.info("Found %d top-level artist directories", len(artists))

    async with database.connect(db_path) as db:
        db.row_factory = aiosqlite.Row

        existing: dict[str, tuple] = {}
        async with db.execute("SELECT path, modified_at, size_bytes FROM music_files") as cursor:
            async for row in cursor:
                existing[row["path"]] = (row["modified_at"], row["size_bytes"])

        if not artists and existing:
            # An empty root with a populated index is far more likely a dead or
            # half-mounted share than a deleted library. Refuse to prune.
            raise RuntimeError(
                f"Music share root {mountpoint} has no artist directories but the index "
                f"has {len(existing)} tracks; refusing to treat the library as empty"
            )

        seen: set[str] = set()
        inserted = 0
        updated = 0

        # No write transaction may stay open across the _walk_artist await: that
        # await is WAN CIFS I/O lasting seconds to minutes, and an open transaction
        # holds SQLite's write lock the whole time, so every other writer (sync
        # marking files synced, settings) fails with "database is locked". Each
        # artist's writes are committed before the next walk starts.
        for idx, artist in enumerate(artists):
            pending = 0
            try:
                files, stat_errors, skipped_subdirs = await asyncio.to_thread(
                    _walk_artist, mountpoint, artist
                )
            except OSError as exc:
                logger.warning("Failed to walk artist '%s': %s", artist, exc)
                state["skipped_artists"] += 1
                files, stat_errors, skipped_subdirs = [], 0, 0
            else:
                state["walked_artists"] += 1
            state["stat_errors"] += stat_errors
            state["skipped_subdirs"] += skipped_subdirs

            for f in files:
                seen.add(f["path"])
                prev = existing.get(f["path"])
                if prev is None:
                    await db.execute(
                        """INSERT INTO music_files
                           (path, artist, album, filename, size_bytes, modified_at)
                           VALUES (?, ?, ?, ?, ?, ?)""",
                        (f["path"], f["artist"], f["album"],
                         f["filename"], f["size_bytes"], f["modified_at"]),
                    )
                    existing[f["path"]] = (f["modified_at"], f["size_bytes"])
                    inserted += 1
                    pending += 1
                elif prev[0] != f["modified_at"] or prev[1] != f["size_bytes"]:
                    # The file changed on the share — reset synced so "Sync New"
                    # (which selects synced=0) re-copies the updated version.
                    await db.execute(
                        """UPDATE music_files
                           SET artist=?, album=?, filename=?, size_bytes=?, modified_at=?,
                               synced=0, indexed_at=CURRENT_TIMESTAMP
                           WHERE path=?""",
                        (f["artist"], f["album"], f["filename"],
                         f["size_bytes"], f["modified_at"], f["path"]),
                    )
                    existing[f["path"]] = (f["modified_at"], f["size_bytes"])
                    updated += 1
                    pending += 1

            state["total_files"] = len(seen)
            state["indexed_files"] = len(seen)

            if pending:
                await db.commit()

            if (idx + 1) % 50 == 0:
                logger.info(
                    "Indexed artist %d/%d: %s (%d files, %d skipped artists, "
                    "%d skipped subfolders, %d stat errors)",
                    idx + 1, len(artists), artist, len(seen),
                    state["skipped_artists"], state["skipped_subdirs"], state["stat_errors"],
                )

        await db.commit()

        problems = []
        unreadable = []
        if state["skipped_artists"]:
            unreadable.append(f"{state['skipped_artists']} artist folders")
        if state["skipped_subdirs"]:
            unreadable.append(f"{state['skipped_subdirs']} subfolders")
        if unreadable:
            problems.append(" and ".join(unreadable) + " could not be read")
        if state["stat_errors"]:
            problems.append(f"{state['stat_errors']} files could not be stat'ed")
        if state["walked_artists"] != state["total_artists"]:
            problems.append(
                f"walked {state['walked_artists']} of {state['total_artists']} artists"
            )
        try:
            still_there = await asyncio.to_thread(_list_artists, mountpoint)
            if artists and not still_there:
                problems.append("share root was empty after the walk (mount lost)")
        except RuntimeError as exc:
            problems.append(str(exc))
        if not seen and existing:
            problems.append("walk found no audio files")

        removed = 0
        if problems:
            complete = False
            error = "Index incomplete, stale entries kept: " + "; ".join(problems)
            logger.warning(error)
            await _set_setting(db, SETTING_INDEX_COMPLETE, "false")
        else:
            complete = True
            error = None
            stale = set(existing) - seen
            for path in stale:
                await db.execute("DELETE FROM music_files WHERE path = ?", (path,))
            removed = len(stale)
            if removed:
                logger.info("Removed %d stale entries", removed)
            await _set_setting(db, SETTING_INDEX_COMPLETE, "true")
            await _set_setting(
                db, SETTING_INDEX_LAST_COMPLETED, datetime.now(timezone.utc).isoformat()
            )
        await db.commit()

    stats = {
        "total_files": len(seen),
        "inserted": inserted,
        "updated": updated,
        "removed": removed,
        "complete": complete,
        "walked_artists": state["walked_artists"],
        "total_artists": state["total_artists"],
        "skipped_artists": state["skipped_artists"],
        "stat_errors": state["stat_errors"],
        "skipped_subdirs": state["skipped_subdirs"],
    }
    logger.info("Indexing finished: %s", stats)

    state["complete"] = complete
    state["error"] = error
    state["completed_at"] = time.time()
    state["total_files"] = len(seen)
    state["indexed_files"] = len(seen)
    return stats


async def _mark_mock_complete(db: aiosqlite.Connection) -> None:
    await _set_setting(db, SETTING_INDEX_COMPLETE, "true")
    await _set_setting(db, SETTING_INDEX_LAST_COMPLETED, datetime.now(timezone.utc).isoformat())
    await db.commit()
    _indexing_state["complete"] = True
    _indexing_state["error"] = None
    _indexing_state["completed_at"] = time.time()


async def _index_mock(db_path: str) -> dict:
    """Populate the database with mock music data (~50,000 tracks)."""
    import random

    genres = {
        "Rock": [
            "Radiohead", "Pink Floyd", "Led Zeppelin", "The Beatles", "David Bowie",
            "The Rolling Stones", "Fleetwood Mac", "Queen", "The Who", "Jimi Hendrix",
            "Nirvana", "Pearl Jam", "Soundgarden", "Alice in Chains", "R.E.M.",
            "U2", "Coldplay", "Muse", "Arctic Monkeys", "The Strokes",
            "The White Stripes", "The Black Keys", "Foo Fighters", "Weezer", "Green Day",
        ],
        "Jazz": [
            "Miles Davis", "John Coltrane", "Thelonious Monk", "Bill Evans", "Charles Mingus",
            "Duke Ellington", "Herbie Hancock", "Wayne Shorter", "Sonny Rollins", "Art Blakey",
            "Dave Brubeck", "Ornette Coleman", "Chet Baker", "Ella Fitzgerald", "Billie Holiday",
            "Nina Simone", "Oscar Peterson", "Keith Jarrett", "Pat Metheny", "Wynton Marsalis",
            "Brad Mehldau", "Kamasi Washington", "Robert Glasper", "Esperanza Spalding", "Snarky Puppy",
        ],
        "Electronic": [
            "Aphex Twin", "Boards of Canada", "Burial", "Four Tet", "Tycho",
            "Bonobo", "Caribou", "Jon Hopkins", "Floating Points", "Amon Tobin",
            "Autechre", "Squarepusher", "Plaid", "Clark", "Rival Consoles",
            "Kiasmos", "Nils Frahm", "Olafur Arnalds", "Max Cooper", "Bicep",
            "Ross From Friends", "DJ Shadow", "The Avalanches", "Massive Attack", "Portishead",
        ],
        "Folk": [
            "Bob Dylan", "Neil Young", "Joni Mitchell", "Nick Drake", "Leonard Cohen",
            "Townes Van Zandt", "Elliott Smith", "Sufjan Stevens", "Iron & Wine", "Bon Iver",
            "Fleet Foxes", "The Tallest Man on Earth", "Vashti Bunyan", "Bert Jansch", "John Fahey",
            "Gillian Welch", "Jason Isbell", "Sturgill Simpson", "Tyler Childers", "Billy Strings",
            "Phoebe Bridgers", "Big Thief", "Adrianne Lenker", "Angel Olsen", "Weyes Blood",
        ],
        "Classical": [
            "Glenn Gould", "Martha Argerich", "Yo-Yo Ma", "Itzhak Perlman", "Hilary Hahn",
            "Lang Lang", "Yuja Wang", "Daniel Barenboim", "Anne-Sophie Mutter", "Murray Perahia",
            "Krystian Zimerman", "Mitsuko Uchida", "Andras Schiff", "Daniil Trifonov", "Igor Levit",
            "Maxim Vengerov", "Janine Jansen", "Sol Gabetta", "Patricia Kopatchinskaja", "Khatia Buniatishvili",
            "Steven Isserlis", "Alisa Weilerstein", "Leonidas Kavakos", "Christian Tetzlaff", "Isabelle Faust",
        ],
        "R&B/Soul": [
            "Marvin Gaye", "Stevie Wonder", "Aretha Franklin", "Al Green", "Curtis Mayfield",
            "D'Angelo", "Erykah Badu", "Lauryn Hill", "Frank Ocean", "SZA",
            "Solange", "Anderson .Paak", "H.E.R.", "Daniel Caesar", "Jorja Smith",
            "Summer Walker", "Giveon", "Snoh Aalegra", "Ravyn Lenae", "Steve Lacy",
            "Thundercat", "Tom Misch", "Jordan Rakei", "Sampha", "James Blake",
        ],
        "Country": [
            "Johnny Cash", "Willie Nelson", "Waylon Jennings", "Merle Haggard", "George Jones",
            "Hank Williams", "Patsy Cline", "Dolly Parton", "Emmylou Harris", "Kris Kristofferson",
            "Chris Stapleton", "Colter Wall", "Charley Crockett", "Sierra Ferrell", "Zach Bryan",
            "Morgan Wallen", "Luke Combs", "Cody Jinks", "Turnpike Troubadours", "Midland",
            "Orville Peck", "Lainey Wilson", "Hailey Whitters", "Flatland Cavalry", "Caamp",
        ],
        "World": [
            "Fela Kuti", "Ali Farka Toure", "Tinariwen", "Khruangbin", "Mdou Moctar",
            "Bombino", "Ravi Shankar", "Anoushka Shankar", "Nusrat Fateh Ali Khan", "Youssou N'Dour",
            "Cesaria Evora", "Buena Vista Social Club", "Amadou & Mariam", "Salif Keita", "Oumou Sangare",
            "Mulatu Astatke", "Hailu Mergia", "Orchestra Baobab", "Konono No 1", "Staff Benda Bilili",
            "Goat", "Ebo Taylor", "Tony Allen", "Damon Albarn", "Rodrigo y Gabriela",
        ],
    }

    album_templates = [
        "Debut", "Untitled", "The Return", "Live at the Village Vanguard",
        "Sessions Vol. {n}", "Collected Works", "Midnight Hour", "Dawn",
        "The River", "Blue", "Gold", "Silver", "Black", "White",
        "First Light", "Shadows", "Reflections", "Horizons", "Echoes",
    ]

    track_templates = [
        "Intro", "Opening", "First Movement", "Second Movement",
        "Interlude", "Bridge", "Main Theme", "Variation {n}",
        "Closing", "Finale", "Coda", "Reprise", "Outro",
    ]

    extensions = [".flac", ".mp3", ".m4a", ".ogg"]

    total_tracks = 0
    all_files = []

    for genre, artists in genres.items():
        for artist in artists:
            n_albums = random.randint(3, 8)
            for a_idx in range(n_albums):
                album = random.choice(album_templates).replace("{n}", str(a_idx + 1))
                album = f"{album} ({2000 + random.randint(0, 24)})"
                n_tracks = random.randint(8, 16)
                for t_idx in range(1, n_tracks + 1):
                    ext = random.choice(extensions)
                    track_name = random.choice(track_templates).replace("{n}", str(t_idx))
                    filename = f"{t_idx:02d} {track_name}{ext}"
                    size = random.randint(15_000_000, 80_000_000)
                    all_files.append({
                        "path": f"/{artist}/{album}/{filename}",
                        "artist": artist,
                        "album": album,
                        "filename": filename,
                        "size_bytes": size,
                        "modified_at": 1700000000 + random.randint(0, 10000000),
                    })
                    total_tracks += 1

    _indexing_state["total_files"] = total_tracks
    logger.info("Dev mode: generating %d mock tracks", total_tracks)

    async with database.connect(db_path) as db:
        await db.execute("PRAGMA journal_mode=WAL")

        # Check if already populated
        async with db.execute("SELECT COUNT(*) FROM music_files") as cursor:
            row = await cursor.fetchone()
            if row and row[0] > 1000:
                await _mark_mock_complete(db)
                _indexing_state["indexed_files"] = row[0]
                return {"total_files": row[0], "inserted": 0, "updated": 0, "removed": 0, "skipped": True}

        # Clear and re-insert
        await db.execute("DELETE FROM music_files")
        await db.commit()

        batch_size = 500
        for i in range(0, len(all_files), batch_size):
            batch = all_files[i : i + batch_size]
            # OR IGNORE: randomly-generated mock album names can collide (same template
            # + year), producing duplicate paths — without this the whole dev re-index
            # crashes on a UNIQUE violation. Dropping the rare collision is fine here.
            await db.executemany(
                """INSERT OR IGNORE INTO music_files
                   (path, artist, album, filename, size_bytes, modified_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [(f["path"], f["artist"], f["album"],
                  f["filename"], f["size_bytes"], f["modified_at"]) for f in batch],
            )
            await db.commit()
            _indexing_state["indexed_files"] = min(i + batch_size, total_tracks)
            await asyncio.sleep(0.01)  # yield to event loop

        await _mark_mock_complete(db)

    return {
        "total_files": total_tracks,
        "inserted": total_tracks,
        "updated": 0,
        "removed": 0,
    }


async def search(db_path: str, query: str, limit: int = 50) -> list[dict]:
    """Full-text search returning matching tracks grouped by artist/album."""
    async with database.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode=WAL")

        # Escape FTS5 special characters and append wildcard
        safe_query = query.replace('"', '""')
        fts_query = f'"{safe_query}"*'

        rows = []
        async with db.execute(
            """SELECT m.id, m.path, m.artist, m.album, m.filename, m.size_bytes,
                      m.synced
               FROM music_library l
               JOIN music_files m ON l.rowid = m.id
               WHERE music_library MATCH ?
               ORDER BY rank
               LIMIT ?""",
            (fts_query, limit),
        ) as cursor:
            async for row in cursor:
                rows.append(dict(row))

    # Group by artist -> album
    grouped: dict[str, dict] = {}
    for row in rows:
        artist = row["artist"] or "Unknown"
        album = row["album"] or "Singles"
        key = f"{artist}||{album}"
        if key not in grouped:
            grouped[key] = {
                "artist": artist,
                "album": album,
                "tracks": [],
                "total_size": 0,
            }
        grouped[key]["tracks"].append({
            "id": row["id"],
            "path": row["path"],
            "filename": row["filename"],
            "size_bytes": row["size_bytes"],
            "synced": bool(row["synced"]),
        })
        grouped[key]["total_size"] += row["size_bytes"]

    return list(grouped.values())


async def get_artists(db_path: str, limit: int = 50, offset: int = 0, search_query: str = "") -> list[dict]:
    """Paginated artist list with track/album counts and total size."""
    async with database.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode=WAL")

        if search_query:
            safe = search_query.replace("%", "\\%").replace("_", "\\_")
            query = """
                SELECT artist,
                       COUNT(*) as track_count,
                       COUNT(DISTINCT album) as album_count,
                       SUM(size_bytes) as total_size
                FROM music_files
                WHERE artist LIKE ? ESCAPE '\\'
                GROUP BY artist
                ORDER BY artist COLLATE NOCASE
                LIMIT ? OFFSET ?
            """
            params = (f"%{safe}%", limit, offset)
        else:
            query = """
                SELECT artist,
                       COUNT(*) as track_count,
                       COUNT(DISTINCT album) as album_count,
                       SUM(size_bytes) as total_size
                FROM music_files
                GROUP BY artist
                ORDER BY artist COLLATE NOCASE
                LIMIT ? OFFSET ?
            """
            params = (limit, offset)

        artists = []
        async with db.execute(query, params) as cursor:
            async for row in cursor:
                artists.append(dict(row))

        # Get total count for pagination
        if search_query:
            safe = search_query.replace("%", "\\%").replace("_", "\\_")
            count_query = """
                SELECT COUNT(DISTINCT artist) as total
                FROM music_files
                WHERE artist LIKE ? ESCAPE '\\'
            """
            count_params = (f"%{safe}%",)
        else:
            count_query = "SELECT COUNT(DISTINCT artist) as total FROM music_files"
            count_params = ()

        async with db.execute(count_query, count_params) as cursor:
            row = await cursor.fetchone()
            total = row["total"] if row else 0

    return {"artists": artists, "total": total}


async def get_albums(db_path: str, artist: str) -> list[dict]:
    """Albums for a specific artist with track counts and size."""
    async with database.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode=WAL")

        albums = []
        async with db.execute(
            """SELECT album,
                      COUNT(*) as track_count,
                      SUM(size_bytes) as total_size
               FROM music_files
               WHERE artist = ?
               GROUP BY album
               ORDER BY album COLLATE NOCASE""",
            (artist,),
        ) as cursor:
            async for row in cursor:
                albums.append(dict(row))

    return albums


async def get_random(db_path: str, count: int = 20, item_type: str = "artist") -> list[dict]:
    """Return N random artists or albums from the index."""
    async with database.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode=WAL")

        if item_type == "album":
            rows = []
            async with db.execute(
                """SELECT artist, album,
                          COUNT(*) as track_count,
                          SUM(size_bytes) as total_size
                   FROM music_files
                   WHERE album != ''
                   GROUP BY artist, album
                   ORDER BY RANDOM()
                   LIMIT ?""",
                (count,),
            ) as cursor:
                async for row in cursor:
                    rows.append(dict(row))
            return rows
        else:
            # Default: random artists
            rows = []
            async with db.execute(
                """SELECT artist,
                          COUNT(*) as track_count,
                          COUNT(DISTINCT album) as album_count,
                          SUM(size_bytes) as total_size
                   FROM music_files
                   GROUP BY artist
                   ORDER BY RANDOM()
                   LIMIT ?""",
                (count,),
            ) as cursor:
                async for row in cursor:
                    rows.append(dict(row))
            return rows


async def get_recent(db_path: str, count: int = 50) -> list[dict]:
    """Return most recently modified items (grouped by artist/album)."""
    async with database.connect(db_path) as db:
        db.row_factory = aiosqlite.Row
        await db.execute("PRAGMA journal_mode=WAL")

        rows = []
        async with db.execute(
            """SELECT artist, album,
                      COUNT(*) as track_count,
                      SUM(size_bytes) as total_size,
                      MAX(modified_at) as latest_modified
               FROM music_files
               WHERE album != ''
               GROUP BY artist, album
               ORDER BY latest_modified DESC
               LIMIT ?""",
            (count,),
        ) as cursor:
            async for row in cursor:
                rows.append(dict(row))

    return rows


async def get_stats(db_path: str) -> dict:
    """Library statistics: counts, size, sync split and index freshness."""
    stats = {
        "total_artists": 0,
        "total_albums": 0,
        "total_tracks": 0,
        "total_size": 0,
        "synced_tracks": 0,
        "unsynced_tracks": 0,
        "last_indexed_at": None,
        "index_complete": None,
    }
    async with database.connect(db_path) as db:
        db.row_factory = aiosqlite.Row

        async with db.execute(
            """SELECT
                 COUNT(DISTINCT artist) as total_artists,
                 COUNT(DISTINCT album) as total_albums,
                 COUNT(*) as total_tracks,
                 COALESCE(SUM(size_bytes), 0) as total_size,
                 COALESCE(SUM(CASE WHEN synced THEN 1 ELSE 0 END), 0) as synced_tracks,
                 MAX(indexed_at) as max_indexed_at
               FROM music_files"""
        ) as cursor:
            row = await cursor.fetchone()
        max_indexed_at = None
        if row:
            for key in ("total_artists", "total_albums", "total_tracks", "total_size", "synced_tracks"):
                stats[key] = row[key]
            stats["unsynced_tracks"] = row["total_tracks"] - row["synced_tracks"]
            max_indexed_at = row["max_indexed_at"]

        app_settings: dict[str, str] = {}
        try:
            async with db.execute(
                "SELECT key, value FROM app_settings WHERE key IN (?, ?)",
                (SETTING_INDEX_COMPLETE, SETTING_INDEX_LAST_COMPLETED),
            ) as cursor:
                async for r in cursor:
                    app_settings[r["key"]] = r["value"]
        except aiosqlite.OperationalError:
            pass  # older DB without app_settings

    stats["last_indexed_at"] = app_settings.get(SETTING_INDEX_LAST_COMPLETED) or max_indexed_at
    flag = app_settings.get(SETTING_INDEX_COMPLETE)
    stats["index_complete"] = {"true": True, "false": False}.get(flag)
    return stats
