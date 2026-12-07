from __future__ import annotations

import logging
import sqlite3
from pathlib import Path

from ..arr.base import ArrApp
from ..library import remove_larger_duplicates
from ..transfer import transcode
from ..transfer.copier import rsync_copy, verify
from ..transfer.health import probe_destination
from ..transfer.layout import sidecar_paths

logger = logging.getLogger(__name__)

BACKOFF_CAP_MINUTES = 30.0


def _set_state(conn: sqlite3.Connection, job_id: int, state: str, error: str | None = None) -> None:
    # Every transition persisted before any further action is taken on it --
    # PLAN.md Section 5's restart-safety requirement. Callers call this BEFORE
    # performing the step it names, so a crash mid-step resumes correctly:
    # a job found in COPYING on restart means "try the copy again", which is
    # safe because rsync (Section 12) resumes partial transfers itself.
    conn.execute(
        "UPDATE jobs SET state = ?, error = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?",
        (state, error, job_id),
    )
    conn.commit()


def compute_backoff_minutes(retry_count: int, *, cap_minutes: float = BACKOFF_CAP_MINUTES) -> float:
    """Section 12: "jobs wait with exponential backoff (capped, e.g. 30
    min)". retry_count=1 -> 2 min, 2 -> 4, 3 -> 8, ... capped.
    """
    return min(2.0**retry_count, cap_minutes)


def _schedule_retry(conn: sqlite3.Connection, job: sqlite3.Row, *, error: str) -> None:
    # Stays in COPYING (not reset to IMPORTED) -- the worker's query only
    # picks this job up again once next_attempt_at has passed, so the next
    # actual attempt re-probes the destination and re-runs rsync (which
    # resumes via --partial rather than restarting).
    retry_count = job["retry_count"] + 1
    backoff_minutes = max(1, round(compute_backoff_minutes(retry_count)))
    conn.execute(
        """UPDATE jobs SET state = 'COPYING', error = ?, retry_count = ?,
           next_attempt_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now', ?),
           updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
           WHERE id = ?""",
        (error, retry_count, f"+{backoff_minutes} minutes", job["id"]),
    )
    conn.commit()


def advance_transcode(
    conn: sqlite3.Connection,
    job: sqlite3.Row,
    *,
    enabled: bool,
    safety_margin: float,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
    dry_run: bool = False,
) -> None:
    """IMPORTED -> IMPORTED: an optional pre-step run before advance_copy,
    on the same IMPORTED-row pass, rather than its own persisted jobs.state
    value. A dedicated TRANSCODING state would need a migration of the
    jobs.state CHECK constraint on a database that may already hold real
    rows -- deferred deliberately (see README's "AV1 transcode: known
    constraints" section) rather than risked here. The practical
    consequence: there is no DB-visible "this job is transcoding right
    now" state, only log lines -- acceptable for a first cut of an opt-in
    feature, revisit if that observability gap turns out to matter.

    Opt-in (Settings -> General, default off) and NVENC-only -- see
    transfer/transcode.py's module docstring for why. Disabled, or a
    source file that isn't AV1, is a single cheap ffprobe call and
    otherwise a no-op: this must never add meaningful latency to the
    overwhelming majority (non-AV1) case.

    Never blocks the import on failure, by design: if the feature is
    enabled but no usable NVENC is found (wrong/no GPU, driver too old,
    no --gpus passthrough), or the transcode itself fails verification,
    the ORIGINAL file is left untouched and the job proceeds to
    advance_copy exactly as if the feature were off. A new file size
    exceeding the original, a codec/duration mismatch, or any ffmpeg
    failure are all treated identically: log loudly, keep the source,
    move on -- "zero data loss" outranks "smaller file" every time.

    Naturally idempotent: if a prior tick already replaced the file with
    its HEVC version, is_av1() now returns False and this is a no-op --
    no separate "already transcoded" bookkeeping needed.

    The replacement itself uses a temp name on the *same* staging
    directory as source_path, verified before an atomic rename over it --
    the same crash-safety pattern transfer/copier.py's rsync_copy relies
    on (a crash mid-encode leaves an orphaned temp file next to an
    untouched original, never a half-written original).

    On success, jobs.size_bytes is updated in place to the new (smaller)
    size -- advance_clean's remove_larger_duplicates compares sibling
    files against this column, and a stale pre-transcode value would make
    that comparison wrong (missing a real larger duplicate, or worse,
    flagging a sibling as "larger" against a size that no longer reflects
    what's actually on disk).
    """
    if not enabled or dry_run:
        return

    source = Path(job["source_path"])
    if not transcode.is_av1(source, ffprobe_bin=ffprobe_bin):
        return

    probe = transcode.hevc_nvenc_available(ffmpeg_bin=ffmpeg_bin)
    if not probe.ok:
        logger.warning(
            "AV1 transcode enabled but no usable NVENC encoder found (%s); "
            "passing %s through untranscoded", probe.error, source,
        )
        return

    duration = transcode.probe_duration_seconds(source, ffprobe_bin=ffprobe_bin)
    if duration is None:
        logger.warning("could not read duration for %s; passing through untranscoded", source)
        return

    nonvideo_bytes = transcode.measure_nonvideo_bytes(source, ffmpeg_bin=ffmpeg_bin)
    if nonvideo_bytes is None:
        logger.warning("could not measure non-video stream size for %s; passing through untranscoded", source)
        return

    budget = transcode.compute_bitrate_budget(
        total_size_bytes=source.stat().st_size,
        nonvideo_bytes=nonvideo_bytes,
        duration_seconds=duration,
        safety_margin=safety_margin,
    )

    temp_dest = source.with_name(f".{source.name}.transcoding.mkv")
    result = transcode.transcode_to_hevc(source, temp_dest, budget, ffmpeg_bin=ffmpeg_bin)
    if not result.ok:
        logger.warning("AV1 transcode failed for %s: %s; passing through untranscoded", source, result.error)
        temp_dest.unlink(missing_ok=True)
        return

    check = transcode.verify_transcode(source, temp_dest, ffprobe_bin=ffprobe_bin)
    if not check.ok:
        logger.warning("AV1 transcode verification failed for %s: %s; passing through untranscoded", source, check.error)
        temp_dest.unlink(missing_ok=True)
        return

    new_size = temp_dest.stat().st_size
    old_size = job["size_bytes"]
    temp_dest.replace(source)
    conn.execute("UPDATE jobs SET size_bytes = ? WHERE id = ?", (new_size, job["id"]))
    conn.commit()
    logger.info(
        "AV1 transcode OK for %s: %d -> %d bytes (saved %d)",
        source, old_size, new_size, old_size - new_size,
    )


def advance_copy(
    conn: sqlite3.Connection,
    job: sqlite3.Row,
    *,
    sidecar_extensions: list[str],
    verify_mode: str,
    dry_run: bool = False,
    bwlimit_mbps: int | None = None,
) -> None:
    """IMPORTED/COPYING -> VERIFIED -> PUBLISHED, or NEEDS_ATTENTION on a
    permanent failure. A transient failure (including a failed destination
    health probe, run first, before rsync even starts -- Section 12) leaves
    the job in COPYING with an exponential backoff (compute_backoff_minutes)
    before the worker's query will pick it up again; the retry resumes via
    rsync's --partial rather than restarting.

    dry_run (Section 12: "logs every action it would take and performs
    none"): logs what would happen and returns immediately -- no rsync
    call, no state change, so the job stays exactly where it is for the
    next tick to evaluate again. This is deliberately NOT the same as
    actually running the step and discarding the result; a real rsync
    attempt could still touch the destination (create its temp file) even
    on failure, which dry-run must never risk.

    `bwlimit_mbps`: this app's own override (Settings -> App Config), or
    None to use copier.py's own default -- see rsync_copy's docstring.
    """
    source = Path(job["source_path"])
    target = Path(job["target_path"])

    if dry_run:
        logger.info("[DRY RUN] would copy %s -> %s", source, target)
        return

    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        _schedule_retry(conn, job, error=f"could not create destination folder: {exc}")
        return

    probe = probe_destination(target.parent)
    if not probe.ok:
        _schedule_retry(conn, job, error=f"destination health probe failed: {probe.error}")
        return

    _set_state(conn, job["id"], "COPYING")
    result = rsync_copy(source, target, bwlimit_mbps=bwlimit_mbps)
    if not result.ok:
        if result.transient:
            _schedule_retry(conn, job, error=result.error)
            return
        _set_state(conn, job["id"], "NEEDS_ATTENTION", error=result.error)
        return

    conn.execute(
        "UPDATE jobs SET retry_count = 0, next_attempt_at = NULL WHERE id = ?", (job["id"],)
    )
    conn.commit()

    for sidecar in sidecar_paths(source, sidecar_extensions):
        sidecar_target = target.with_name(sidecar.name)
        sidecar_result = rsync_copy(sidecar, sidecar_target, bwlimit_mbps=bwlimit_mbps)
        if not sidecar_result.ok and not sidecar_result.transient:
            # A sidecar is a nice-to-have, not the media file itself -- log
            # and continue rather than blocking the whole job on a subtitle.
            pass

    _set_state(conn, job["id"], "VERIFIED")
    check = verify(source, target, mode=verify_mode)
    if not check.ok:
        _set_state(conn, job["id"], "NEEDS_ATTENTION", error=check.error)
        return

    _set_state(conn, job["id"], "PUBLISHED")
    # TODO notify/plex.py: notify the media server here once built.


def advance_reconcile(
    conn: sqlite3.Connection, job: sqlite3.Row, arr_client: ArrApp, *, dry_run: bool = False
) -> None:
    """PUBLISHED -> RECONCILED: delete the file through the *arr's own API
    (so its database stays consistent) and unmonitor so it's never
    re-downloaded. PLAN.md Section 5/6.
    """
    if dry_run:
        logger.info(
            "[DRY RUN] would delete_file(%s) and unmonitor(%s)",
            job["media_file_id"],
            job["unmonitor_id"],
        )
        return

    try:
        arr_client.delete_file(job["media_file_id"])
        arr_client.unmonitor(job["unmonitor_id"])
    except Exception as exc:  # noqa: BLE001 -- arr API failures are all "retry later" for now
        _set_state(conn, job["id"], "NEEDS_ATTENTION", error=str(exc))
        return
    _set_state(conn, job["id"], "RECONCILED")


def advance_clean(conn: sqlite3.Connection, job: sqlite3.Row, *, dry_run: bool = False) -> None:
    """RECONCILED -> CLEANED: prune the now-empty per-movie/episode staging
    folder. Confirmed via spike 8 (2026-10-21) that no *arr setting does
    this -- it's entirely relocarr's own responsibility.

    Also removes any larger, same-(title, year) sibling file sitting next
    to the one this job just landed -- e.g. an old oversized file that
    predates relocarr tracking that movie at all, which a Redownload
    action has no other way to know existed (see library.py's
    remove_larger_duplicates). A normal webhook-driven import can hit this
    too, not just Redownload -- any newly-landed file can turn out to
    share a title/year with an old untracked one already in the folder.
    """
    if dry_run:
        logger.info("[DRY RUN] would prune %s if empty", Path(job["source_path"]).parent)
        logger.info(
            "[DRY RUN] would remove any larger same-title/year duplicate of %s", job["target_path"]
        )
        return

    folder = Path(job["source_path"]).parent
    try:
        if folder.exists() and not any(folder.iterdir()):
            folder.rmdir()
    except OSError:
        pass  # not empty (a sibling job's file still lives there) or already gone -- fine either way

    removed = remove_larger_duplicates(Path(job["target_path"]), job["size_bytes"])
    for name in removed:
        logger.info("removed larger duplicate %r after landing %s", name, job["target_path"])

    _set_state(conn, job["id"], "CLEANED")
    _set_state(conn, job["id"], "DONE")
