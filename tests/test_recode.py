import asyncio
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from relocarr.db import init_db, session
from relocarr.jobs.recode import (
    _process_one_queued_job,
    process_recode_job,
    resolve_staging_dir,
    run_recode_queue_forever,
)
from relocarr.transfer import copier
from relocarr.transfer.copier import CopyResult
from relocarr.transfer.transcode import BitrateBudget, ProbeResult, TranscodeResult


@pytest.fixture
def db_path(tmp_path):
    path = tmp_path / "relocarr.db"
    init_db(path)
    return path


def _insert_app(db_path) -> int:
    with session(db_path) as conn:
        return conn.execute(
            """INSERT INTO apps (kind, name, base_url, api_key, webhook_token, staging_root, target_root)
               VALUES ('radarr', 'Radarr', 'http://x', 'key', 'token', '/s', '/t')"""
        ).lastrowid


def _insert_recode_job(db_path, app_id: int, path, original_size_bytes: int) -> int:
    with session(db_path) as conn:
        return conn.execute(
            "INSERT INTO recode_jobs (app_id, path, original_size_bytes) VALUES (?, ?, ?)",
            (app_id, str(path), original_size_bytes),
        ).lastrowid


def _get_recode_job(db_path, job_id: int):
    with session(db_path) as conn:
        return conn.execute("SELECT * FROM recode_jobs WHERE id = ?", (job_id,)).fetchone()


def test_process_recode_job_fails_when_file_missing(db_path, tmp_path):
    app_id = _insert_app(db_path)
    job_id = _insert_recode_job(db_path, app_id, tmp_path / "gone.mkv", 1000)

    with session(db_path) as conn:
        job = conn.execute("SELECT * FROM recode_jobs WHERE id = ?", (job_id,)).fetchone()
        process_recode_job(conn, job, safety_margin=0.85, staging_dir=tmp_path / "staging")

    job = _get_recode_job(db_path, job_id)
    assert job["status"] == "FAILED"
    assert "no longer exists" in job["error"]


def test_process_recode_job_fails_when_codec_cannot_be_determined(db_path, tmp_path):
    app_id = _insert_app(db_path)
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"not a real video file")
    job_id = _insert_recode_job(db_path, app_id, source, source.stat().st_size)

    with patch("relocarr.transfer.transcode.get_video_codec", return_value=None):
        with session(db_path) as conn:
            job = conn.execute("SELECT * FROM recode_jobs WHERE id = ?", (job_id,)).fetchone()
            process_recode_job(conn, job, safety_margin=0.85, staging_dir=tmp_path / "staging")

    job = _get_recode_job(db_path, job_id)
    assert job["status"] == "FAILED"
    assert "could not determine video codec" in job["error"]


def test_process_recode_job_fails_when_source_already_hevc(db_path, tmp_path):
    app_id = _insert_app(db_path)
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"fake hevc data")
    job_id = _insert_recode_job(db_path, app_id, source, source.stat().st_size)

    with patch("relocarr.transfer.transcode.get_video_codec", return_value="hevc"):
        with session(db_path) as conn:
            job = conn.execute("SELECT * FROM recode_jobs WHERE id = ?", (job_id,)).fetchone()
            process_recode_job(conn, job, safety_margin=0.85, staging_dir=tmp_path / "staging")

    job = _get_recode_job(db_path, job_id)
    assert job["status"] == "FAILED"
    assert "already HEVC" in job["error"]
    assert source.read_bytes() == b"fake hevc data"  # untouched


def test_process_recode_job_fails_when_no_usable_nvenc(db_path, tmp_path):
    app_id = _insert_app(db_path)
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"fake av1 data")
    job_id = _insert_recode_job(db_path, app_id, source, source.stat().st_size)

    with patch(
        "relocarr.transfer.transcode.get_video_codec", return_value="av1"
    ), patch(
        "relocarr.transfer.transcode.hevc_nvenc_available",
        return_value=ProbeResult(ok=False, error="no GPU found"),
    ):
        with session(db_path) as conn:
            job = conn.execute("SELECT * FROM recode_jobs WHERE id = ?", (job_id,)).fetchone()
            process_recode_job(conn, job, safety_margin=0.85, staging_dir=tmp_path / "staging")

    job = _get_recode_job(db_path, job_id)
    assert job["status"] == "FAILED"
    assert "no GPU found" in job["error"]
    assert source.read_bytes() == b"fake av1 data"  # untouched


def test_process_recode_job_fails_on_verification_failure(db_path, tmp_path):
    app_id = _insert_app(db_path)
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"fake av1 data")
    job_id = _insert_recode_job(db_path, app_id, source, source.stat().st_size)
    budget = BitrateBudget(video_bps=1000, maxrate_bps=1300, bufsize_bps=2000)

    with patch(
        "relocarr.transfer.transcode.get_video_codec", return_value="av1"
    ), patch(
        "relocarr.transfer.transcode.hevc_nvenc_available", return_value=ProbeResult(ok=True)
    ), patch("relocarr.transfer.transcode.probe_duration_seconds", return_value=10.0), patch(
        "relocarr.transfer.transcode.measure_nonvideo_bytes", return_value=10
    ), patch(
        "relocarr.transfer.transcode.compute_bitrate_budget", return_value=budget
    ), patch(
        "relocarr.transfer.transcode.transcode_to_hevc", return_value=TranscodeResult(ok=True)
    ), patch(
        "relocarr.transfer.transcode.verify_transcode",
        return_value=TranscodeResult(ok=False, error="output size exceeds source size"),
    ):
        with session(db_path) as conn:
            job = conn.execute("SELECT * FROM recode_jobs WHERE id = ?", (job_id,)).fetchone()
            process_recode_job(conn, job, safety_margin=0.85, staging_dir=tmp_path / "staging")

    job = _get_recode_job(db_path, job_id)
    assert job["status"] == "FAILED"
    assert "exceeds" in job["error"]
    assert source.read_bytes() == b"fake av1 data"  # untouched -- "zero data loss" wins
    assert job["new_size_bytes"] is None  # nothing actually changed


def test_process_recode_job_replaces_source_and_records_new_size_on_success(db_path, tmp_path):
    app_id = _insert_app(db_path)
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"fake av1 data, quite a bit longer than the hevc version")
    job_id = _insert_recode_job(db_path, app_id, source, source.stat().st_size)
    budget = BitrateBudget(video_bps=1000, maxrate_bps=1300, bufsize_bps=2000)

    def fake_transcode(src, dest, budget=None, **kwargs):
        Path(dest).write_bytes(b"smaller hevc data")
        return TranscodeResult(ok=True)

    with patch(
        "relocarr.transfer.transcode.get_video_codec", return_value="av1"
    ), patch(
        "relocarr.transfer.transcode.hevc_nvenc_available", return_value=ProbeResult(ok=True)
    ), patch("relocarr.transfer.transcode.probe_duration_seconds", return_value=10.0), patch(
        "relocarr.transfer.transcode.measure_nonvideo_bytes", return_value=10
    ), patch(
        "relocarr.transfer.transcode.compute_bitrate_budget", return_value=budget
    ), patch(
        "relocarr.transfer.transcode.transcode_to_hevc", side_effect=fake_transcode
    ), patch(
        "relocarr.transfer.transcode.verify_transcode", return_value=TranscodeResult(ok=True)
    ):
        with session(db_path) as conn:
            job = conn.execute("SELECT * FROM recode_jobs WHERE id = ?", (job_id,)).fetchone()
            process_recode_job(conn, job, safety_margin=0.85, staging_dir=tmp_path / "staging")

    job = _get_recode_job(db_path, job_id)
    assert job["status"] == "DONE"
    assert job["new_size_bytes"] == len(b"smaller hevc data")
    assert job["finished_at"] is not None
    assert job["new_path"] == str(source)  # AV1 still replaces in place
    assert source.read_bytes() == b"smaller hevc data"  # replaced in place
    # staged local copies are cleaned up after the job finishes
    assert list((tmp_path / "staging").iterdir()) == []


def test_process_recode_job_uses_cq_mode_for_non_av1_source(db_path, tmp_path):
    app_id = _insert_app(db_path)
    source = tmp_path / "movie.mp4"
    original_bytes = b"fake h264 data, quite a bit longer than the hevc version"
    source.write_bytes(original_bytes)
    job_id = _insert_recode_job(db_path, app_id, source, source.stat().st_size)

    captured = {}

    def fake_transcode(src, dest, budget=None, **kwargs):
        captured.update(kwargs)
        captured["budget"] = budget
        Path(dest).write_bytes(b"smaller hevc data")
        return TranscodeResult(ok=True)

    with patch(
        "relocarr.transfer.transcode.get_video_codec", return_value="h264"
    ), patch(
        "relocarr.transfer.transcode.hevc_nvenc_available", return_value=ProbeResult(ok=True)
    ), patch("relocarr.transfer.transcode.probe_duration_seconds", return_value=10.0), patch(
        "relocarr.transfer.transcode.measure_nonvideo_bytes"
    ) as mock_measure_nonvideo, patch(
        "relocarr.transfer.transcode.transcode_to_hevc", side_effect=fake_transcode
    ), patch(
        "relocarr.transfer.transcode.verify_transcode", return_value=TranscodeResult(ok=True)
    ):
        with session(db_path) as conn:
            job = conn.execute("SELECT * FROM recode_jobs WHERE id = ?", (job_id,)).fetchone()
            process_recode_job(conn, job, safety_margin=0.85, cq=30, staging_dir=tmp_path / "staging")

    job = _get_recode_job(db_path, job_id)
    assert job["status"] == "DONE"
    # AV1's bitrate-budget machinery is never consulted for a non-AV1 source.
    mock_measure_nonvideo.assert_not_called()
    assert captured["budget"] is None
    assert captured["cq"] == 30
    assert captured["maxrate_bps"] is not None
    # kept, not replaced -- a human judgment call (CQ's quality target)
    # deserves a chance to compare before the original is gone for good.
    expected_new_path = tmp_path / "movie.mkv"
    assert job["new_path"] == str(expected_new_path)
    assert source.read_bytes() == original_bytes  # original untouched
    assert expected_new_path.read_bytes() == b"smaller hevc data"
    # staged local copies are cleaned up after the job finishes
    assert list((tmp_path / "staging").iterdir()) == []


def test_process_recode_job_encodes_a_staged_local_copy_not_the_nas_source(db_path, tmp_path):
    app_id = _insert_app(db_path)
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"fake av1 data")
    job_id = _insert_recode_job(db_path, app_id, source, source.stat().st_size)
    staging_dir = tmp_path / "staging"
    budget = BitrateBudget(video_bps=1000, maxrate_bps=1300, bufsize_bps=2000)

    encode_paths = {}
    verify_paths = {}

    def fake_transcode(src, dest, budget=None, **kwargs):
        encode_paths["src"] = Path(src)
        encode_paths["dest"] = Path(dest)
        Path(dest).write_bytes(b"smaller hevc data")
        return TranscodeResult(ok=True)

    def fake_verify(src, dest, **kwargs):
        verify_paths["src"] = Path(src)
        verify_paths["dest"] = Path(dest)
        return TranscodeResult(ok=True)

    with patch(
        "relocarr.transfer.transcode.get_video_codec", return_value="av1"
    ), patch(
        "relocarr.transfer.transcode.hevc_nvenc_available", return_value=ProbeResult(ok=True)
    ), patch("relocarr.transfer.transcode.probe_duration_seconds", return_value=10.0), patch(
        "relocarr.transfer.transcode.measure_nonvideo_bytes", return_value=10
    ), patch(
        "relocarr.transfer.transcode.compute_bitrate_budget", return_value=budget
    ), patch(
        "relocarr.transfer.transcode.transcode_to_hevc", side_effect=fake_transcode
    ), patch(
        "relocarr.transfer.transcode.verify_transcode", side_effect=fake_verify
    ):
        with session(db_path) as conn:
            job = conn.execute("SELECT * FROM recode_jobs WHERE id = ?", (job_id,)).fetchone()
            process_recode_job(conn, job, safety_margin=0.85, staging_dir=staging_dir)

    job = _get_recode_job(db_path, job_id)
    assert job["status"] == "DONE"
    # the GPU encode and its verification both ran against staged local
    # copies -- never source's own NAS path -- confirming the whole
    # point of staging: no sustained read/write against the NAS mount
    # for the encode's duration.
    for path in (encode_paths["src"], encode_paths["dest"], verify_paths["src"], verify_paths["dest"]):
        assert path != source
        assert path.is_relative_to(staging_dir)
    # only replaced at the very end, via the stage-up transfer
    assert source.read_bytes() == b"smaller hevc data"


def test_process_recode_job_fails_when_stage_down_fails(db_path, tmp_path):
    app_id = _insert_app(db_path)
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"fake av1 data")
    job_id = _insert_recode_job(db_path, app_id, source, source.stat().st_size)

    with patch(
        "relocarr.transfer.transcode.get_video_codec", return_value="av1"
    ), patch(
        "relocarr.transfer.transcode.hevc_nvenc_available", return_value=ProbeResult(ok=True)
    ), patch(
        "relocarr.jobs.recode.copier.rsync_copy",
        return_value=CopyResult(ok=False, error="connection reset"),
    ) as mock_rsync:
        with session(db_path) as conn:
            job = conn.execute("SELECT * FROM recode_jobs WHERE id = ?", (job_id,)).fetchone()
            process_recode_job(conn, job, safety_margin=0.85, staging_dir=tmp_path / "staging")

    mock_rsync.assert_called_once()  # never reached the stage-up call
    job = _get_recode_job(db_path, job_id)
    assert job["status"] == "FAILED"
    assert "could not stage source locally" in job["error"]
    assert "connection reset" in job["error"]
    assert source.read_bytes() == b"fake av1 data"  # untouched


def test_process_recode_job_fails_when_stage_up_fails(db_path, tmp_path):
    app_id = _insert_app(db_path)
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"fake av1 data")
    job_id = _insert_recode_job(db_path, app_id, source, source.stat().st_size)
    staging_dir = tmp_path / "staging"
    budget = BitrateBudget(video_bps=1000, maxrate_bps=1300, bufsize_bps=2000)

    def fake_transcode(src, dest, budget=None, **kwargs):
        Path(dest).write_bytes(b"smaller hevc data")
        return TranscodeResult(ok=True)

    real_rsync_copy = copier.rsync_copy

    def fake_rsync_copy(source_arg, dest_arg, **kwargs):
        if Path(dest_arg) == source:  # the stage-up leg, writing back to the NAS path
            return CopyResult(ok=False, error="destination unreachable")
        return real_rsync_copy(source_arg, dest_arg, **kwargs)

    with patch(
        "relocarr.transfer.transcode.get_video_codec", return_value="av1"
    ), patch(
        "relocarr.transfer.transcode.hevc_nvenc_available", return_value=ProbeResult(ok=True)
    ), patch("relocarr.transfer.transcode.probe_duration_seconds", return_value=10.0), patch(
        "relocarr.transfer.transcode.measure_nonvideo_bytes", return_value=10
    ), patch(
        "relocarr.transfer.transcode.compute_bitrate_budget", return_value=budget
    ), patch(
        "relocarr.transfer.transcode.transcode_to_hevc", side_effect=fake_transcode
    ), patch(
        "relocarr.transfer.transcode.verify_transcode", return_value=TranscodeResult(ok=True)
    ), patch("relocarr.jobs.recode.copier.rsync_copy", side_effect=fake_rsync_copy):
        with session(db_path) as conn:
            job = conn.execute("SELECT * FROM recode_jobs WHERE id = ?", (job_id,)).fetchone()
            process_recode_job(conn, job, safety_margin=0.85, staging_dir=staging_dir)

    job = _get_recode_job(db_path, job_id)
    assert job["status"] == "FAILED"
    assert "could not transfer recode result back" in job["error"]
    assert "destination unreachable" in job["error"]
    assert source.read_bytes() == b"fake av1 data"  # untouched -- stage-up never completed
    assert job["new_size_bytes"] is None
    # staged local copies still get cleaned up even on a stage-up failure
    assert list(staging_dir.iterdir()) == []


def test_process_recode_job_falls_back_to_suffixed_name_when_source_already_mkv(db_path, tmp_path):
    app_id = _insert_app(db_path)
    source = tmp_path / "movie.mkv"
    original_bytes = b"fake h264-in-mkv data, longer than the hevc version"
    source.write_bytes(original_bytes)
    job_id = _insert_recode_job(db_path, app_id, source, source.stat().st_size)

    def fake_transcode(src, dest, budget=None, **kwargs):
        Path(dest).write_bytes(b"smaller hevc data")
        return TranscodeResult(ok=True)

    with patch(
        "relocarr.transfer.transcode.get_video_codec", return_value="h264"
    ), patch(
        "relocarr.transfer.transcode.hevc_nvenc_available", return_value=ProbeResult(ok=True)
    ), patch("relocarr.transfer.transcode.probe_duration_seconds", return_value=10.0), patch(
        "relocarr.transfer.transcode.measure_nonvideo_bytes"
    ), patch(
        "relocarr.transfer.transcode.transcode_to_hevc", side_effect=fake_transcode
    ), patch(
        "relocarr.transfer.transcode.verify_transcode", return_value=TranscodeResult(ok=True)
    ):
        with session(db_path) as conn:
            job = conn.execute("SELECT * FROM recode_jobs WHERE id = ?", (job_id,)).fetchone()
            process_recode_job(conn, job, safety_margin=0.85, cq=30, staging_dir=tmp_path / "staging")

    job = _get_recode_job(db_path, job_id)
    assert job["status"] == "DONE"
    expected_new_path = tmp_path / "movie (GPU recode).mkv"
    assert job["new_path"] == str(expected_new_path)
    assert source.read_bytes() == original_bytes  # original untouched
    assert expected_new_path.read_bytes() == b"smaller hevc data"


def test_process_recode_job_fails_when_fallback_name_also_taken(db_path, tmp_path):
    app_id = _insert_app(db_path)
    source = tmp_path / "movie.mkv"
    original_bytes = b"fake h264-in-mkv data, longer than the hevc version"
    source.write_bytes(original_bytes)
    (tmp_path / "movie (GPU recode).mkv").write_bytes(b"something already there")
    job_id = _insert_recode_job(db_path, app_id, source, source.stat().st_size)

    def fake_transcode(src, dest, budget=None, **kwargs):
        Path(dest).write_bytes(b"smaller hevc data")
        return TranscodeResult(ok=True)

    with patch(
        "relocarr.transfer.transcode.get_video_codec", return_value="h264"
    ), patch(
        "relocarr.transfer.transcode.hevc_nvenc_available", return_value=ProbeResult(ok=True)
    ), patch("relocarr.transfer.transcode.probe_duration_seconds", return_value=10.0), patch(
        "relocarr.transfer.transcode.measure_nonvideo_bytes"
    ), patch(
        "relocarr.transfer.transcode.transcode_to_hevc", side_effect=fake_transcode
    ), patch(
        "relocarr.transfer.transcode.verify_transcode", return_value=TranscodeResult(ok=True)
    ):
        with session(db_path) as conn:
            job = conn.execute("SELECT * FROM recode_jobs WHERE id = ?", (job_id,)).fetchone()
            process_recode_job(conn, job, safety_margin=0.85, cq=30, staging_dir=tmp_path / "staging")

    job = _get_recode_job(db_path, job_id)
    assert job["status"] == "FAILED"
    assert "already exists" in job["error"]
    assert source.read_bytes() == original_bytes  # untouched
    assert (tmp_path / "movie (GPU recode).mkv").read_bytes() == b"something already there"  # untouched


def test_resolve_staging_dir_defaults_to_config_dir_subfolder():
    db_path = Path("/config/relocarr.db")
    assert resolve_staging_dir(db_path, None) == Path("/config/recode-staging")
    assert resolve_staging_dir(db_path, "") == Path("/config/recode-staging")


def test_resolve_staging_dir_honors_override():
    db_path = Path("/config/relocarr.db")
    assert resolve_staging_dir(db_path, "/fast-disk/staging") == Path("/fast-disk/staging")


def test_process_one_queued_job_stages_in_the_overridden_dir(db_path, tmp_path):
    app_id = _insert_app(db_path)
    with session(db_path) as conn:
        conn.execute("UPDATE settings SET value = 'true' WHERE key = 'transcode_av1'")
        override_dir = tmp_path / "custom-staging"
        conn.execute(
            "UPDATE settings SET value = ? WHERE key = 'recode_staging_dir'", (str(override_dir),)
        )

    source = tmp_path / "movie.mkv"
    source.write_bytes(b"x" * 100)
    _insert_recode_job(db_path, app_id, source, 100)

    with patch("relocarr.jobs.recode.process_recode_job") as mock_process:
        _process_one_queued_job(db_path)

    assert mock_process.call_args.kwargs["staging_dir"] == override_dir


def test_process_one_queued_job_skips_when_feature_disabled(db_path, tmp_path):
    app_id = _insert_app(db_path)
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"x" * 100)
    job_id = _insert_recode_job(db_path, app_id, source, 100)
    # transcode_av1 defaults to 'false' -- left as-is.

    with patch("relocarr.transfer.transcode.hevc_nvenc_available") as mock_probe:
        _process_one_queued_job(db_path)

    mock_probe.assert_not_called()
    assert _get_recode_job(db_path, job_id)["status"] == "QUEUED"


def test_process_one_queued_job_picks_the_oldest_queued_row(db_path, tmp_path):
    app_id = _insert_app(db_path)
    with session(db_path) as conn:
        conn.execute("UPDATE settings SET value = 'true' WHERE key = 'transcode_av1'")

    older = tmp_path / "older.mkv"
    newer = tmp_path / "newer.mkv"
    older.write_bytes(b"x" * 100)
    newer.write_bytes(b"x" * 100)
    older_id = _insert_recode_job(db_path, app_id, older, 100)
    newer_id = _insert_recode_job(db_path, app_id, newer, 100)

    with patch(
        "relocarr.transfer.transcode.get_video_codec", return_value="av1"
    ), patch(
        "relocarr.transfer.transcode.hevc_nvenc_available",
        return_value=ProbeResult(ok=False, error="no GPU"),
    ):
        _process_one_queued_job(db_path)

    # Only the older row was touched -- one tick processes exactly one job.
    assert _get_recode_job(db_path, older_id)["status"] == "FAILED"
    assert _get_recode_job(db_path, newer_id)["status"] == "QUEUED"


@pytest.mark.asyncio
async def test_run_recode_queue_forever_does_not_block_the_event_loop(tmp_path, monkeypatch):
    # Regression test: process_recode_job originally ran straight on the
    # event loop instead of in a worker thread (asyncio.to_thread) -- every
    # GPU recode, or a hang against a wedged NAS mount, would have frozen
    # the entire web UI and every other background loop for its whole
    # duration. A synchronous time.sleep() standing in for a slow/stuck
    # job must NOT stall a concurrently-running heartbeat coroutine.
    db_path = tmp_path / "relocarr.db"
    init_db(db_path)

    def _blocking_job(_db_path):
        time.sleep(0.3)

    monkeypatch.setattr("relocarr.jobs.recode._process_one_queued_job", _blocking_job)
    monkeypatch.setattr("relocarr.jobs.recode.POLL_INTERVAL_SECONDS", 10.0)

    heartbeats = []

    async def _heartbeat():
        for _ in range(20):
            heartbeats.append(time.monotonic())
            await asyncio.sleep(0.01)

    stop_event = asyncio.Event()
    task = asyncio.create_task(run_recode_queue_forever(db_path, stop_event))
    await _heartbeat()
    stop_event.set()
    await asyncio.wait_for(task, timeout=2)

    # If the blocking job had run on the event loop itself, no heartbeat
    # could have been recorded during its ~0.3s sleep -- there'd be one
    # gap far larger than the 0.01s interval. With to_thread, the gaps
    # stay small throughout.
    gaps = [b - a for a, b in zip(heartbeats, heartbeats[1:])]
    assert max(gaps) < 0.2


@pytest.mark.asyncio
async def test_run_recode_queue_forever_moves_on_after_a_job_times_out(tmp_path, monkeypatch):
    db_path = tmp_path / "relocarr.db"
    init_db(db_path)
    monkeypatch.setattr("relocarr.jobs.recode.RECODE_JOB_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr("relocarr.jobs.recode.POLL_INTERVAL_SECONDS", 10.0)

    def _hangs(_db_path):
        time.sleep(2)  # far longer than the patched 0.05s timeout

    monkeypatch.setattr("relocarr.jobs.recode._process_one_queued_job", _hangs)

    stop_event = asyncio.Event()
    task = asyncio.create_task(run_recode_queue_forever(db_path, stop_event))
    await asyncio.sleep(0.2)  # long enough for the timeout to fire and the loop to keep going
    stop_event.set()
    await asyncio.wait_for(task, timeout=2)
    # Reaching here at all (not hanging the test itself) proves the loop
    # stopped waiting on the stuck job instead of blocking forever on it.
