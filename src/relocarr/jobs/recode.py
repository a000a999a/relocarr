from __future__ import annotations

import asyncio
import logging
import sqlite3
from pathlib import Path

from ..db import session
from ..transfer import copier, transcode

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 5.0

# Last-resort circuit breaker only -- a legitimate job is minutes, not
# hours, even counting the two bwlimit-throttled stage-down/stage-up
# transfers either side of the encode itself (confirmed live, 2026-12-06:
# the GPU encode alone runs ~11x realtime on a V100). This exists purely
# so a job stuck behind a wedged/dropped NAS mount (the same class of
# failure this project's mount-watchdog and library.py's own
# SCAN_TIMEOUT_SECONDS already exist for) can't block every other queued
# file forever. Python can't actually cancel a blocked syscall -- same
# documented limitation as library.py's scan timeout -- so this only stops
# *waiting*; the underlying thread, if genuinely stuck, leaks until the
# mount recovers or the process restarts, it isn't killed.
RECODE_JOB_TIMEOUT_SECONDS = 4 * 60 * 60


def _finish(
    conn: sqlite3.Connection,
    job_id: int,
    status: str,
    *,
    error: str | None = None,
    new_size_bytes: int | None = None,
    new_path: str | None = None,
) -> None:
    conn.execute(
        """UPDATE recode_jobs SET status = ?, error = ?, new_size_bytes = ?, new_path = ?,
           finished_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now') WHERE id = ?""",
        (status, error, new_size_bytes, new_path, job_id),
    )
    conn.commit()


def _final_destination_for_kept_output(source: Path) -> Path | None:
    """Where a non-AV1 (CQ-mode) recode's output lands when the original is
    kept untouched instead of being replaced -- same stem as the source
    (so library.py's parse_title_year still groups it with the original as
    a reviewable duplicate on /log/duplicates), just a `.mkv` extension.

    A source that's already `.mkv` would collide with itself under that
    scheme, so it falls back to an explicitly-marked sibling name instead
    -- at the cost of not auto-grouping with the original on /log/
    duplicates (its differently-shaped stem no longer parses to the same
    (title, year)), since there's no filename that's both distinct and
    still matches parse_title_year's pattern. Returns None if even that
    fallback name is already taken (caller should fail the job rather than
    silently overwriting something unrelated).
    """
    candidate = source.with_suffix(".mkv")
    if candidate == source or candidate.exists():
        candidate = source.with_name(f"{source.stem} (GPU recode).mkv")
        if candidate.exists():
            return None
    return candidate


def resolve_staging_dir(db_path: Path, override: str | None) -> Path:
    """Where the GPU recode worker stages a file during encode.

    Settings -> General's `recode_staging_dir` overrides the default
    `{config_dir}/recode-staging` (i.e. alongside the database itself) --
    e.g. to point at a dedicated faster local disk instead. The override
    must still resolve to a path reachable inside this container (mounted
    as a volume) and on local disk, not a NAS mount, or the whole point of
    staging (see process_recode_job's docstring) is lost.
    """
    if override:
        return Path(override)
    return db_path.parent / "recode-staging"


def process_recode_job(
    conn: sqlite3.Connection,
    job: sqlite3.Row,
    *,
    safety_margin: float,
    staging_dir: Path,
    cq: int = transcode.DEFAULT_CQ,
    bwlimit_mbps: int | None = None,
    ffmpeg_bin: str = "ffmpeg",
    ffprobe_bin: str = "ffprobe",
) -> None:
    """Runs one user-selected library file (Library page "Recode checked
    files below (GPU)") through the GPU transcode pipeline in
    transfer/transcode.py.

    Unlike the old automatic on-import version this replaces, a failure
    here is recorded as FAILED, not silently passed through -- the file
    was deliberately picked by a human expecting a real outcome, not an
    import the pipeline must never block. verify_transcode (duration
    match, output codec is hevc, output not larger than the source) is the
    one gate deciding pass/fail either way -- "zero data loss" still
    outranks "smaller file" every time, it's just reported instead of
    hidden.

    Sizing strategy AND what happens to the original both depend on the
    source codec -- confirmed as the wanted behavior live, 2026-12-07: AV1
    keeps the nonvideo-byte-footprint bitrate budget (tuned around AV1's
    specific audio/subtitle footprint quirk -- see compute_bitrate_budget)
    and replaces the original in place on success, same as this feature's
    very first version. Any other non-HEVC codec uses CQ mode instead
    (that budget math doesn't generalize), and -- since CQ mode's quality
    target is a judgment call a human may want to sanity-check against the
    original before committing to it -- writes its output to a *new* `.mkv`
    file next to the source rather than replacing it; the original is
    left completely untouched either way, success or failure, and the pair
    shows up together on /log/duplicates for manual review/cleanup once
    satisfied with the result (see _final_destination_for_kept_output).

    Stages the source onto local disk (`staging_dir`) and encodes there,
    rather than reading/writing `source`'s NAS mount directly -- confirmed
    live, 2026-12-07: with no equivalent to the transfer pipeline's own
    rsync/bwlimit protection, a direct in-place encode reads and writes
    that same RAM-constrained SMB destination at full GPU/NAS speed for
    the whole encode, the exact unthrottled sustained-write pattern
    copier.py's `_DEFAULT_BWLIMIT_MBPS` was built to prevent elsewhere --
    and ties up NAS bandwidth for however long the encode takes, risking
    playback contention on whatever's streaming from the same NAS at the
    time. Reusing rsync_copy (same bwlimit_mbps as the import pipeline,
    Settings -> General) for both the stage-down and the stage-up bounds
    the NAS's exposure to two short, throttled transfers instead, with the
    GPU encode itself running entirely against local disk in between.
    """
    conn.execute("UPDATE recode_jobs SET status = 'RUNNING' WHERE id = ?", (job["id"],))
    conn.commit()

    source = Path(job["path"])
    if not source.is_file():
        _finish(conn, job["id"], "FAILED", error="file no longer exists")
        return

    codec = transcode.get_video_codec(source, ffprobe_bin=ffprobe_bin)
    if codec is None:
        _finish(conn, job["id"], "FAILED", error="could not determine video codec")
        return
    if codec == "hevc":
        _finish(conn, job["id"], "FAILED", error="already HEVC -- not eligible for recode")
        return

    probe = transcode.hevc_nvenc_available(ffmpeg_bin=ffmpeg_bin)
    if not probe.ok:
        _finish(conn, job["id"], "FAILED", error=f"no usable NVENC encoder: {probe.error}")
        return

    staging_dir.mkdir(parents=True, exist_ok=True)
    local_source = staging_dir / f"{job['id']}{source.suffix}"
    local_output = staging_dir / f"{job['id']}.recoded.mkv"
    try:
        stage_down = copier.rsync_copy(source, local_source, bwlimit_mbps=bwlimit_mbps)
        if not stage_down.ok:
            _finish(conn, job["id"], "FAILED", error=f"could not stage source locally: {stage_down.error}")
            return

        duration = transcode.probe_duration_seconds(local_source, ffprobe_bin=ffprobe_bin)
        if duration is None:
            _finish(conn, job["id"], "FAILED", error="could not read duration")
            return

        if codec == "av1":
            nonvideo_bytes = transcode.measure_nonvideo_bytes(local_source, ffmpeg_bin=ffmpeg_bin)
            if nonvideo_bytes is None:
                _finish(conn, job["id"], "FAILED", error="could not measure non-video stream size")
                return
            budget = transcode.compute_bitrate_budget(
                total_size_bytes=local_source.stat().st_size,
                nonvideo_bytes=nonvideo_bytes,
                duration_seconds=duration,
                safety_margin=safety_margin,
            )
            result = transcode.transcode_to_hevc(local_source, local_output, budget, ffmpeg_bin=ffmpeg_bin)
        else:
            maxrate_bps = transcode.compute_cq_maxrate_bps(
                total_size_bytes=local_source.stat().st_size, duration_seconds=duration
            )
            result = transcode.transcode_to_hevc(
                local_source, local_output, cq=cq, maxrate_bps=maxrate_bps, ffmpeg_bin=ffmpeg_bin
            )
        if not result.ok:
            _finish(conn, job["id"], "FAILED", error=result.error)
            return

        check = transcode.verify_transcode(local_source, local_output, ffprobe_bin=ffprobe_bin)
        if not check.ok:
            _finish(conn, job["id"], "FAILED", error=check.error)
            return

        new_size = local_output.stat().st_size
        if codec == "av1":
            final_dest = source
        else:
            final_dest = _final_destination_for_kept_output(source)
            if final_dest is None:
                _finish(conn, job["id"], "FAILED", error="a same-named recode output already exists")
                return

        stage_up = copier.rsync_copy(local_output, final_dest, bwlimit_mbps=bwlimit_mbps)
        if not stage_up.ok:
            _finish(
                conn, job["id"], "FAILED", error=f"could not transfer recode result back: {stage_up.error}"
            )
            return

        _finish(conn, job["id"], "DONE", new_size_bytes=new_size, new_path=str(final_dest))
        logger.info(
            "GPU recode OK for %s -> %s: %d -> %d bytes (saved %d)",
            source, final_dest, job["original_size_bytes"], new_size, job["original_size_bytes"] - new_size,
        )
    finally:
        local_source.unlink(missing_ok=True)
        local_output.unlink(missing_ok=True)


def _process_one_queued_job(db_path: Path) -> None:
    """Synchronous end to end -- runs entirely inside the worker thread
    asyncio.to_thread spawns for it (see run_recode_queue_forever), so a
    slow GPU encode, or a hung filesystem call against a dropped/wedged
    NAS mount, never blocks the event loop serving the web UI or any
    other background loop (scheduler ticks, library scan, etc. all
    already follow this same to_thread pattern -- this module originally
    didn't, a real bug caught before it ever ran against a real NAS
    outage: every recode would otherwise have frozen the whole app for
    its entire duration).
    """
    with session(db_path) as conn:
        settings_rows = dict(conn.execute("SELECT key, value FROM settings").fetchall())
        if settings_rows.get("transcode_av1") != "true":
            return
        job = conn.execute(
            "SELECT * FROM recode_jobs WHERE status = 'QUEUED' ORDER BY created_at LIMIT 1"
        ).fetchone()
        if job is None:
            return
        safety_margin = transcode.parse_safety_margin(settings_rows.get("transcode_safety_margin"))
        cq = transcode.parse_cq(settings_rows.get("recode_cq"))
        bwlimit_mbps = copier.parse_bwlimit_mbps(settings_rows.get("bwlimit_mbps"))
        process_recode_job(
            conn,
            job,
            safety_margin=safety_margin,
            cq=cq,
            staging_dir=resolve_staging_dir(db_path, settings_rows.get("recode_staging_dir")),
            bwlimit_mbps=bwlimit_mbps,
        )


async def run_recode_queue_forever(db_path: Path, stop_event: asyncio.Event) -> None:
    """One queued file at a time, never concurrently -- confirmed live,
    2026-12-06: NVENC is a fixed-function pipeline whose total throughput
    is shared across concurrent streams, not added to, so two encodes
    running at once summed to the same ~11x realtime one alone achieved.
    Queuing instead of parallelizing costs nothing in practice.

    Only pulls from the queue while Settings -> General's `transcode_av1`
    is enabled -- the checkbox gates whether this feature does anything at
    all; a QUEUED row submitted while it was on just waits, untouched,
    until it's turned back on, rather than being silently dropped or
    force-run against a GPU the user may have disabled this for.

    RECODE_JOB_TIMEOUT_SECONDS bounds how long this loop waits on a single
    job before moving on to the next queued one -- without it, one file
    stuck behind a wedged NAS mount would silently stall every other
    queued file behind it indefinitely.
    """
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(
                asyncio.to_thread(_process_one_queued_job, db_path),
                timeout=RECODE_JOB_TIMEOUT_SECONDS,
            )
        except TimeoutError:
            logger.warning(
                "a GPU recode job did not finish within %ss -- possible wedged mount; "
                "moving on to any other queued file. Its row stays RUNNING until the "
                "underlying encode or filesystem call eventually returns on its own, "
                "whenever that is, and records its real outcome then.",
                RECODE_JOB_TIMEOUT_SECONDS,
            )
        except Exception:  # noqa: BLE001 -- one failure must not kill the loop
            logger.exception("GPU recode queue processing failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=POLL_INTERVAL_SECONDS)
        except TimeoutError:
            pass
