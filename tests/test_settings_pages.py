import time

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from relocarr.config import settings as app_settings
from relocarr.db import init_db, session
from relocarr.disk_health import cache as disk_space_cache
from relocarr.disk_health import folder_usage_cache
from relocarr.library import cache as movie_library_cache
from relocarr.version_check import cache as version_check_cache


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(app_settings, "config_dir", tmp_path)
    init_db(app_settings.db_path)
    from relocarr.main import app

    return TestClient(app)


def _insert_app(staging_root: str, name: str = "Radarr") -> int:
    with session(app_settings.db_path) as conn:
        cur = conn.execute(
            """INSERT INTO apps (kind, name, base_url, api_key, webhook_token, staging_root, target_root)
               VALUES ('radarr', ?, 'http://x', 'key', 'token', ?, '')""",
            (name, staging_root),
        )
        return cur.lastrowid


def test_root_redirects_to_log(client):
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"] == "/log"


def test_settings_redirects_to_apps(client):
    resp = client.get("/settings", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"] == "/settings/apps"


def test_app_config_list_shows_apps(client, tmp_path):
    _insert_app(str(tmp_path), name="My Radarr")
    resp = client.get("/settings/apps")
    assert resp.status_code == 200
    assert "My Radarr" in resp.text


def test_app_config_list_empty_state(client):
    resp = client.get("/settings/apps")
    assert resp.status_code == 200
    assert "No apps configured yet" in resp.text


def test_download_clients_list_empty_prompts_adding_app_first(client):
    resp = client.get("/settings/download-clients")
    assert resp.status_code == 200
    assert "Add an app first" in resp.text


def test_download_clients_add_via_app_picker(client, tmp_path):
    app_id = _insert_app(str(tmp_path))

    resp = client.post(
        "/settings/download-clients/new",
        data={
            "app_id": app_id,
            "host": "transmission",
            "port": "9091",
            "stop_on_completion": "on",
            "remove_after_copy": "on",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/settings/download-clients"

    with session(app_settings.db_path) as conn:
        dc = conn.execute("SELECT * FROM download_clients WHERE app_id = ?", (app_id,)).fetchone()
    assert dc["host"] == "transmission"

    listing = client.get("/settings/download-clients")
    assert "transmission" in listing.text


def test_download_clients_delete(client, tmp_path):
    app_id = _insert_app(str(tmp_path))
    with session(app_settings.db_path) as conn:
        dc_id = conn.execute(
            """INSERT INTO download_clients (app_id, kind, host, port)
               VALUES (?, 'transmission', 'transmission', 9091)""",
            (app_id,),
        ).lastrowid

    resp = client.post(f"/settings/download-clients/{dc_id}/delete", follow_redirects=False)
    assert resp.status_code == 303

    with session(app_settings.db_path) as conn:
        row = conn.execute("SELECT * FROM download_clients WHERE id = ?", (dc_id,)).fetchone()
    assert row is None


def test_system_page_renders_with_no_apps(client):
    resp = client.get("/system")
    assert resp.status_code == 200
    assert "No apps configured yet." in resp.text
    assert "1.11.0" in resp.text  # version


def test_system_page_shows_the_log_file_path(client):
    resp = client.get("/system")
    assert resp.status_code == 200
    assert "relocarr.log" in resp.text
    assert "7 days kept" in resp.text


def test_system_page_shows_no_download_clients_or_plex_by_default(client):
    resp = client.get("/system")
    assert resp.status_code == 200
    assert "none configured" in resp.text
    assert "not connected" in resp.text


def test_system_page_shows_download_client_count(client):
    app_id = _insert_app("/t")
    with session(app_settings.db_path) as conn:
        conn.execute(
            "INSERT INTO download_clients (app_id, kind, host, port) VALUES (?, 'transmission', 'tx', 9091)",
            (app_id,),
        )

    resp = client.get("/system")
    assert resp.status_code == 200
    assert "1 download client configured" in resp.text


def test_system_page_shows_plex_connected(client):
    with session(app_settings.db_path) as conn:
        conn.execute("UPDATE settings SET value = 'http://plex:32400' WHERE key = 'plex_base_url'")
        conn.execute("UPDATE settings SET value = 'tok' WHERE key = 'plex_token'")

    resp = client.get("/system")
    assert resp.status_code == 200
    assert "Connected" in resp.text


def test_system_page_shows_not_checked_yet_before_the_background_loop_has_run(client):
    resp = client.get("/system")
    assert resp.status_code == 200
    assert "not checked yet" in resp.text


def test_system_page_shows_up_to_date_when_current_version_is_latest(client):
    version_check_cache.latest_version = "v1.0.0"
    version_check_cache.checked_at = 123.0

    resp = client.get("/system")
    assert resp.status_code == 200
    assert "up to date" in resp.text
    assert "available" not in resp.text


def test_system_page_shows_an_update_link_when_a_newer_version_exists(client):
    # A version far ahead of the real current one -- avoids coincidentally
    # matching VERSION (relocarr/__init__.py) on some future bump.
    version_check_cache.latest_version = "v99.0.0"
    version_check_cache.checked_at = 123.0

    resp = client.get("/system")
    assert resp.status_code == 200
    assert "v99.0.0 available" in resp.text
    assert 'href="https://github.com/a000a999a/relocarr/tree/v99.0.0"' in resp.text


def test_system_page_shows_disk_space_for_configured_paths(client, tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    app_id = _insert_app(str(staging))
    with session(app_settings.db_path) as conn:
        conn.execute("UPDATE apps SET target_root = ? WHERE id = ?", ("", app_id))
    # The route only ever reads disk_space_cache now, never a live
    # shutil.disk_usage() call -- see disk_health.py.
    movie_library_cache.scanned_at = time.time()  # keep the sidebar badge quiet for this test
    disk_space_cache.entries[str(staging)] = {"free": 10 * 1024**3, "total": 20 * 1024**3, "ok": True}

    resp = client.get("/system")
    assert resp.status_code == 200
    assert str(staging) in resp.text
    assert "GiB" in resp.text


def test_system_page_shows_disk_space_as_pending_before_first_check(client, tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    app_id = _insert_app(str(staging))
    with session(app_settings.db_path) as conn:
        conn.execute("UPDATE apps SET target_root = ? WHERE id = ?", ("", app_id))

    resp = client.get("/system")
    assert resp.status_code == 200
    assert "not checked yet" in resp.text


def test_system_page_shows_disk_space_error_from_cache(client, tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    app_id = _insert_app(str(staging))
    with session(app_settings.db_path) as conn:
        conn.execute("UPDATE apps SET target_root = ? WHERE id = ?", ("", app_id))
    disk_space_cache.entries[str(staging)] = {"ok": False, "error": "[Errno 112] Host is down"}

    resp = client.get("/system")
    assert resp.status_code == 200
    assert "Host is down" in resp.text


def test_system_page_shows_a_total_line_summing_distinct_disks(client, tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    app_id = _insert_app(str(staging))
    with session(app_settings.db_path) as conn:
        conn.execute("UPDATE apps SET target_root = ? WHERE id = ?", ("", app_id))
    movie_library_cache.scanned_at = time.time()
    disk_space_cache.entries[str(staging)] = {
        "free": 10 * 1024**3,
        "total": 20 * 1024**3,
        "dev": 111,
        "ok": True,
    }

    resp = client.get("/system")
    assert resp.status_code == 200
    assert "20.0 GiB" in resp.text  # total
    assert "10.0 GiB" in resp.text  # used (total - free)


def test_system_page_total_line_does_not_double_count_one_disk_under_two_apps(client, tmp_path):
    staging_a = tmp_path / "a"
    staging_b = tmp_path / "b"
    staging_a.mkdir()
    staging_b.mkdir()
    app_a = _insert_app(str(staging_a), name="Radarr")
    app_b = _insert_app(str(staging_b), name="Sonarr")
    with session(app_settings.db_path) as conn:
        conn.execute("UPDATE apps SET target_root = '' WHERE id IN (?, ?)", (app_a, app_b))
    movie_library_cache.scanned_at = time.time()
    # Same physical disk (same dev), different subfolders -- exactly what
    # staging/target sharing one mount looks like in the real cache.
    disk_space_cache.entries[str(staging_a)] = {
        "free": 10 * 1024**3,
        "total": 20 * 1024**3,
        "dev": 222,
        "ok": True,
    }
    disk_space_cache.entries[str(staging_b)] = {
        "free": 10 * 1024**3,
        "total": 20 * 1024**3,
        "dev": 222,
        "ok": True,
    }

    resp = client.get("/system")
    assert resp.status_code == 200
    assert "20.0 GiB" in resp.text  # total counted once, not 40
    assert "40.0 GiB" not in resp.text


def test_system_page_shows_used_by_this_folder_from_cache(client, tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    app_id = _insert_app(str(staging))
    with session(app_settings.db_path) as conn:
        conn.execute("UPDATE apps SET target_root = ? WHERE id = ?", ("", app_id))
    movie_library_cache.scanned_at = time.time()
    folder_usage_cache.entries[str(staging)] = {"used": 3 * 1024**3, "ok": True}

    resp = client.get("/system")
    assert resp.status_code == 200
    assert "3.0 GiB" in resp.text


def test_system_page_shows_folder_usage_against_the_disk_total(client, tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    app_id = _insert_app(str(staging))
    with session(app_settings.db_path) as conn:
        conn.execute("UPDATE apps SET target_root = ? WHERE id = ?", ("", app_id))
    movie_library_cache.scanned_at = time.time()
    disk_space_cache.entries[str(staging)] = {
        "free": 15 * 1024**3,
        "total": 20 * 1024**3,
        "dev": 333,
        "ok": True,
    }
    folder_usage_cache.entries[str(staging)] = {"used": 5 * 1024**3, "ok": True}

    resp = client.get("/system")
    assert resp.status_code == 200
    assert "5.0 GiB" in resp.text
    assert "25.0% of 20.0 GiB total" in resp.text


def test_system_page_shows_folder_usage_without_a_percentage_when_disk_space_is_still_pending(
    client, tmp_path
):
    staging = tmp_path / "staging"
    staging.mkdir()
    app_id = _insert_app(str(staging))
    with session(app_settings.db_path) as conn:
        conn.execute("UPDATE apps SET target_root = ? WHERE id = ?", ("", app_id))
    movie_library_cache.scanned_at = time.time()
    # disk_space_cache has no entry for this path yet (pending) -- total is
    # unknown, so no percentage should render, and this must not crash the
    # page (Jinja raising on an undefined key used to be the actual bug).
    folder_usage_cache.entries[str(staging)] = {"used": 5 * 1024**3, "ok": True}

    resp = client.get("/system")
    assert resp.status_code == 200
    assert "5.0 GiB" in resp.text
    assert "% of" not in resp.text


def test_system_page_shows_folder_usage_as_not_scanned_yet_before_first_scan(client, tmp_path):
    staging = tmp_path / "staging"
    staging.mkdir()
    app_id = _insert_app(str(staging))
    with session(app_settings.db_path) as conn:
        conn.execute("UPDATE apps SET target_root = ? WHERE id = ?", ("", app_id))
    movie_library_cache.scanned_at = time.time()

    resp = client.get("/system")
    assert resp.status_code == 200
    assert "not scanned yet" in resp.text


def test_system_page_links_to_the_log_viewer(client):
    resp = client.get("/system")
    assert resp.status_code == 200
    assert 'href="/system/log"' in resp.text


def test_system_log_view_shows_the_tail_of_the_log_file(client):
    app_settings.log_path.parent.mkdir(parents=True, exist_ok=True)
    app_settings.log_path.write_text("line one\nline two\nline three\n")

    resp = client.get("/system/log")
    assert resp.status_code == 200
    assert "line one" in resp.text
    assert "line three" in resp.text


def test_system_log_view_only_shows_the_last_n_lines(client):
    app_settings.log_path.parent.mkdir(parents=True, exist_ok=True)
    app_settings.log_path.write_text("\n".join(f"line {i}" for i in range(1, 61)) + "\n")

    # 50 is this route's own minimum (see test_..._clamps_an_out_of_range_...
    # below), so it's the smallest value that actually filters anything out
    # of a 60-line file.
    resp = client.get("/system/log?lines=50")
    assert resp.status_code == 200
    assert "line 60" in resp.text
    assert "line 11" in resp.text
    assert "line 10" not in resp.text


def test_system_log_view_clamps_an_out_of_range_lines_param(client):
    app_settings.log_path.parent.mkdir(parents=True, exist_ok=True)
    app_settings.log_path.write_text("only line\n")

    # Neither a huge nor a negative/zero value should error -- both clamp
    # to this route's own sane bounds rather than reading the whole file
    # unbounded or returning nothing.
    resp = client.get("/system/log?lines=999999999")
    assert resp.status_code == 200
    resp2 = client.get("/system/log?lines=0")
    assert resp2.status_code == 200


def test_system_log_view_shows_empty_state_before_any_log_file_exists(client):
    resp = client.get("/system/log")
    assert resp.status_code == 200
    assert "No log file yet" in resp.text


def test_setup_guide_renders(client):
    resp = client.get("/setup-guide")
    assert resp.status_code == 200
    assert "Radarr" in resp.text
    assert "Sonarr" in resp.text
    assert "Transmission" in resp.text
    assert "Completed Download Handling" in resp.text


def test_system_page_shows_scan_not_yet_run(client):
    resp = client.get("/system")
    assert resp.status_code == 200
    assert "Movie library has not been scanned yet." in resp.text


def test_system_page_shows_scan_ok_after_a_recent_success(client):
    movie_library_cache.scanned_at = time.time()
    resp = client.get("/system")
    assert resp.status_code == 200
    assert ">OK<" in resp.text


def test_system_page_shows_stale_scan_as_an_error_with_restart_instructions(client):
    # Older than 3x the (10 min) scan interval -- stale enough to suggest
    # a wedged mount, not just "hasn't had its turn yet."
    movie_library_cache.scanned_at = time.time() - 2000
    resp = client.get("/system")
    assert resp.status_code == 200
    assert "may be stuck on an unreachable mount" in resp.text
    assert "docker restart relocarr" in resp.text


def test_system_page_shows_unreachable_roots(client):
    movie_library_cache.scanned_at = time.time()
    movie_library_cache.unreachable_roots = ["/mnt/nvidia/movies"]
    resp = client.get("/system")
    assert resp.status_code == 200
    assert "/mnt/nvidia/movies" in resp.text


def test_sidebar_badge_hidden_when_nothing_wrong(client):
    movie_library_cache.scanned_at = time.time()
    resp = client.get("/log")
    assert resp.status_code == 200
    assert '<span class="nav-badge' not in resp.text  # CSS class def is always present; the badge element itself shouldn't be


def test_sidebar_badge_shows_for_needs_attention_jobs(client, tmp_path):
    movie_library_cache.scanned_at = time.time()
    app_id = _insert_app(str(tmp_path))
    with session(app_settings.db_path) as conn:
        conn.execute(
            """INSERT INTO jobs (app_id, download_id, media_file_id, unmonitor_id, source_path, target_path, size_bytes, state)
               VALUES (?, NULL, 'f1', 1, '/s/a.mkv', '/t/a.mkv', 1000, 'NEEDS_ATTENTION')""",
            (app_id,),
        )

    resp = client.get("/log")
    assert resp.status_code == 200
    assert 'class="nav-badge error"' in resp.text
    assert ">1<" in resp.text


def test_sidebar_badge_warns_before_the_first_scan(client):
    resp = client.get("/log")
    assert resp.status_code == 200
    assert 'class="nav-badge warning"' in resp.text


def test_sidebar_badge_shows_error_for_unreachable_disk(client):
    movie_library_cache.scanned_at = time.time()  # keep the scan signal quiet for this test
    disk_space_cache.entries["/mnt/nvidia/movies"] = {"ok": False, "error": "Host is down"}

    resp = client.get("/log")
    assert resp.status_code == 200
    assert 'class="nav-badge error"' in resp.text


def test_add_app_page_prompts_to_connect_plex_when_not_configured(client):
    resp = client.get("/settings/apps/new")
    assert resp.status_code == 200
    assert "Connect Plex" in resp.text
    assert "Connected." not in resp.text


def test_add_app_page_shows_plex_connected_status(client):
    with session(app_settings.db_path) as conn:
        conn.execute("UPDATE settings SET value = 'http://plex:32400' WHERE key = 'plex_base_url'")
        conn.execute("UPDATE settings SET value = 'tok' WHERE key = 'plex_token'")

    resp = client.get("/settings/apps/new")
    assert resp.status_code == 200
    assert "Connected." in resp.text


def test_app_config_page_prompts_to_connect_plex_when_not_configured(client):
    resp = client.get("/settings/apps")
    assert resp.status_code == 200
    assert "+ Connect Plex" in resp.text


def test_app_config_page_shows_plex_connected_status(client):
    with session(app_settings.db_path) as conn:
        conn.execute("UPDATE settings SET value = 'http://plex:32400' WHERE key = 'plex_base_url'")
        conn.execute("UPDATE settings SET value = 'tok' WHERE key = 'plex_token'")

    resp = client.get("/settings/apps")
    assert resp.status_code == 200
    assert "Connected." in resp.text


def test_plex_settings_page_renders_with_defaults(client):
    resp = client.get("/settings/plex")
    assert resp.status_code == 200
    assert "Plex" in resp.text


@respx.mock
def test_plex_settings_save_tests_the_connection_and_saves_on_success(client):
    respx.get("http://plex:32400/library/sections").mock(
        return_value=httpx.Response(200, json={"MediaContainer": {"version": "1.40.0"}})
    )

    resp = client.post(
        "/settings/plex",
        data={"plex_base_url": "http://plex:32400", "plex_token": "tok"},
        follow_redirects=False,
    )
    # Rendered directly rather than redirected: a redirect to GET
    # /settings/plex would throw the connection result away, since that
    # handler never re-tests the connection itself.
    assert resp.status_code == 200
    assert "Connected -- Plex Media Server 1.40.0" in resp.text

    with session(app_settings.db_path) as conn:
        rows = {
            r["key"]: r["value"]
            for r in conn.execute(
                "SELECT key, value FROM settings WHERE key IN ('plex_base_url', 'plex_token')"
            ).fetchall()
        }
    assert rows["plex_base_url"] == "http://plex:32400"
    assert rows["plex_token"] == "tok"


@respx.mock
def test_plex_settings_save_strips_a_pasted_x_plex_token_prefix(client):
    # Confirmed live, 2026-10-25: a real user pasted the whole
    # "X-Plex-Token=<value>" query-string fragment instead of just the
    # value, and the old /identity-based check didn't catch it.
    route = respx.get("http://plex:32400/library/sections").mock(
        return_value=httpx.Response(200, json={"MediaContainer": {"version": "1.40.0"}})
    )

    resp = client.post(
        "/settings/plex",
        data={"plex_base_url": "http://plex:32400", "plex_token": "X-Plex-Token=realtoken123"},
        follow_redirects=False,
    )
    assert resp.status_code == 200
    assert route.calls.last.request.headers["X-Plex-Token"] == "realtoken123"

    with session(app_settings.db_path) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = 'plex_token'").fetchone()
    assert row["value"] == "realtoken123"


@respx.mock
def test_plex_settings_save_does_not_persist_on_a_failed_connection(client):
    respx.get("http://plex:32400/library/sections").mock(return_value=httpx.Response(401))

    resp = client.post(
        "/settings/plex", data={"plex_base_url": "http://plex:32400", "plex_token": "bad"}
    )
    assert resp.status_code == 200
    assert "Connection failed" in resp.text

    with session(app_settings.db_path) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = 'plex_token'").fetchone()
    assert row["value"] == ""  # still the default -- the failed attempt was never saved


def test_settings_general_shows_the_default_bwlimit(client):
    resp = client.get("/settings/general")
    assert resp.status_code == 200
    assert 'value="10"' in resp.text


def test_settings_general_saves_a_bwlimit_override(client):
    # Global, not per-app -- it protects whatever's actually receiving the
    # writes, not the *arr app driving them (2026-10-28).
    resp = client.post(
        "/settings/general",
        data={
            "poll_interval_seconds": "15",
            "sidecar_extensions": "srt",
            "verify_mode": "size",
            "bwlimit_mbps": "25",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303

    with session(app_settings.db_path) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = 'bwlimit_mbps'").fetchone()
    assert row["value"] == "25"

    resp = client.get("/settings/general")
    assert 'value="25"' in resp.text


def test_settings_general_saves_a_recode_cq_override(client):
    resp = client.post(
        "/settings/general",
        data={
            "poll_interval_seconds": "15",
            "sidecar_extensions": "srt",
            "verify_mode": "size",
            "bwlimit_mbps": "10",
            "recode_cq": "22",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303

    with session(app_settings.db_path) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = 'recode_cq'").fetchone()
    assert row["value"] == "22"


def test_settings_general_saves_a_recode_staging_dir_override(client):
    resp = client.post(
        "/settings/general",
        data={
            "poll_interval_seconds": "15",
            "sidecar_extensions": "srt",
            "verify_mode": "size",
            "bwlimit_mbps": "10",
            "recode_staging_dir": "/fast-disk/recode-staging",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303

    with session(app_settings.db_path) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = 'recode_staging_dir'").fetchone()
    assert row["value"] == "/fast-disk/recode-staging"

    resp = client.get("/settings/general")
    assert 'value="/fast-disk/recode-staging"' in resp.text


def test_settings_general_blank_recode_staging_dir_clears_override(client):
    with session(app_settings.db_path) as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('recode_staging_dir', '/old/path') "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
        )

    resp = client.post(
        "/settings/general",
        data={
            "poll_interval_seconds": "15",
            "sidecar_extensions": "srt",
            "verify_mode": "size",
            "bwlimit_mbps": "10",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303

    with session(app_settings.db_path) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = 'recode_staging_dir'").fetchone()
    assert row["value"] == ""
