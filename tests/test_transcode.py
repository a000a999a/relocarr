from unittest.mock import patch

from relocarr.transfer.transcode import (
    DEFAULT_CQ,
    SAFETY_MARGIN_DEFAULT,
    BitrateBudget,
    compute_bitrate_budget,
    compute_cq_maxrate_bps,
    get_video_codec,
    hevc_nvenc_available,
    is_av1,
    is_recode_eligible,
    parse_cq,
    parse_safety_margin,
    transcode_to_hevc,
    verify_transcode,
)


def _completed(returncode=0, stdout="", stderr=""):
    result = type("Result", (), {})()
    result.returncode = returncode
    result.stdout = stdout
    result.stderr = stderr
    return result


def test_is_av1_true_for_av1_codec(tmp_path):
    with patch("subprocess.run", return_value=_completed(stdout="av1\n")) as mock_run:
        assert is_av1(tmp_path / "movie.mkv") is True
    args = mock_run.call_args[0][0]
    assert "-select_streams" in args and "v:0" in args


def test_is_av1_false_for_other_codecs(tmp_path):
    with patch("subprocess.run", return_value=_completed(stdout="hevc\n")):
        assert is_av1(tmp_path / "movie.mkv") is False


def test_is_av1_false_on_ffprobe_failure(tmp_path):
    with patch("subprocess.run", return_value=_completed(returncode=1)):
        assert is_av1(tmp_path / "movie.mkv") is False


def test_get_video_codec_returns_the_codec_name(tmp_path):
    with patch("subprocess.run", return_value=_completed(stdout="h264\n")):
        assert get_video_codec(tmp_path / "movie.mkv") == "h264"


def test_get_video_codec_returns_none_on_ffprobe_failure(tmp_path):
    with patch("subprocess.run", return_value=_completed(returncode=1)):
        assert get_video_codec(tmp_path / "movie.mkv") is None


def test_get_video_codec_returns_none_on_blank_output(tmp_path):
    with patch("subprocess.run", return_value=_completed(stdout="\n")):
        assert get_video_codec(tmp_path / "movie.mkv") is None


def test_is_recode_eligible_true_for_any_non_hevc_codec(tmp_path):
    for codec in ("av1", "h264", "vp9", "mpeg4"):
        with patch("subprocess.run", return_value=_completed(stdout=f"{codec}\n")):
            assert is_recode_eligible(tmp_path / "movie.mkv") is True


def test_is_recode_eligible_false_for_hevc(tmp_path):
    with patch("subprocess.run", return_value=_completed(stdout="hevc\n")):
        assert is_recode_eligible(tmp_path / "movie.mkv") is False


def test_is_recode_eligible_false_when_codec_cannot_be_determined(tmp_path):
    with patch("subprocess.run", return_value=_completed(returncode=1)):
        assert is_recode_eligible(tmp_path / "movie.mkv") is False


def test_hevc_nvenc_available_true_on_success(tmp_path):
    with patch("subprocess.run", return_value=_completed(returncode=0)):
        result = hevc_nvenc_available()
    assert result.ok


def test_hevc_nvenc_available_false_on_driver_version_mismatch():
    # Confirmed live, 2026-12-06, against a Tesla V100 on driver 580.196.07:
    # the encoder is compiled in, but the installed driver reports an older
    # NVENC API version than this ffmpeg build requires.
    error = (
        "Driver does not support the required nvenc API version. Required: 13.1 Found: 13.0\n"
        "The minimum required Nvidia driver for nvenc is 610.00 or newer"
    )
    with patch("subprocess.run", return_value=_completed(returncode=1, stderr=error)):
        result = hevc_nvenc_available()
    assert not result.ok
    assert "13.1" in result.error


def test_hevc_nvenc_available_false_when_ffmpeg_missing():
    with patch("subprocess.run", side_effect=FileNotFoundError("no such file")):
        result = hevc_nvenc_available()
    assert not result.ok


def test_compute_bitrate_budget_stays_under_total_size_with_margin():
    # Mirrors the real numbers from a subtitle-heavy-release fix,
    # 2026-12-06: 41 subtitle tracks made a flat audio-only reserve
    # wildly wrong (video_budget ~1.27 Mbps vs an actual original video
    # share of ~776 kbps). Measuring non-video bytes directly and budgeting
    # off the real total fixes this.
    budget = compute_bitrate_budget(
        total_size_bytes=1_571_960_271,
        nonvideo_bytes=832_045_958,
        duration_seconds=7627.12,
    )
    assert isinstance(budget, BitrateBudget)
    # video budget should be well below the naive (total/duration) bitrate
    naive_bps = 1_571_960_271 * 8 / 7627.12
    assert budget.video_bps < naive_bps
    assert budget.maxrate_bps > budget.video_bps
    assert budget.bufsize_bps > budget.maxrate_bps


def test_compute_bitrate_budget_never_goes_negative_or_below_floor():
    # nonvideo_bytes larger than total_size_bytes shouldn't happen in
    # practice, but must not produce a negative or zero bitrate.
    budget = compute_bitrate_budget(
        total_size_bytes=1000,
        nonvideo_bytes=2000,
        duration_seconds=60,
    )
    assert budget.video_bps >= 100_000


def test_transcode_to_hevc_builds_expected_ffmpeg_invocation(tmp_path):
    budget = BitrateBudget(video_bps=1_000_000, maxrate_bps=1_300_000, bufsize_bps=2_000_000)
    with patch("subprocess.run", return_value=_completed(returncode=0)) as mock_run:
        result = transcode_to_hevc(tmp_path / "in.mkv", tmp_path / "out.mkv", budget)
    assert result.ok
    args = mock_run.call_args[0][0]
    # -nostdin is load-bearing (2026-12-06 stdin-corruption incident), not
    # decorative -- confirmed by a dedicated assertion rather than relying
    # on the full args list staying in this exact order forever.
    assert "-nostdin" in args
    # overrides only the first video stream -- never touches other
    # video-type streams (e.g. embedded cover art) via -c:v alone.
    assert "-c" in args and "copy" in args
    assert "-c:v:0" in args and "hevc_nvenc" in args
    assert "-b:v" in args and str(budget.video_bps) in args
    # maps only video/audio/subtitle streams, not a blanket -map 0 -- a
    # stray non-av/sub "data" stream (e.g. tx3g timed text) would
    # otherwise crash Matroska's muxer outright.
    assert args.count("-map") == 3
    assert "0:v?" in args and "0:a?" in args and "0:s?" in args


def test_transcode_to_hevc_cq_mode_builds_expected_ffmpeg_invocation(tmp_path):
    with patch("subprocess.run", return_value=_completed(returncode=0)) as mock_run:
        result = transcode_to_hevc(tmp_path / "in.mkv", tmp_path / "out.mkv", cq=28, maxrate_bps=5_000_000)
    assert result.ok
    args = mock_run.call_args[0][0]
    assert "-cq" in args and "28" in args
    assert "-b:v" not in args  # CQ mode -- NVENC picks the bitrate itself
    assert "-maxrate" in args and "5000000" in args
    assert "-bufsize" in args


def test_transcode_to_hevc_cq_mode_without_maxrate_omits_the_cap(tmp_path):
    with patch("subprocess.run", return_value=_completed(returncode=0)) as mock_run:
        transcode_to_hevc(tmp_path / "in.mkv", tmp_path / "out.mkv", cq=28)
    args = mock_run.call_args[0][0]
    assert "-maxrate" not in args


def test_transcode_to_hevc_cq_mode_defaults_cq_when_not_given(tmp_path):
    with patch("subprocess.run", return_value=_completed(returncode=0)) as mock_run:
        transcode_to_hevc(tmp_path / "in.mkv", tmp_path / "out.mkv")
    args = mock_run.call_args[0][0]
    assert "-cq" in args and str(DEFAULT_CQ) in args


def test_compute_cq_maxrate_bps_is_a_fraction_of_source_average_bitrate():
    # 1,000,000 bytes over 10s = 800,000 bps average; ratio 0.9 -> 720,000.
    maxrate = compute_cq_maxrate_bps(total_size_bytes=1_000_000, duration_seconds=10.0)
    assert maxrate == 720_000


def test_parse_cq_reads_a_valid_override():
    assert parse_cq("20") == 20


def test_parse_cq_falls_back_to_default_on_missing_blank_or_non_numeric():
    assert parse_cq(None) == DEFAULT_CQ
    assert parse_cq("") == DEFAULT_CQ
    assert parse_cq("not a number") == DEFAULT_CQ


def test_parse_cq_falls_back_to_default_on_out_of_range():
    assert parse_cq("0") == DEFAULT_CQ
    assert parse_cq("-5") == DEFAULT_CQ
    assert parse_cq("52") == DEFAULT_CQ


def test_transcode_to_hevc_reports_timeout_as_transient(tmp_path):
    import subprocess as subprocess_module

    budget = BitrateBudget(video_bps=1, maxrate_bps=1, bufsize_bps=1)
    with patch("subprocess.run", side_effect=subprocess_module.TimeoutExpired(cmd="ffmpeg", timeout=5)):
        result = transcode_to_hevc(tmp_path / "in.mkv", tmp_path / "out.mkv", budget, timeout=5)
    assert not result.ok
    assert result.transient


def test_verify_transcode_fails_when_output_missing(tmp_path):
    result = verify_transcode(tmp_path / "in.mkv", tmp_path / "does-not-exist.mkv")
    assert not result.ok
    assert "missing" in result.error


def test_verify_transcode_fails_on_size_increase(tmp_path):
    source = tmp_path / "in.mkv"
    dest = tmp_path / "out.mkv"
    source.write_bytes(b"x" * 100)
    dest.write_bytes(b"x" * 200)  # larger than source -- must be rejected

    with patch(
        "relocarr.transfer.transcode.probe_duration_seconds", return_value=10.0
    ), patch("subprocess.run", return_value=_completed(stdout="hevc\n")):
        result = verify_transcode(source, dest)

    assert not result.ok
    assert "exceeds" in result.error


def test_verify_transcode_fails_on_duration_mismatch(tmp_path):
    source = tmp_path / "in.mkv"
    dest = tmp_path / "out.mkv"
    source.write_bytes(b"x" * 100)
    dest.write_bytes(b"x" * 50)

    durations = iter([100.0, 50.0])  # source, dest -- off by far more than tolerance
    with patch(
        "relocarr.transfer.transcode.probe_duration_seconds", side_effect=lambda *a, **k: next(durations)
    ):
        result = verify_transcode(source, dest)

    assert not result.ok
    assert "duration mismatch" in result.error


def test_verify_transcode_fails_when_output_codec_is_not_hevc(tmp_path):
    source = tmp_path / "in.mkv"
    dest = tmp_path / "out.mkv"
    source.write_bytes(b"x" * 100)
    dest.write_bytes(b"x" * 50)

    with patch(
        "relocarr.transfer.transcode.probe_duration_seconds", return_value=10.0
    ), patch("subprocess.run", return_value=_completed(stdout="h264\n")):
        result = verify_transcode(source, dest)

    assert not result.ok
    assert "not hevc" in result.error


def test_verify_transcode_passes_when_everything_checks_out(tmp_path):
    source = tmp_path / "in.mkv"
    dest = tmp_path / "out.mkv"
    source.write_bytes(b"x" * 100)
    dest.write_bytes(b"x" * 50)  # smaller, as required

    with patch(
        "relocarr.transfer.transcode.probe_duration_seconds", return_value=10.0
    ), patch("subprocess.run", return_value=_completed(stdout="hevc\n")):
        result = verify_transcode(source, dest)

    assert result.ok, result.error


def test_parse_safety_margin_reads_a_valid_override():
    assert parse_safety_margin("0.9") == 0.9


def test_parse_safety_margin_falls_back_to_default_on_missing_blank_or_non_numeric():
    assert parse_safety_margin(None) == SAFETY_MARGIN_DEFAULT
    assert parse_safety_margin("") == SAFETY_MARGIN_DEFAULT
    assert parse_safety_margin("not a number") == SAFETY_MARGIN_DEFAULT


def test_parse_safety_margin_falls_back_to_default_on_out_of_range():
    # Zero or negative would zero out (or invert) the video bitrate budget;
    # above 1.0 would let compute_bitrate_budget size the output past the
    # source file -- the exact thing this setting exists to prevent.
    assert parse_safety_margin("0") == SAFETY_MARGIN_DEFAULT
    assert parse_safety_margin("-0.5") == SAFETY_MARGIN_DEFAULT
    assert parse_safety_margin("1.5") == SAFETY_MARGIN_DEFAULT
