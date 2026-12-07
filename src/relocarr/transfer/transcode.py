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

# CQ (constant-quality) mode: used for any non-AV1, non-HEVC source, where
# the AV1 path's nonvideo-byte-footprint budget math doesn't apply -- see
# PLAN.md Sec19. NVENC's own "-rc vbr -cq N" is the closest equivalent to
# libx264/libx265's CRF: a fixed visual-quality target, with the encoder
# choosing bitrate per scene rather than the caller computing one. 28 is a
# conservative middle value (lower = higher quality & larger output);
# Settings -> General's "Recode quality" field overrides it.
DEFAULT_CQ = 28
_CQ_MIN = 1
_CQ_MAX = 51
# A cap against the source's own average bitrate, not a sizing lever like
# BitrateBudget -- CQ mode's quality target does the real sizing work.
# This just stops a pathological high-complexity scene from pushing VBR
# toward a bitrate verify_transcode would reject anyway, without spending
# the whole encode's GPU time finding that out the hard way.
_CQ_MAXRATE_RATIO = 0.9
_CQ_BUFSIZE_MULTIPLIER = 1.5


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


def parse_cq(raw: str | None, *, default: int = DEFAULT_CQ) -> int:
    """Defensive parse of Settings -> General's CQ-mode quality value, same
    pattern as parse_safety_margin -- falls back to the module default
    rather than letting a bad/missing/out-of-range value reach ffmpeg's
    `-cq` argument.
    """
    try:
        value = int(float(raw))
        return value if _CQ_MIN <= value <= _CQ_MAX else default
    except (TypeError, ValueError):
        return default


def get_video_codec(path: Path, *, ffprobe_bin: str = "ffprobe") -> str | None:
    """The primary (index 0) video stream's codec name (e.g. "av1", "h264",
    "hevc"), or None if the probe fails or the stream can't be read."""
    proc = subprocess.run(
        [
            ffprobe_bin, "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(path),
        ],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip() or None


def is_av1(path: Path, *, ffprobe_bin: str = "ffprobe") -> bool:
    """True if the primary (index 0) video stream is AV1-coded. Distinct
    from the broader is_recode_eligible check below: AV1 sources keep using
    the nonvideo-byte-footprint bitrate budget (process_recode_job picks
    the sizing strategy based on this), everything else uses CQ mode.
    """
    return get_video_codec(path, ffprobe_bin=ffprobe_bin) == "av1"


def is_recode_eligible(path: Path, *, ffprobe_bin: str = "ffprobe") -> bool:
    """True if the primary video stream is coded with anything other than
    HEVC -- the Library page's GPU-recode opportunity filter and the
    /log/recode-bulk enqueue gate both use this. Recoding an already-HEVC
    file would be a second lossy pass for little to no size benefit, so
    it's excluded; an unreadable/unprobeable file is excluded too (nothing
    to safely queue).
    """
    codec = get_video_codec(path, ffprobe_bin=ffprobe_bin)
    return codec is not None and codec != "hevc"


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

    The test frame is 160x120, not smaller -- confirmed live, 2026-12-07:
    a 64x64 frame fails HEVC NVENC's minimum encode size ("Frame
    dimensions are less than the minimum supported value") on this V100,
    making every real recode job falsely report "no usable NVENC encoder"
    even with a working GPU. 128x128 was the smallest size tested that
    worked; 160x120 keeps margin above that boundary.
    """
    try:
        proc = subprocess.run(
            [
                ffmpeg_bin, "-hide_banner", "-nostdin", "-y", "-f", "lavfi", "-i",
                "color=c=black:s=160x120:d=0.1", "-c:v", "hevc_nvenc", "-f", "null", "-",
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


def compute_cq_maxrate_bps(
    *, total_size_bytes: int, duration_seconds: float, ratio: float = _CQ_MAXRATE_RATIO
) -> int:
    """CQ mode's maxrate cap: a fraction of the source's own average total
    bitrate (total size / duration), not a sizing lever -- see the
    _CQ_MAXRATE_RATIO comment above.
    """
    source_bps = total_size_bytes * 8 / duration_seconds
    return int(source_bps * ratio)


def transcode_to_hevc(
    source: Path,
    dest: Path,
    budget: BitrateBudget | None = None,
    *,
    cq: int | None = None,
    maxrate_bps: int | None = None,
    ffmpeg_bin: str = "ffmpeg",
    timeout: float | None = None,
) -> TranscodeResult:
    """-> HEVC via NVENC, writing to `dest` directly -- caller's
    responsibility to use a temp name on the same filesystem as the real
    destination and only rename over it after verify_transcode passes
    (see jobs/recode.py's process_recode_job), same atomic-replace pattern
    transfer/copier.py's rsync_copy already relies on.

    Two mutually exclusive sizing modes: pass `budget` (a BitrateBudget) for
    the AV1 path's fixed video bitrate; pass `cq` for CQ mode -- NVENC picks
    the bitrate per scene to hit a constant visual-quality target, with
    `maxrate_bps` (see compute_cq_maxrate_bps) as an optional safety cap, not
    the primary sizing lever. Exactly one of the two must be given.

    `-c copy` by default, overriding only the first video stream
    (`-c:v:0`) to hevc_nvenc -- leaves audio, subtitles, and any secondary
    video stream (e.g. embedded cover art) untouched, rather than also
    re-encoding them, which a bare `-c:v hevc_nvenc` would do to every
    video-type stream.

    Maps only video/audio/subtitle streams (`-map 0:v? -map 0:a? -map
    0:s?`), not a blanket `-map 0` -- confirmed live, 2026-12-07: some
    older .mp4 sources carry an extra non-av/sub "data" stream (e.g. a
    tx3g timed-text track filed as `bin_data`), which Matroska's muxer
    flatly refuses ("Only audio, video, and subtitles are supported for
    Matroska"), failing the whole job even though the actual video/audio
    content transcodes fine.

    `-nostdin` is load-bearing, not decorative: confirmed live, 2026-12-06,
    that without it, a caller whose own stdin happens to be redirected
    from a file (e.g. a shell `while read ... done < somefile` loop) has
    that same file descriptor silently shared with ffmpeg's own
    interactive stdin-command reader -- corrupting the caller's read loop
    and risking ffmpeg misinterpreting stray bytes as a command, including
    quit, mid-encode.
    """
    if budget is not None:
        rc_args = [
            "-rc", "vbr",
            "-b:v", str(budget.video_bps),
            "-maxrate", str(budget.maxrate_bps),
            "-bufsize", str(budget.bufsize_bps),
        ]
    else:
        rc_args = ["-rc", "vbr", "-cq", str(cq if cq is not None else DEFAULT_CQ)]
        if maxrate_bps is not None:
            rc_args += ["-maxrate", str(maxrate_bps), "-bufsize", str(int(maxrate_bps * _CQ_BUFSIZE_MULTIPLIER))]

    try:
        proc = subprocess.run(
            [
                ffmpeg_bin, "-hide_banner", "-nostdin", "-y", "-i", str(source),
                "-map", "0:v?", "-map", "0:a?", "-map", "0:s?", "-c", "copy", "-c:v:0", "hevc_nvenc",
                "-preset", "p7", "-tune", "hq", *rc_args,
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
