from pathlib import Path
from unittest.mock import patch

import pytest

from relocarr.db import init_db, session
from relocarr.jobs.recode import process_recode_job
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
        process_recode_job(conn, job, safety_margin=0.85)

    job = _get_recode_job(db_path, job_id)
    assert job["status"] == "FAILED"
    assert "no longer exists" in job["error"]


def test_process_recode_job_fails_when_no_usable_nvenc(db_path, tmp_path):
    app_id = _insert_app(db_path)
    source = tmp_path / "movie.mkv"
    source.write_bytes(b"fake av1 data")
    job_id = _insert_recode_job(db_path, app_id, source, source.stat().st_size)

    with patch(
        "relocarr.transfer.transcode.hevc_nvenc_available",
        return_value=ProbeResult(ok=False, error="no GPU found"),
    ):
        with session(db_path) as conn:
            job = conn.execute("SELECT * FROM recode_jobs WHERE id = ?", (job_id,)).fetchone()
            process_recode_job(conn, job, safety_margin=0.85)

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
            process_recode_job(conn, job, safety_margin=0.85)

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

    def fake_transcode(src, dest, budget, **kwargs):
        Path(dest).write_bytes(b"smaller hevc data")
        return TranscodeResult(ok=True)

    with patch(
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
            process_recode_job(conn, job, safety_margin=0.85)

    job = _get_recode_job(db_path, job_id)
    assert job["status"] == "DONE"
    assert job["new_size_bytes"] == len(b"smaller hevc data")
    assert job["finished_at"] is not None
    assert source.read_bytes() == b"smaller hevc data"  # replaced in place
    # no stray temp file left behind next to the (now-replaced) source
    assert not (tmp_path / ".movie.mkv.recoding.mkv").exists()
