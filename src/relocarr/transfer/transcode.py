from __future__ import annotations

import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

# AV1 -> HEVC via NVIDIA NVENC only, in this version. Known constraint, not
# an oversight -- see README's "AV1 transcode: known constraints" section
# for the AMD (VAAPI/AMF), Intel (QSV), and CPU-only backlog items this
# intentionally defers. hevc_nvenc_available() below is the runtime gate
# that makes shipping this safe on machines without a working NVIDIA GPU
# encoder: the feature flag alone is never trusted.
#
# SAFETY_MARGIN_DEFAULT is public (not module-private, unlike e.g.
# copier.py's _DEFAULT_BWLIMIT_MBPS) because jobs/scheduler.py's settings
# parser needs the same fallback value a bad/missing Settings -> General
# value should resolve to -- see its _transcode_safety_margin.
SAFETY_MARGIN_DEFAULT = 0.85
_MAXRATE_MULTIPLIER = 1.3
_BUFSIZE_MULTIPLIER = 2.0
_MIN_VIDEO_BPS = 100_000
_DURATION_TOLERANCE_SECONDS = 2.0


@dataclass
class ProbeResult:
    ok: bool
    error: str | None = None


@dataclass
class BitrateBudget:
    video_bps: int
    maxrate_bps: int
    bufsize_bps: int


@dataclass
class TranscodeResult:
    ok: bool
    error: str | None = None
    transient: bool = False


def parse_safety_margin(raw: str | None, *, default: float = SAFETY_MARGIN_DEFAULT) -> float:
    """Defensive parse of Settings -> General's safety-margin value, same
    pattern as scheduler.py's own settings parsers (e.g. _bwlimit_mbps):
    falls back to the module default rather than ever letting a bad/missing
    value reach compute_bitrate_budget, where an out-of-range value could
    produce a budget that violates the "output must not exceed source size"
    requirement this feature exists to satisfy.
    """
    try:
        value = float(raw)
        return value if 0.0 < value <= 1.0 else default
    except (TypeError, ValueError):
        return default


def is_av1(path: Path, *, ffprobe_bin: str = "ffprobe") -> bool:
    """True if the primary (index 0) video stream is AV1-coded. The only
    question this feature currently asks -- see README's known-constraints
    section re: source/target codec pair being fixed in this version."""
    proc = subprocess.run(
        [
            ffprobe_bin, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(path),
        ],
        capture_output=True, text=True,
    )
    return proc.returncode == 0 and proc.stdout.strip() == "av1"


def hevc_nvenc_available(*, ffmpeg_bin: str = "ffmpeg") -> ProbeResult:
    """Runtime capability probe -- never trust the feature flag alone.
    Settings -> App Config can have this enabled on a machine with no
    usable NVIDIA GPU encoder at all: no GPU, wrong/old driver, or no
    --gpus passthrough into the container. Actually attempts to open the
    encoder against a throwaway 1-frame clip rather than just grepping
    `ffmpeg -encoders`, since the encoder being *compiled in* doesn't mean
    the installed driver actually supports using it -- confirmed live,
    2026-12-06: ffmpeg distinguishes "encoder exists" from "driver's
    reported NVENC API version is new enough", and only the latter check
    fails on a GPU stuck on an old/frozen driver branch.
    """
    try:
        proc = subprocess.run(
            [
                ffmpeg_bin, "-hide_banner", "-nostdin", "-y", "-f", "lavfi", "-i",
                "color=c=black:s=64x64:d=0.1", "-c:v", "hevc_nvenc", "-f", "null", "-",
            ],
            capture_output=True, text=True, timeout=30,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        return ProbeResult(ok=False, error=str(exc))

    if proc.returncode == 0:
        return ProbeResult(ok=True)
    return ProbeResult(ok=False, error=proc.stderr.strip() or f"ffmpeg exit {proc.returncode}")


def probe_duration_seconds(path: Path, *, ffprobe_bin: str = "ffprobe") -> float | None:
    proc = subprocess.run(
        [ffprobe_bin, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True,
    )
    try:
        return float(proc.stdout.strip())
    except ValueError:
        return None


def measure_nonvideo_bytes(path: Path, *, ffmpeg_bin: str = "ffmpeg", timeout: float = 120.0) -> int | None:
    """Byte footprint of everything except the main (index 0) video stream
    -- audio, subtitles, and any secondary video stream such as embedded
    cover art -- measured by an actual stream-copy remux rather than
    guessed from stream counts.

    Confirmed necessary live, 2026-12-06: a flat per-audio-stream bitrate
    reserve badly underestimates subtitle-heavy releases. One file in a
    17-movie batch carried 41 subtitle tracks (mostly PGS bitmap subtitles,
    which carry real bitrate weight unlike plain SRT) that alone accounted
    for 37% of the total file size, 53% combined with audio. A reserve
    based only on audio-stream count left a video bitrate budget roughly
    5x too generous there, overshooting the "output must not exceed
    source size" requirement by up to 33% on 3 of 17 files in that batch.
    `-map -0:v:0` excludes only the main video stream by index, so a
    secondary video-type stream (cover art) is correctly included here --
    matching transcode_to_hevc's own `-c:v:0`-only override, which leaves
    any such stream untouched too.
    """
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir) / "nonvideo_measure.mkv"
        try:
            subprocess.run(
                [
                    ffmpeg_bin, "-hide_banner", "-nostdin", "-y", "-i", str(path),
                    "-map", "0", "-map", "-0:v:0", "-c", "copy", "-f", "matroska", str(tmp_path),
                ],
                capture_output=True, text=True, timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            return None
        if not tmp_path.exists():
            return None
        return tmp_path.stat().st_size


def compute_bitrate_budget(
    *,
    total_size_bytes: int,
    nonvideo_bytes: int,
    duration_seconds: float,
    safety_margin: float = SAFETY_MARGIN_DEFAULT,
) -> BitrateBudget:
    """Target video bitrate so the whole remuxed file -- re-encoded video
    plus the untouched audio/subtitle/cover-art streams -- stays at or
    under the original's total size, with `safety_margin` headroom against
    VBR drift. See measure_nonvideo_bytes's docstring for why the
    non-video footprint is measured directly rather than estimated.
    """
    video_bytes_budget = max(0, total_size_bytes - nonvideo_bytes) * safety_margin
    video_bps = max(_MIN_VIDEO_BPS, int(video_bytes_budget * 8 / duration_seconds))
    return BitrateBudget(
        video_bps=video_bps,
        maxrate_bps=int(video_bps * _MAXRATE_MULTIPLIER),
        bufsize_bps=int(video_bps * _BUFSIZE_MULTIPLIER),
    )


def transcode_to_hevc(
    source: Path,
    dest: Path,
    budget: BitrateBudget,
    *,
    ffmpeg_bin: str = "ffmpeg",
    timeout: float | None = None,
) -> TranscodeResult:
    """AV1 -> HEVC via NVENC, writing to `dest` directly -- caller's
    responsibility to use a temp name on the same filesystem as the real
    destination and only rename over it after verify_transcode passes
    (see jobs/machine.py's advance_transcode), same atomic-replace pattern
    transfer/copier.py's rsync_copy already relies on.

    `-c copy` by default, overriding only the first video stream
    (`-c:v:0`) to hevc_nvenc -- leaves audio, subtitles, and any secondary
    video stream (e.g. embedded cover art) untouched, rather than also
    re-encoding them, which a bare `-c:v hevc_nvenc` would do to every
    video-type stream.

    `-nostdin` is load-bearing, not decorative: confirmed live, 2026-12-06,
    that without it, a caller whose own stdin happens to be redirected
    from a file (e.g. a shell `while read ... done < somefile` loop) has
    that same file descriptor silently shared with ffmpeg's own
    interactive stdin-command reader -- corrupting the caller's read loop
    and risking ffmpeg misinterpreting stray bytes as a command, including
    quit, mid-encode.
    """
    try:
        proc = subprocess.run(
            [
                ffmpeg_bin, "-hide_banner", "-nostdin", "-y", "-i", str(source),
                "-map", "0", "-c", "copy", "-c:v:0", "hevc_nvenc",
                "-preset", "p7", "-tune", "hq", "-rc", "vbr",
                "-b:v", str(budget.video_bps),
                "-maxrate", str(budget.maxrate_bps),
                "-bufsize", str(budget.bufsize_bps),
                "-map_metadata", "0",
                str(dest),
            ],
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return TranscodeResult(ok=False, error=f"timed out after {exc.timeout}s", transient=True)

    if proc.returncode != 0:
        return TranscodeResult(ok=False, error=proc.stderr.strip() or f"ffmpeg exit {proc.returncode}")
    return TranscodeResult(ok=True)


def verify_transcode(
    source: Path,
    dest: Path,
    *,
    ffprobe_bin: str = "ffprobe",
    duration_tolerance_seconds: float = _DURATION_TOLERANCE_SECONDS,
) -> TranscodeResult:
    """Hard gate before a transcoded file is ever allowed to replace the
    original -- the whole trustworthiness of this feature rests on never
    failing open. Duration must match (within tolerance, for container
    rounding), the primary video stream must actually be hevc, and the
    output must not be larger than the source -- the non-negotiable
    constraint this feature exists to satisfy, not a tunable setting (see
    README's known-constraints section).
    """
    if not dest.exists():
        return TranscodeResult(ok=False, error="transcoded file missing")

    src_dur = probe_duration_seconds(source, ffprobe_bin=ffprobe_bin)
    out_dur = probe_duration_seconds(dest, ffprobe_bin=ffprobe_bin)
    if src_dur is None or out_dur is None:
        return TranscodeResult(ok=False, error="could not read duration")
    if abs(src_dur - out_dur) > duration_tolerance_seconds:
        return TranscodeResult(ok=False, error=f"duration mismatch: src={src_dur} out={out_dur}")

    codec_proc = subprocess.run(
        [
            ffprobe_bin, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(dest),
        ],
        capture_output=True, text=True,
    )
    out_codec = codec_proc.stdout.strip()
    if out_codec != "hevc":
        return TranscodeResult(ok=False, error=f"output codec is {out_codec!r}, not hevc")

    if dest.stat().st_size > source.stat().st_size:
        return TranscodeResult(ok=False, error="output size exceeds source size")

    return TranscodeResult(ok=True)
