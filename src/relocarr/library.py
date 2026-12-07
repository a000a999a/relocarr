from __future__ import annotations

import asyncio
import logging
import re
import sqlite3
import time
from pathlib import Path

from .transfer.transcode import is_av1

logger = logging.getLogger(__name__)

MOVIE_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".m4v", ".wmv", ".ts", ".m2ts", ".webm"}

SCAN_INTERVAL_SECONDS = 600.0

# Bounds how many new/changed files get an AV1 codec probe (one ffprobe
# subprocess each) in a single scan cycle -- a cold cache against a large
# library could otherwise add tens of seconds to a scan already budgeted
# at SCAN_TIMEOUT_SECONDS over a slow network mount. A library larger than
# this catches up incrementally over a few 10-minute cycles instead; an
# unprobed file just doesn't count toward the AV1-opportunity total yet.
# This filter is deliberately AV1-specific, not "any non-HEVC codec" --
# see routes.py's /log/recode-bulk, which still accepts any non-HEVC
# source when reached via the regular size filters instead of this one.
MAX_AV1_PROBES_PER_SCAN = 20

# A real scan takes ~20s even over a slow network mount (measured). 60s gives
# generous headroom for "just slow" without leaving a wedged mount (ping
# works, I/O hangs in uninterruptible D-state -- a real, documented failure
# mode for this project's NAS) able to freeze the cache forever. Note this
# can't actually kill the underlying blocked thread -- Python can't cancel a
# blocked syscall -- it just stops *waiting* on it, so the loop keeps retrying
# on schedule instead of getting stuck. A wedge still leaks one stuck thread
# per retry until the mount recovers; this bounds the damage, it doesn't
# eliminate the underlying OS-level issue.
SCAN_TIMEOUT_SECONDS = 60.0

_TITLE_YEAR_PAREN_RE = re.compile(r"^(.*?)\s*\((\d{4})\)\s*$")
_TITLE_YEAR_DOT_RE = re.compile(r"^(.*?)\.(\d{4})$")


def parse_title_year(filename: str) -> tuple[str, int] | None:
    """Pulls "Title" and 1982 out of a filename, in either of two naming
    conventions confirmed against the real library: "Title (1982).mkv"
    (the older, pre-relocarr files) or "Title.1982.mkv" (what this
    instance's Radarr itself names a freshly grabbed/imported file --
    confirmed live, 2026-10-24: a Redownload-triggered file lands in this
    second format, so recognizing only the first missed every newly
    redownloaded file's own title/year, including for
    remove_larger_duplicates). Returns None for anything matching neither,
    rather than guessing.
    """
    stem = Path(filename).stem
    m = _TITLE_YEAR_PAREN_RE.match(stem)
    if m:
        return m.group(1).strip(), int(m.group(2))
    m = _TITLE_YEAR_DOT_RE.match(stem)
    if m:
        return m.group(1).strip(), int(m.group(2))
    return None


def remove_larger_duplicates(target_path: Path, keep_size_bytes: int) -> list[str]:
    """After a file lands successfully, remove any OTHER file in the same
    folder that parses to the same (title, year) and is larger than it --
    e.g. an old, oversized version that predates relocarr tracking this
    movie at all. The Redownload feature's "add" action has no job record
    of that old file's existence (Radarr never tracked it either), so
    there's nothing that would otherwise replace it automatically; left
    alone, a "smaller" redownload actually just adds a second, larger
    file next to the first one -- the opposite of the goal.

    Only ever removes something LARGER than what was just kept, and only
    a same-(title, year) sibling -- never touches anything else in the
    folder. Best-effort: one file failing to delete doesn't stop the rest.
    """
    parsed = parse_title_year(target_path.name)
    if parsed is None:
        return []

    removed: list[str] = []
    try:
        siblings = list(target_path.parent.iterdir())
    except OSError:
        return []

    for sibling in siblings:
        if sibling == target_path:
            continue
        if sibling.suffix.lower() not in MOVIE_EXTENSIONS:
            continue
        if parse_title_year(sibling.name) != parsed:
            continue
        try:
            if not sibling.is_file() or sibling.stat().st_size <= keep_size_bytes:
                continue
            sibling.unlink()
            removed.append(sibling.name)
        except OSError:
            logger.exception("could not remove duplicate %s", sibling)

    return removed


def find_duplicate_groups(files: list[dict]) -> list[list[dict]]:
    """Groups already-scanned files (scan_movie_files's cache) by parsed
    (title, year) -- the same grouping Plex's own "Duplicates" library
    filter uses -- and returns only groups with more than one file. Unlike
    remove_larger_duplicates (which only ever fires right after a brand
    new file lands, and only ever removes something strictly larger than
    it), this surfaces every duplicate already sitting in the library for
    a human to review and pick from manually -- there's no "obviously
    correct" file to keep here, just what a reviewer decides after
    actually looking (a smaller file isn't always the better one; a
    larger file isn't always worth keeping either). Each group's files
    are sorted largest first, so the one most likely worth deleting is
    the first thing a reviewer sees.

    Title is compared case-insensitively -- confirmed live, 2026-10-25,
    against a real library: "Silver Creek" and "Silver creek" are the
    exact same movie, just capitalized differently between two releases,
    and a case-sensitive match missed the pair entirely (same convention
    already used by arr/radarr.py's own by_title_year index). Year is
    still compared exactly -- unlike a capitalization slip, two different
    years is at least as likely to mean two different movies (a remake)
    as a mistagged release, so silently merging those would risk a false
    positive a reviewer could easily miss.
    """
    groups: dict[tuple[str, int], list[dict]] = {}
    for f in files:
        parsed = parse_title_year(f.get("name", ""))
        if parsed is None:
            continue
        title, year = parsed
        groups.setdefault((title.lower(), year), []).append(f)
    return [
        sorted(g, key=lambda f: f["size_bytes"], reverse=True) for g in groups.values() if len(g) > 1
    ]


def find_duplicate_groups_from_plex(files: list[dict], plex_groups: list[list[dict]]) -> list[list[dict]]:
    """Same output shape as find_duplicate_groups, but the grouping itself
    comes from Plex's own duplicate-matched library listing (plex.py's
    PlexClient.list_duplicate_groups, a real metadata match) instead of a
    (title, year) filename regex -- confirmed live, 2026-10-28, a
    filename-only match missed a real pre-2026 duplicate under an older
    naming convention entirely, whereas Plex's own match caught it. Each
    Plex group only carries a basename and a size (that's all Plex's API
    reports); this resolves those back to relocarr's own scanned files
    (with the full path and app_id this page's review/delete actions
    need), matched by basename for the same reason plex.py's
    build_quality_index is -- Plex and relocarr's own CIFS-mount scan
    report different absolute paths for the same file. A Plex group with
    a file relocarr's own scan didn't see (nothing currently reachable at
    that basename) is skipped rather than guessed at.
    """
    by_name: dict[str, dict] = {f["name"]: f for f in files}
    groups: list[list[dict]] = []
    for plex_group in plex_groups:
        matched = [by_name[f["name"]] for f in plex_group if f["name"] in by_name]
        if len(matched) > 1:
            groups.append(sorted(matched, key=lambda f: f["size_bytes"], reverse=True))
    return groups


def scan_movie_files(apps: list[sqlite3.Row]) -> tuple[list[dict], list[str]]:
    """Walk every configured Radarr target folder and return each movie
    file's name, owning app, and size, plus any target root that wasn't
    even reachable (e.g. the Shield powered off, or an autofs mount that
    never triggered) -- the System page's health badge surfaces that
    second part. A real filesystem read, not a query over job history --
    relocarr's job log only has entries for files it personally moved, a
    small fraction of a library that likely existed before relocarr did.
    """
    files: list[dict] = []
    unreachable_roots: list[str] = []
    seen_roots: set[str] = set()
    for app in apps:
        if app["kind"] != "radarr":
            continue
        target_root = app["target_root"]
        if not target_root or target_root in seen_roots:
            continue
        seen_roots.add(target_root)
        root = Path(target_root)
        if not root.is_dir():
            unreachable_roots.append(target_root)
            continue
        for path in root.rglob("*"):
            if path.suffix.lower() not in MOVIE_EXTENSIONS:
                continue
            try:
                if not path.is_file():
                    continue
                st = path.stat()
            except OSError:
                continue
            files.append(
                {
                    "name": path.name,
                    "path": str(path),
                    "app_id": app["id"],
                    "app_name": app["name"],
                    "size_bytes": st.st_size,
                    # st_mtime, not a true birth time -- Linux's plain
                    # os.stat() has no birth-time field (unlike macOS/BSD's
                    # st_birthtime). For a file relocarr or Radarr writes
                    # once and never modifies again, "last written" and
                    # "first appeared" are the same moment in practice.
                    "mtime": st.st_mtime,
                }
            )
    return files, unreachable_roots


def _annotate_av1(files: list[dict], av1_cache: dict[str, tuple[float, int, bool]]) -> None:
    """Mutates each file dict in place with `is_av1`, reusing a cached
    result keyed by (mtime, size) whenever a file hasn't changed since it
    was last probed -- a codec never changes for a file relocarr/Radarr
    writes once and never touches again, so there's no reason to spend a
    fresh ffprobe subprocess call on it every single scan cycle. Caps new
    probes at MAX_AV1_PROBES_PER_SCAN per call; anything left over this
    cycle just keeps whatever was last known (or no `is_av1` key at all,
    for a genuinely never-probed file) and catches up next cycle.

    Deliberately AV1-specific, not "any non-HEVC codec" -- this filter
    exists to find the real playback-device decode gap (AV1-coded files a
    hardware-constrained device can't play), which doesn't generalize to
    every other non-HEVC codec. A non-AV1 recode candidate is still fully
    supported, just found via the regular size filters instead of this one
    -- /log/recode-bulk's own is_recode_eligible() check (any non-HEVC
    codec) is what actually gates the recode action, independent of
    whichever filter got you to that file.

    New-probe candidates are spent largest-file-first (`size_bytes` is
    already known for free from scan_movie_files's own stat() calls, no
    extra cost to sort by it) -- a cold cache against a large library would
    otherwise burn its capped probe budget in whatever arbitrary order the
    directory walk produced, which could spend several cycles confirming
    eligibility on small files barely worth recoding before ever reaching
    the large ones recoding is actually for. Doesn't reorder `files` itself,
    only the order new probes are spent in -- callers still see the
    original scan order.
    """
    probed = 0
    for f in sorted(files, key=lambda f: f["size_bytes"], reverse=True):
        path = f["path"]
        cached = av1_cache.get(path)
        if cached is not None and cached[0] == f["mtime"] and cached[1] == f["size_bytes"]:
            f["is_av1"] = cached[2]
            continue
        if probed >= MAX_AV1_PROBES_PER_SCAN:
            if cached is not None:
                f["is_av1"] = cached[2]
            continue
        result = is_av1(Path(path))
        av1_cache[path] = (f["mtime"], f["size_bytes"], result)
        f["is_av1"] = result
        probed += 1


class MovieLibraryCache:
    """A real scan over a network-mounted library can take tens of seconds
    (one stat() round trip per file) -- far too slow to run inline in a web
    request. A slow background loop refreshes this instead; the Log page
    reads whatever's here and shows "scanning..." before the first scan
    completes.
    """

    def __init__(self) -> None:
        self.files: list[dict] = []
        self.scanned_at: float | None = None
        self.unreachable_roots: list[str] = []
        self.last_timeout_at: float | None = None
        # path -> (mtime, size_bytes, is_av1) at last probe -- see
        # _annotate_av1. Persists across scans (reset only on process
        # restart) so an unchanged file is never re-probed.
        self.av1_by_path: dict[str, tuple[float, int, bool]] = {}


cache = MovieLibraryCache()


def _scan_and_annotate(
    apps: list[sqlite3.Row], av1_cache: dict[str, tuple[float, int, bool]], *, probe_av1: bool
) -> tuple[list[dict], list[str]]:
    files, unreachable_roots = scan_movie_files(apps)
    if probe_av1:
        _annotate_av1(files, av1_cache)
    return files, unreachable_roots


async def run_library_scan_forever(
    db_path: Path, cache: MovieLibraryCache, stop_event: asyncio.Event
) -> None:
    from .db import session

    while not stop_event.is_set():
        try:
            with session(db_path) as conn:
                apps = conn.execute("SELECT * FROM apps").fetchall()
                transcode_row = conn.execute(
                    "SELECT value FROM settings WHERE key = 'transcode_av1'"
                ).fetchone()
            probe_av1 = bool(transcode_row and transcode_row["value"] == "true")
            try:
                files, unreachable_roots = await asyncio.wait_for(
                    asyncio.to_thread(_scan_and_annotate, apps, cache.av1_by_path, probe_av1=probe_av1),
                    timeout=SCAN_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                logger.warning(
                    "movie library scan timed out after %ss -- possible wedged mount; "
                    "keeping the last good snapshot and retrying next cycle",
                    SCAN_TIMEOUT_SECONDS,
                )
                cache.last_timeout_at = time.time()
            else:
                cache.files = files
                cache.unreachable_roots = unreachable_roots
                cache.scanned_at = time.time()
        except Exception:  # noqa: BLE001 -- a failed scan must not kill the loop
            logger.exception("movie library scan failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=SCAN_INTERVAL_SECONDS)
        except TimeoutError:
            pass
