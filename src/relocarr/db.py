import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS apps (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    kind                 TEXT NOT NULL CHECK (kind IN ('radarr', 'sonarr')),
    name                 TEXT NOT NULL,
    base_url             TEXT NOT NULL,
    api_key              TEXT NOT NULL,
    webhook_token        TEXT NOT NULL,   -- X-Relocarr-Token the *arr's webhook must send (Section 10)
    staging_root         TEXT NOT NULL,
    target_root          TEXT NOT NULL,
    layout_mode          TEXT NOT NULL DEFAULT 'flat' CHECK (layout_mode IN ('flat', 'preserve')),
    max_file_size_bytes  INTEGER,                   -- NULL/0 = unlimited; never hardcoded (2026-10-21)
    conflict_policy      TEXT NOT NULL DEFAULT 'skip' CHECK (conflict_policy IN ('skip', 'replace', 'keep_both')),
    min_redownload_reduction_pct INTEGER,  -- NULL = use RadarrApp's built-in default (5%);
                                            -- per-app override, never hardcoded (2026-10-28)
    created_at           TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS download_clients (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    app_id             INTEGER NOT NULL REFERENCES apps(id) ON DELETE CASCADE,
    kind               TEXT NOT NULL DEFAULT 'transmission',
    host               TEXT NOT NULL,
    port               INTEGER NOT NULL,
    username           TEXT,
    password            TEXT,
    stop_on_completion INTEGER NOT NULL DEFAULT 1,
    remove_after_copy  INTEGER NOT NULL DEFAULT 1
);

-- One row per (app, downloadId) the moment it's seen complete and stopped.
-- Recorded before any job exists -- see PLAN.md Section 5, state SEALED.
CREATE TABLE IF NOT EXISTS downloads (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    app_id      INTEGER NOT NULL REFERENCES apps(id) ON DELETE CASCADE,
    download_id TEXT NOT NULL,   -- torrent hash; compared case-insensitively (spike 4)
    sealed_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (app_id, download_id COLLATE NOCASE)
);

-- Every downloadId ever seen in an app's *arr queue, recorded on every poll
-- -- not just a snapshot of what's there right now. Observed race (2026-10-23):
-- Radarr can drop a torrent from its queue the moment it hits 100%, sometimes
-- faster than the next poll, so "currently in the queue" alone misses it and
-- it never gets sealed/stopped -- it just keeps seeding. Checking against
-- this accumulated set instead means a torrent, once seen even briefly,
-- stays recognized as "ours to manage" after it drops out of the live queue.
CREATE TABLE IF NOT EXISTS seen_downloads (
    app_id        INTEGER NOT NULL REFERENCES apps(id) ON DELETE CASCADE,
    download_id   TEXT NOT NULL,
    first_seen_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (app_id, download_id COLLATE NOCASE)
);

-- One row per imported media file. download_id is nullable: manual imports
-- and anything not driven by the tracked download queue have none (spike 2)
-- and skip the removal gate entirely.
CREATE TABLE IF NOT EXISTS jobs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    app_id        INTEGER NOT NULL REFERENCES apps(id) ON DELETE CASCADE,
    download_id   TEXT,
    media_file_id TEXT NOT NULL,      -- the *arr's movieFile/episodeFile id
    unmonitor_id  INTEGER NOT NULL,   -- movie id (Radarr) or episode id (Sonarr, Section 6)
    source_path   TEXT NOT NULL,      -- staging path
    target_path   TEXT NOT NULL,      -- computed destination path
    size_bytes    INTEGER NOT NULL,
    state         TEXT NOT NULL DEFAULT 'IMPORTED' CHECK (state IN (
                      'IMPORTED', 'COPYING', 'VERIFIED', 'PUBLISHED',
                      'RECONCILED', 'CLEANED', 'DONE', 'NEEDS_ATTENTION', 'SKIPPED'
                  )),
    error         TEXT,
    retry_count   INTEGER NOT NULL DEFAULT 0,  -- transient-failure count, drives backoff (Section 12)
    next_attempt_at TEXT,  -- NULL = attempt immediately; set on a transient failure
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    -- Duplicate webhooks (retries) are de-duplicated by (app, fileId) -- Section 12.
    -- A genuine future upgrade gets a new movieFile/episodeFile id from the *arr,
    -- so this never blocks a real re-import, only a retried delivery of the same one.
    UNIQUE (app_id, media_file_id)
);

CREATE INDEX IF NOT EXISTS idx_jobs_state ON jobs(state);
CREATE INDEX IF NOT EXISTS idx_jobs_download_id ON jobs(download_id COLLATE NOCASE);

-- One row per user-selected GPU recode (Library page "Recode checked files
-- below", see jobs/recode.py). Deliberately separate from `jobs` -- this
-- acts on a file already settled in its final target_root, picked by hand,
-- not an in-flight staging-to-target import, so the IMPORTED..DONE state
-- machine doesn't apply here at all.
CREATE TABLE IF NOT EXISTS recode_jobs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    app_id              INTEGER NOT NULL REFERENCES apps(id) ON DELETE CASCADE,
    path                TEXT NOT NULL,
    original_size_bytes INTEGER NOT NULL,
    new_size_bytes      INTEGER,
    -- Where the recoded file actually ended up. AV1 sources are replaced
    -- in place (new_path == path); any other source is written to a new
    -- sibling .mkv file instead, with `path`'s original file left
    -- completely untouched -- see jobs/recode.py's process_recode_job.
    new_path            TEXT,
    status              TEXT NOT NULL DEFAULT 'QUEUED' CHECK (status IN ('QUEUED', 'RUNNING', 'DONE', 'FAILED')),
    error               TEXT,
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    finished_at         TEXT
);

CREATE INDEX IF NOT EXISTS idx_recode_jobs_status ON recode_jobs(status);
"""

DEFAULT_SETTINGS = {
    "dry_run": "true",
    "poll_interval_seconds": "15",
    "sidecar_extensions": "srt",
    "verify_mode": "size",  # 'size' | 'checksum'
    "bwlimit_mbps": "10",  # rsync's own write-rate cap, MB/s -- root-caused live,
                            # 2026-10-28: a sustained large write can exhaust a
                            # resource-constrained destination's RAM and OOM-kill
                            # its SMB server; see copier.py's rsync_copy docstring.
                            # 10 is conservative -- raise it if the destination can
                            # take it, lower it if it can't; global, not per-app,
                            # since it protects whatever's actually receiving the
                            # writes, not the *arr app driving them.
    "plex_base_url": "",  # empty = not configured yet; see plex.py
    "plex_token": "",
    "transcode_av1": "false",  # opt-in, NVENC-only -- gates the Library page's
                                # recode-opportunity filter (any non-HEVC
                                # source, not just AV1 despite the key's
                                # name -- left as-is to avoid a settings
                                # migration) and its manual "Recode checked
                                # files below (GPU)" action (jobs/recode.py);
                                # never transcodes anything by itself. Off by
                                # default: most users have no GPU passthrough
                                # wired into Docker at all.
    "transcode_safety_margin": "0.85",  # headroom against VBR drift when
                                         # computing the AV1 path's video
                                         # bitrate budget -- see
                                         # transfer/transcode.py's
                                         # compute_bitrate_budget. Unused for
                                         # non-AV1 sources (CQ mode instead).
    "recode_cq": "28",  # constant-quality target for non-AV1 recode sources
                         # (lower = higher quality & larger output) -- see
                         # transfer/transcode.py's DEFAULT_CQ/parse_cq.
    "recode_staging_dir": "",  # optional override for where the GPU recode
                                # worker stages a file during encode (copied
                                # off the NAS, encoded locally, copied back --
                                # see jobs/recode.py's resolve_staging_dir).
                                # Empty = default to {config_dir}/recode-
                                # staging. Must be reachable inside this
                                # container and on local disk, not the NAS,
                                # or GPU recode loses its whole point.
}


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
    """`CREATE TABLE IF NOT EXISTS` is a no-op against a table that already
    exists -- it does nothing to add a column introduced after a real
    database (with real rows) is already running. `ALTER TABLE ADD COLUMN`
    only once, guarded by checking the column's actual presence first
    (re-running it unguarded raises "duplicate column name" on every
    subsequent start). A brand-new database already gets the column from
    SCHEMA's own CREATE TABLE above; this only ever does real work against
    an existing one that predates it.
    """
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")


def init_db(db_path: Path) -> None:
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        _ensure_column(conn, "apps", "min_redownload_reduction_pct", "min_redownload_reduction_pct INTEGER")
        _ensure_column(conn, "recode_jobs", "new_path", "new_path TEXT")
        for key, value in DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, value),
            )
        conn.commit()
    finally:
        conn.close()


@contextmanager
def session(db_path: Path):
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
