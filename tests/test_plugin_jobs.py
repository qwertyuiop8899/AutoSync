import json
import os
import tempfile
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import plugin_jobs
from app import app


@pytest.fixture(autouse=True)
def setup_test_db(tmp_path):
    db_file = tmp_path / "test_plugin_jobs.db"
    plugin_jobs.init_db(db_file)
    os.environ["PLUGIN_ADMIN_KEY"] = "secret_admin_test_123"
    os.environ["PRISYNX_SECRET"] = ""
    yield
    # Cleanup


def test_job_key_deterministic():
    k1 = plugin_jobs.compute_job_key("movie:tt0172495:0:0", "vidfast", "vixsrc", 7200.46)
    k2 = plugin_jobs.compute_job_key("movie:tt0172495:0:0", "vidfast", "vixsrc", 7200.49)
    assert k1 == k2  # both round to 7200.5


def test_create_job_invalid_media_key():
    client = TestClient(app)
    resp = client.post("/plugin/jobs", json={
        "v": 1,
        "media_key": "invalid_media_key_123",
        "items": []
    })
    assert resp.status_code == 400
    assert "Invalid media_key" in resp.json()["detail"]


def test_create_job_private_ip_rejected():
    client = TestClient(app)
    resp = client.post("/plugin/jobs", json={
        "v": 1,
        "media_key": "movie:tt0172495:0:0",
        "items": [{
            "provider": "vidfast",
            "server": "vRapid",
            "video_duration": 5400.0,
            "renditions": [{"resolution": 1080, "url": "https://127.0.0.1/video.m3u8"}]
        }]
    })
    assert resp.status_code == 400
    assert "private" in resp.json()["detail"].lower() or "not a valid" in resp.json()["detail"].lower()


def test_create_job_deduplication():
    client = TestClient(app)
    payload = {
        "v": 1,
        "media_key": "movie:tt0172495:0:0",
        "audio": {"base_url": "https://example.com/audio.m3u8"},
        "items": [{
            "provider": "movy",
            "server": "Miami",
            "video_duration": 6000.0,
            "renditions": [{"resolution": 1080, "url": "https://example.com/stream-1080p.m3u8"}]
        }]
    }
    # First submit -> queued, requests = 1
    r1 = client.post("/plugin/jobs", json=payload)
    assert r1.status_code == 200
    items1 = r1.json()["items"]
    assert len(items1) == 1
    assert items1[0]["state"] == "queued"
    assert items1[0]["requests"] == 1

    # Second submit -> queued, requests = 2
    r2 = client.post("/plugin/jobs", json=payload)
    assert r2.status_code == 200
    items2 = r2.json()["items"]
    assert len(items2) == 1
    assert items2[0]["requests"] == 2


def test_admin_queue_auth():
    client = TestClient(app)
    # Missing header -> 401
    r_unauth = client.get("/plugin/queue")
    assert r_unauth.status_code == 401

    # Wrong header -> 401
    r_wrong = client.get("/plugin/queue", headers={"X-Admin-Key": "wrong_key"})
    assert r_wrong.status_code == 401

    # Correct header -> 200 HTML
    r_ok = client.get("/plugin/queue", headers={"X-Admin-Key": "secret_admin_test_123"})
    assert r_ok.status_code == 200
    assert "AutoSync Jobs Queue" in r_ok.text


def test_waiting_refresh_and_requeue(tmp_path):
    client = TestClient(app)
    payload = {
        "v": 1,
        "media_key": "series:tt11280740:1:1",
        "audio": {"base_url": "https://example.com/audio.m3u8"},
        "items": [{
            "provider": "vidfast",
            "server": "vRapid",
            "video_duration": 3431.8,
            "renditions": [{"resolution": 1080, "url": "https://example.com/index-s1080p.m3u8"}]
        }]
    }
    r = client.post("/plugin/jobs", json=payload)
    job_key = r.json()["items"][0]["job_key"]

    # Artificially age the URL to 35 minutes ago (2100s)
    with plugin_jobs._connect_db() as conn:
        conn.execute("UPDATE plugin_jobs SET urls_updated_at = ? WHERE job_key = ?", (time.time() - 2100, job_key))

    # Worker polls next job
    with plugin_jobs._connect_db() as conn:
        row = conn.execute("SELECT urls_updated_at FROM plugin_jobs WHERE job_key = ?", (job_key,)).fetchone()
        assert (time.time() - row[0]) > 1800
        # Trigger age check logic
        conn.execute("UPDATE plugin_jobs SET status = 'waiting_refresh' WHERE job_key = ?", (job_key,))

    # Plugin sends fresh job -> status resets to queued
    r2 = client.post("/plugin/jobs", json=payload)
    assert r2.json()["items"][0]["state"] == "queued"
    with plugin_jobs._connect_db() as conn:
        st = conn.execute("SELECT status FROM plugin_jobs WHERE job_key = ?", (job_key,)).fetchone()[0]
        assert st == "queued"


def test_health_endpoint():
    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    assert resp.json()["service"] == "AutoSync"


def test_worker_endpoints_auth_and_flow():
    os.environ["PRISYNX_SECRET"] = "test-secret-123"
    client = TestClient(app)

    # 1. Auth checks
    r_unauth = client.post("/plugin/worker/next-job")
    assert r_unauth.status_code == 401
    r_wrong = client.post("/plugin/worker/next-job", headers={"X-Worker-Key": "wrong"})
    assert r_wrong.status_code == 401

    # 2. Enqueue a job
    payload = {
        "v": 1,
        "media_key": "movie:tt0172495:0:0",
        "audio": {"base_url": "https://example.com/audio.m3u8"},
        "items": [{
            "provider": "vidfast",
            "server": "vRapid",
            "video_duration": 4500.0,
            "renditions": [{"resolution": 1080, "url": "https://example.com/vidfast-1080p.m3u8"}]
        }]
    }
    r_job = client.post("/plugin/jobs", json=payload, headers={"X-PriSynx-Key": "test-secret-123"})
    assert r_job.status_code == 200
    job_key = r_job.json()["items"][0]["job_key"]

    # 3. Worker pops next job
    r_pop = client.post("/plugin/worker/next-job", headers={"X-Worker-Key": "test-secret-123"})
    assert r_pop.status_code == 200
    popped = r_pop.json()["job"]
    assert popped is not None
    assert popped["job_key"] == job_key

    with plugin_jobs._connect_db() as conn:
        st = conn.execute("SELECT status FROM plugin_jobs WHERE job_key = ?", (job_key,)).fetchone()[0]
        assert st == "running"

    # 4. Worker updates stage
    r_stg = client.post(
        "/plugin/worker/stage",
        json={"job_key": job_key, "stage": "tier2"},
        headers={"X-Worker-Key": "test-secret-123"},
    )
    assert r_stg.status_code == 200
    with plugin_jobs._connect_db() as conn:
        stage = conn.execute("SELECT stage FROM plugin_jobs WHERE job_key = ?", (job_key,)).fetchone()[0]
        assert stage == "tier2"

    # 5. Worker completes job
    r_comp = client.post(
        "/plugin/worker/complete-job",
        json={
            "job_key": job_key,
            "status": "done",
            "result": {"status": "ok", "offset": 1.25, "rate": 1.0},
        },
        headers={"X-Worker-Key": "test-secret-123"},
    )
    assert r_comp.status_code == 200
    with plugin_jobs._connect_db() as conn:
        row = conn.execute("SELECT status, result FROM plugin_jobs WHERE job_key = ?", (job_key,)).fetchone()
        assert row[0] == "done"
        assert json.loads(row[1])["offset"] == 1.25


def test_dualsync_vidcore_queue_and_placeholder():
    client = TestClient(app)
    # DualSync provider with placeholder rendition
    resp = client.post("/plugin/jobs", json={
        "v": 1,
        "media_key": "movie:tt0816692:0:0",
        "audio_tracks": [{"lang": "ita", "source": "vixsrc", "base_url": "https://vixsrc.to/test"}],
        "items": [{
            "provider": "vidcore",
            "server": "Supreme",
            "video_duration": 10140.0,
            "renditions": [],  # Empty renditions should be auto-filled by placeholder for vidcore
        }]
    })
    assert resp.status_code == 200
    res_items = resp.json()["items"]
    assert len(res_items) == 1
    assert res_items[0]["state"] == "queued"
    job_key = res_items[0]["job_key"]

    with plugin_jobs._connect_db() as conn:
        row = conn.execute("SELECT provider, status, renditions FROM plugin_jobs WHERE job_key = ?", (job_key,)).fetchone()
        assert row[0] == "vidcore"
        assert row[1] == "queued"
        rends = json.loads(row[2])
        assert len(rends) >= 1
        assert rends[0]["resolution"] == 1080


def test_execute_job_refreshes_cinejoy_stream(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    fresh = [{
        "resolution": 2160,
        "url": "https://lightspeed.st/hls/fresh/1/2160p/playlist.m3u8",
        "headers": {"Origin": "https://cinejoy.pk", "Referer": "https://cinejoy.pk/"},
        "server": "Light",
    }]
    monkeypatch.setattr(plugin_jobs, "extract_cinejoy_stream", AsyncMock(return_value=fresh))
    monkeypatch.setattr(plugin_jobs, "resolve_vx_tracks", AsyncMock(return_value=[{"lang": "ita", "playlist": "https://vixsrc.to/a.m3u8"}]))

    captured = {}

    class FakeEngine:
        async def measure(self, payload, stage_callback=None):
            captured["payload"] = payload
            return {"status": "ok", "offset": 0.1, "rate": 1.0, "video_start_time": 0.0, "audio_fingerprint": "afp"}

        async def _media_start_time(self, url, headers):
            return 0.0

    monkeypatch.setattr(plugin_jobs, "_engine", FakeEngine())

    job_key = "cinejoy_test_key_1"
    with plugin_jobs._connect_db() as conn:
        conn.execute(
            """INSERT INTO plugin_jobs (
                job_key, media_key, provider, server, audio_source, video_duration,
                renditions, audio_tracks, status, requests, net_attempts, measure_attempts,
                urls_updated_at, next_run_at, created_at, updated_at, expires_at, stage
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', 1, 0, 0, 0, 0, 0, 0, 9999999999, 'tier1')""",
            (
                job_key,
                "movie:tt0816692:0:0",
                "cinejoy",
                "Light",
                "vixsrc",
                10140.0,
                json.dumps([{"resolution": 2160, "url": "https://lightspeed.st/hls/stale/1/2160p/playlist.m3u8"}]),
                json.dumps([]),
            ),
        )

    reported = {}

    async def fake_report(status=None, result=None, error=None, reports=None):
        reported["status"] = status
        reported["reports"] = reports

    job = {
        "job_key": job_key,
        "media_key": "movie:tt0816692:0:0",
        "provider": "cinejoy",
        "server": "Light",
        "audio_source": "vixsrc",
        "video_duration": 10140.0,
        "renditions": [{"resolution": 2160, "url": "https://lightspeed.st/hls/stale/1/2160p/playlist.m3u8"}],
        "audio_tracks": [],
    }
    asyncio.run(plugin_jobs._execute_job(job, AsyncMock(), fake_report))
    assert reported["status"] == "done"
    assert len(reported["reports"]) == 1
    assert captured["payload"]["video_url"] == "https://lightspeed.st/hls/fresh/1/2160p/playlist.m3u8"


def test_execute_job_retries_movy_403_with_next_proxy(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    extract_calls = []

    async def fake_extract(media_key, preferred_server=None, exclude_proxies=None):
        excl = set(exclude_proxies or ())
        extract_calls.append(excl)
        if not excl:
            return [{
                "resolution": 1080,
                "url": "https://moon.goldenkite.top/vd/bad/index.m3u8",
                "headers": {"Referer": "https://www.racz.to/"},
                "server": "miami",
                "proxy": "socks5h://tor-1:9050",
            }]
        return [{
            "resolution": 1080,
            "url": "https://moon.goldenkite.top/vd/good/index.m3u8",
            "headers": {"Referer": "https://www.racz.to/"},
            "server": "boise",
            "proxy": "socks5h://tor-2:9050",
        }]

    monkeypatch.setattr(plugin_jobs, "extract_movy_stream", fake_extract)
    monkeypatch.setattr(plugin_jobs, "resolve_vx_tracks", AsyncMock(return_value=[{"lang": "ita", "playlist": "https://vixsrc.to/a.m3u8"}]))

    measure_calls = []

    class FakeEngine:
        async def measure(self, payload, stage_callback=None):
            measure_calls.append((payload["video_url"], payload.get("video_proxy")))
            if "bad" in payload["video_url"]:
                raise RuntimeError("Client error '403 Forbidden' for url 'https://moon.goldenkite.top/vd/bad/index.m3u8'")
            return {"status": "ok", "offset": 0.5, "rate": 1.0, "video_start_time": 0.0, "audio_fingerprint": "afp"}

        async def _media_start_time(self, url, headers, proxy_override=""):
            return 0.0

    monkeypatch.setattr(plugin_jobs, "_engine", FakeEngine())

    job_key = "movy_403_retry_test_1"
    with plugin_jobs._connect_db() as conn:
        conn.execute(
            """INSERT INTO plugin_jobs (
                job_key, media_key, provider, server, audio_source, video_duration,
                renditions, audio_tracks, status, requests, net_attempts, measure_attempts,
                urls_updated_at, next_run_at, created_at, updated_at, expires_at, stage
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', 1, 0, 0, 0, 0, 0, 0, 9999999999, 'tier1')""",
            (
                job_key,
                "movie:tt0758730:0:0",
                "vidup",
                "miami",
                "vixsrc",
                5625.04,
                json.dumps([{"resolution": 1080, "url": "https://www.racz.to/"}]),
                json.dumps([]),
            ),
        )

    reported = {}

    async def fake_report(status=None, result=None, error=None, reports=None):
        reported["status"] = status
        reported["error"] = error
        reported["reports"] = reports

    job = {
        "job_key": job_key,
        "media_key": "movie:tt0758730:0:0",
        "provider": "vidup",
        "server": "miami",
        "audio_source": "vixsrc",
        "video_duration": 5625.04,
        "renditions": [{"resolution": 1080, "url": "https://www.racz.to/"}],
        "audio_tracks": [],
    }
    asyncio.run(plugin_jobs._execute_job(job, AsyncMock(), fake_report))
    assert reported["status"] == "done"
    assert len(reported["reports"]) == 1
    assert extract_calls == [set(), {"socks5h://tor-1:9050"}]
    assert measure_calls == [
        ("https://moon.goldenkite.top/vd/bad/index.m3u8", "socks5h://tor-1:9050"),
        ("https://moon.goldenkite.top/vd/good/index.m3u8", "socks5h://tor-2:9050"),
    ]



