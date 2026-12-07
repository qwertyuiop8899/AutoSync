import asyncio
import hashlib
import hmac
import json
import os
import re
import sqlite3
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse

from cinejoy_extractor import extract_cinejoy_stream
from fingerprints import offset_cache_key, video_source_fingerprint
from movy_extractor import MOVY_UA, extract_movy_stream, get_warp_proxy
from offset_engine import OffsetEngine
from security import resolves_publicly, valid_public_url
from vx_extractor import resolve_vx_tracks


MEDIA_KEY_REGEX = re.compile(r"^(movie|series):tt\d{5,10}:\d{1,3}:\d{1,4}$")
ALLOWED_HEADERS = {"referer", "origin", "user-agent", "cookie"}

router = APIRouter(prefix="/plugin", tags=["plugin_jobs"])

# Module-level singletons set during initialization
_db_path: Path | None = None
_engine: OffsetEngine | None = None
_worker_tasks: list[asyncio.Task] = []
_worker_stop_event: asyncio.Event | None = None


def _connect_db() -> sqlite3.Connection:
    if not _db_path:
        raise RuntimeError("plugin_jobs database not initialized")
    conn = sqlite3.connect(_db_path, timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db(db_path: Path):
    global _db_path
    _db_path = db_path
    _db_path.parent.mkdir(parents=True, exist_ok=True)
    with _connect_db() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS plugin_jobs (
                job_key           TEXT PRIMARY KEY,
                media_key         TEXT NOT NULL,
                provider          TEXT NOT NULL,
                server            TEXT NOT NULL,
                audio_source      TEXT NOT NULL DEFAULT 'vixsrc',
                video_duration    REAL NOT NULL,
                renditions        TEXT NOT NULL,
                audio_tracks      TEXT NOT NULL,
                status            TEXT NOT NULL,
                requests          INTEGER NOT NULL DEFAULT 1,
                net_attempts      INTEGER NOT NULL DEFAULT 0,
                measure_attempts  INTEGER NOT NULL DEFAULT 0,
                result            TEXT,
                last_error        TEXT,
                urls_updated_at   REAL NOT NULL,
                next_run_at       REAL NOT NULL,
                created_at        REAL NOT NULL,
                updated_at        REAL NOT NULL,
                expires_at        REAL NOT NULL,
                stage             TEXT DEFAULT 'tier1'
            )
        """)
        try:
            conn.execute("ALTER TABLE plugin_jobs ADD COLUMN stage TEXT DEFAULT 'tier1'")
        except sqlite3.OperationalError:
            pass  # column already exists
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_plugin_jobs_poll
            ON plugin_jobs(status, next_run_at, requests DESC)
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS plugin_rate (
                ip TEXT NOT NULL,
                ts REAL NOT NULL
            )
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_plugin_rate_ip
            ON plugin_rate(ip, ts)
        """)


def check_rate_limit(ip: str, limit_per_min: int = 20) -> bool:
    now = time.time()
    cutoff = now - 60.0
    with _connect_db() as conn:
        conn.execute("DELETE FROM plugin_rate WHERE ts < ?", (cutoff,))
        count = conn.execute("SELECT COUNT(*) FROM plugin_rate WHERE ip = ? AND ts >= ?", (ip, cutoff)).fetchone()[0]
        if count >= limit_per_min:
            return False
        conn.execute("INSERT INTO plugin_rate (ip, ts) VALUES (?, ?)", (ip, now))
    return True


def sanitize_headers(headers: dict | None) -> dict:
    if not isinstance(headers, dict):
        return {}
    cleaned = {}
    for k, v in headers.items():
        k_str = str(k).strip()
        if k_str.lower() in ALLOWED_HEADERS and isinstance(v, (str, int, float)):
            cleaned[k_str] = str(v).strip()[:1000]
    return cleaned


async def validate_url_security(url: str):
    if not valid_public_url(url):
        raise HTTPException(status_code=400, detail=f"URL is not a valid public HTTPS URL: {url}")
    if not await resolves_publicly(url):
        raise HTTPException(status_code=400, detail=f"URL resolves to a private or non-routable IP: {url}")


def compute_job_key(media_key: str, provider: str, audio_source: str, video_duration: float) -> str:
    raw = f"{media_key}|{provider.strip().lower()}|{audio_source.strip().lower()}|{round(video_duration, 1)}"
    return hashlib.sha1(raw.encode()).hexdigest()


# ---------------------------------------------------------------------------
# API Routes
# ---------------------------------------------------------------------------

@router.post("/jobs")
async def create_jobs(request: Request):
    prisynx_secret = os.getenv("PRISYNX_SECRET", "").strip()
    if prisynx_secret:
        key_header = request.headers.get("X-PriSynx-Key", "").strip()
        if not key_header or not hmac.compare_digest(key_header, prisynx_secret):
            raise HTTPException(status_code=401, detail="Unauthorized")

    ip = request.client.host if request.client else "127.0.0.1"
    rate_limit = int(os.getenv("PLUGIN_RATE_PER_MIN", "20"))
    if not check_rate_limit(ip, rate_limit):
        raise HTTPException(status_code=429, detail="Rate limit exceeded")

    body_bytes = await request.body()
    if len(body_bytes) > 512 * 1024:
        raise HTTPException(status_code=413, detail="Payload too large (max 512KB)")

    try:
        body = json.loads(body_bytes)
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    media_key = str(body.get("media_key") or "").strip()
    if not MEDIA_KEY_REGEX.match(media_key):
        raise HTTPException(status_code=400, detail="Invalid media_key format (expected movie:ttX:0:0 or series:ttX:S:E)")

    # Extract audio tracks from root or items
    root_audio = body.get("audio") or {}
    audio_tracks = body.get("audio_tracks") or []
    if root_audio and not audio_tracks:
        audio_tracks = [{
            "lang": "ita",
            "playlist": root_audio.get("playlist", ""),
            "key": root_audio.get("key", ""),
            "base_url": root_audio.get("base_url", ""),
            "headers": sanitize_headers(root_audio.get("headers")),
            "source": str(root_audio.get("source") or "vixsrc").strip().lower(),
        }]

    # Validate audio base_url
    for t in audio_tracks:
        b_url = t.get("base_url")
        if b_url:
            await validate_url_security(b_url)

    items = body.get("items") or []
    if len(items) > 6:
        raise HTTPException(status_code=400, detail="Too many items (max 6)")

    max_queue = int(os.getenv("PLUGIN_QUEUE_MAX", "500"))
    ttl_s = float(os.getenv("PLUGIN_JOB_TTL_S", "21600"))
    now = time.time()

    results = []

    with _connect_db() as conn:
        q_count = conn.execute("SELECT COUNT(*) FROM plugin_jobs WHERE status = 'queued'").fetchone()[0]
        if q_count >= max_queue:
            return JSONResponse(status_code=200, content={
                "items": [{"state": "rejected", "reason": "queue full"} for _ in items]
            })

        for it in items:
            provider = str(it.get("provider") or "").strip().lower()
            server = str(it.get("server") or "").strip()
            video_dur = float(it.get("video_duration") or 0.0)
            headers = sanitize_headers(it.get("headers"))
            raw_renditions = it.get("renditions") or []
            is_auto_prov = provider.startswith("movy") or provider in ("vidfast", "vidcore", "vidup", "dualsync")

            if video_dur < 30.0 or (not raw_renditions and not is_auto_prov):
                results.append({"video_duration": video_dur, "state": "rejected", "reason": "invalid duration or renditions"})
                continue

            # Validate renditions: >= 1080 and valid public URL
            valid_renditions = []
            for r in raw_renditions:
                res = int(r.get("resolution") or 0)
                u = str(r.get("url") or "").strip()
                if res >= 1080 and u:
                    await validate_url_security(u)
                    valid_renditions.append({
                        "resolution": res,
                        "url": u,
                        "headers": sanitize_headers(r.get("headers") or headers),
                    })

            is_auto_prov = provider.startswith("movy") or provider in ("vidfast", "vidcore", "vidup", "dualsync")
            if not valid_renditions and is_auto_prov:
                # Autonomous placeholder for Movy/DualSync jobs without pre-existing 1080p renditions
                valid_renditions = [{
                    "resolution": 1080,
                    "url": "https://www.racz.to/",
                    "headers": {"User-Agent": MOVY_UA, "Referer": "https://www.racz.to/"},
                }]

            if not valid_renditions:
                results.append({"video_duration": video_dur, "state": "rejected", "reason": "no renditions >= 1080"})
                continue

            audio_source = "vixsrc"
            if audio_tracks and audio_tracks[0].get("source"):
                audio_source = audio_tracks[0]["source"]

            job_key = compute_job_key(media_key, provider, audio_source, video_dur)

            # Check existing job
            row = conn.execute("SELECT status, requests, result, updated_at FROM plugin_jobs WHERE job_key = ?", (job_key,)).fetchone()
            if row:
                st, reqs, res_json, upd_at = row
                if st == "done" and res_json:
                    results.append({
                        "job_key": job_key,
                        "video_duration": video_dur,
                        "state": "done",
                        "offset": json.loads(res_json),
                    })
                    continue
                if st == "incompatible" and res_json:
                    results.append({
                        "job_key": job_key,
                        "video_duration": video_dur,
                        "state": "failed",
                        "reason": "incompatible version",
                    })
                    continue
                if st == "failed" and (now - upd_at < 86400):
                    # If it previously failed due to 403 or is a supported autonomous provider, allow retry
                    err_row = conn.execute("SELECT last_error FROM plugin_jobs WHERE job_key = ?", (job_key,)).fetchone()
                    last_err_text = str(err_row[0] or "") if err_row else ""
                    has_403_err = "403" in last_err_text
                    if not is_auto_prov and not has_403_err and reqs >= 3:
                        results.append({
                            "job_key": job_key,
                            "video_duration": video_dur,
                            "state": "failed",
                            "reason": "failed 3 times, retry in 24h",
                        })
                        continue

                # Refresh URLs and bump requests
                conn.execute("""
                    UPDATE plugin_jobs
                    SET renditions = ?, audio_tracks = ?, requests = requests + 1,
                        urls_updated_at = ?, expires_at = ?,
                        stage = CASE WHEN status = 'waiting_refresh' THEN 'tier1' ELSE stage END,
                        status = CASE WHEN status = 'waiting_refresh' THEN 'queued' ELSE status END
                    WHERE job_key = ?
                """, (json.dumps(valid_renditions), json.dumps(audio_tracks), now, now + ttl_s, job_key))

                results.append({
                    "job_key": job_key,
                    "video_duration": video_dur,
                    "state": "queued" if st == "waiting_refresh" else st,
                    "requests": reqs + 1,
                })
            else:
                conn.execute("""
                    INSERT INTO plugin_jobs (
                        job_key, media_key, provider, server, audio_source, video_duration,
                        renditions, audio_tracks, status, requests, net_attempts, measure_attempts,
                        urls_updated_at, next_run_at, created_at, updated_at, expires_at, stage
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', 1, 0, 0, ?, ?, ?, ?, ?, 'tier1')
                """, (
                    job_key, media_key, provider, server, audio_source, video_dur,
                    json.dumps(valid_renditions), json.dumps(audio_tracks),
                    now, now, now, now, now + ttl_s,
                ))
                results.append({
                    "job_key": job_key,
                    "video_duration": video_dur,
                    "state": "queued",
                    "requests": 1,
                })

    return {"items": results}


@router.get("/status")
@router.get("/jobs/status")
async def get_jobs_status(media_key: str):
    if not media_key:
        raise HTTPException(status_code=400, detail="Missing media_key")
    with _connect_db() as conn:
        rows = conn.execute("""
            SELECT job_key, provider, video_duration, status, result, last_error, updated_at, stage, requests
            FROM plugin_jobs WHERE media_key = ?
        """, (media_key,)).fetchall()

        items = []
        for r in rows:
            j_key, prov, v_dur, st, res_json, err, upd_at, stage, reqs = r
            item = {
                "job_key": j_key,
                "provider": prov,
                "video_duration": v_dur,
                "status": st,
                "stage": stage or "tier1",
                "updated_at": upd_at,
            }
            if st == "queued":
                ahead = conn.execute("""
                    SELECT COUNT(*) FROM plugin_jobs
                    WHERE status = 'queued'
                      AND (requests > ? OR (requests = ? AND updated_at > ?))
                """, (reqs, reqs, upd_at)).fetchone()[0]
                item["queue_ahead"] = ahead

            if res_json and st in ("done", "incompatible"):
                item["result"] = json.loads(res_json)
            if err:
                item["error"] = err
            items.append(item)
    return {"media_key": media_key, "items": items}


@router.get("/queue", response_class=HTMLResponse)
async def get_queue_dashboard(x_admin_key: str | None = Header(None)):
    admin_key = os.getenv("PLUGIN_ADMIN_KEY", "").strip()
    if not admin_key or not x_admin_key or not hmac.compare_digest(x_admin_key.strip(), admin_key):
        raise HTTPException(status_code=401, detail="Unauthorized")

    with _connect_db() as conn:
        rows = conn.execute("""
            SELECT job_key, media_key, provider, server, video_duration, status, stage,
                   requests, net_attempts, measure_attempts, last_error, created_at, updated_at
            FROM plugin_jobs
            ORDER BY updated_at DESC LIMIT 100
        """).fetchall()

    html = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>AutoSync Queue</title>
    <style>body{font-family:monospace;background:#111;color:#eee;padding:20px}table{width:100%;border-collapse:collapse}
    th,td{border:1px solid #333;padding:8px;text-align:left}th{background:#222}.done{color:#4ade80}.failed{color:#f87171}
    .queued{color:#facc15}.running{color:#60a5fa}</style></head><body>
    <h2>AutoSync Jobs Queue</h2>
    <table><tr><th>Job Key</th><th>Media Key</th><th>Provider</th><th>Duration</th><th>Status</th><th>Stage</th><th>Reqs</th><th>Attempts</th><th>Last Error</th><th>Updated</th></tr>"""
    for r in rows:
        j_key, m_key, prov, srv, dur, st, stg, reqs, n_att, m_att, err, cr_at, upd_at = r
        upd_str = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(upd_at))
        err_str = (err or "")[:50]
        html += f"<tr><td>{j_key[:8]}..</td><td>{m_key}</td><td>{prov}/{srv}</td><td>{dur:.1f}s</td><td class='{st}'>{st}</td><td>{stg or 'tier1'}</td><td>{reqs}</td><td>N:{n_att}/M:{m_att}</td><td>{err_str}</td><td>{upd_str}</td></tr>"
    html += "</table></body></html>"
    return HTMLResponse(content=html)


@router.post("/queue/{job_key}/retry")
async def retry_queue_job(job_key: str, x_admin_key: str | None = Header(None)):
    admin_key = os.getenv("PLUGIN_ADMIN_KEY", "").strip()
    if not admin_key or not x_admin_key or not hmac.compare_digest(x_admin_key.strip(), admin_key):
        raise HTTPException(status_code=401, detail="Unauthorized")

    now = time.time()
    with _connect_db() as conn:
        row = conn.execute("SELECT status FROM plugin_jobs WHERE job_key = ?", (job_key,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Job not found")
        conn.execute("""
            UPDATE plugin_jobs
            SET status = 'queued', stage = 'tier1', net_attempts = 0, measure_attempts = 0, next_run_at = ?, updated_at = ?
            WHERE job_key = ?
        """, (now, now, job_key))
    return {"job_key": job_key, "status": "queued"}


# ---------------------------------------------------------------------------
# Background Worker & Coordination Endpoints
# ---------------------------------------------------------------------------

def _verify_worker_auth(request: Request):
    secret = os.getenv("PRISYNX_SECRET", "").strip()
    if not secret:
        return
    header_key = request.headers.get("X-Worker-Key", "").strip()
    if not header_key or not hmac.compare_digest(header_key, secret):
        raise HTTPException(status_code=401, detail="Unauthorized worker")


@router.post("/worker/next-job")
async def worker_next_job(request: Request):
    _verify_worker_auth(request)
    job = pop_next_job()
    return {"job": job}


@router.post("/worker/stage")
async def worker_stage(request: Request):
    _verify_worker_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    job_key = str(body.get("job_key") or "").strip()
    stage = str(body.get("stage") or "").strip()
    if job_key and stage:
        update_job_stage(job_key, stage)
    return {"status": "ok"}


@router.post("/worker/complete-job")
async def worker_complete_job(request: Request):
    _verify_worker_auth(request)
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")
    job_key = str(body.get("job_key") or "").strip()
    status = str(body.get("status") or "").strip()
    if not job_key or not status:
        raise HTTPException(status_code=400, detail="Missing job_key or status")
    result = body.get("result")
    last_error = body.get("last_error") or body.get("error")
    reports = body.get("reports")
    vps_host = str(body.get("vps_host") or "").strip()
    await complete_job_record(job_key, status, result, last_error, reports, vps_host)
    return {"status": "ok"}


def pop_next_job() -> dict | None:
    now = time.time()
    with _connect_db() as conn:
        # Zombie cleanup: unstick any job running for > 300s
        conn.execute("""
            UPDATE plugin_jobs
            SET status = 'failed', last_error = 'Timeout esecuzione superato (5m)', updated_at = ?
            WHERE status = 'running' AND updated_at < ?
        """, (now, now - 300.0))

        while True:
            row = conn.execute("""
                SELECT job_key, media_key, provider, server, audio_source, video_duration,
                       renditions, audio_tracks, urls_updated_at, net_attempts, measure_attempts
                FROM plugin_jobs q
                WHERE q.status = 'queued' AND q.next_run_at <= ?
                  AND NOT EXISTS (
                      SELECT 1 FROM plugin_jobs r
                      WHERE r.media_key = q.media_key
                        AND abs(r.video_duration - q.video_duration) <= 0.25
                        AND r.status = 'running'
                  )
                ORDER BY q.requests DESC,
                         CASE q.provider
                             WHEN 'movy' THEN 1
                             WHEN 'vidfast' THEN 2
                             WHEN 'vidcore' THEN 2
                             WHEN 'vidup' THEN 2
                             WHEN 'dualsync' THEN 2
                             WHEN 'cinejoy' THEN 3
                             ELSE 4
                         END ASC,
                         q.updated_at DESC
                LIMIT 1
            """, (now,)).fetchone()

            if not row:
                return None

            j_key, m_key, prov, srv, a_src, v_dur, rends_raw, auds_raw, u_upd, n_att, m_att = row

            # Check if another provider already finished with status 'done' for this duration (within 0.25s)
            done_row = conn.execute("""
                SELECT result FROM plugin_jobs
                WHERE media_key = ? AND status = 'done'
                  AND abs(video_duration - ?) <= 0.25
                  AND result IS NOT NULL
                LIMIT 1
            """, (m_key, v_dur)).fetchone()
            if done_row and done_row[0]:
                print(f"[plugin_jobs] Reusing existing offset for {m_key} ({prov} {v_dur}s)")
                conn.execute("""
                    UPDATE plugin_jobs
                    SET status = 'done', result = ?, updated_at = ?
                    WHERE job_key = ?
                """, (done_row[0], now, j_key))
                continue

            # Check token age (>30m -> waiting_refresh)
            if (now - u_upd) > 1800:
                conn.execute("UPDATE plugin_jobs SET status = 'waiting_refresh', updated_at = ? WHERE job_key = ?", (now, j_key))
                continue

            conn.execute("UPDATE plugin_jobs SET status = 'running', stage = 'tier1', updated_at = ? WHERE job_key = ?", (now, j_key))
            return {
                "job_key": j_key,
                "media_key": m_key,
                "provider": prov,
                "server": srv,
                "audio_source": a_src,
                "video_duration": v_dur,
                "renditions": json.loads(rends_raw),
                "audio_tracks": json.loads(auds_raw),
                "net_attempts": n_att,
                "measure_attempts": m_att,
            }


def update_job_stage(job_key: str, stage_name: str):
    with _connect_db() as conn:
        conn.execute(
            "UPDATE plugin_jobs SET stage = ?, updated_at = ? WHERE job_key = ?",
            (stage_name, time.time(), job_key),
        )


async def complete_job_record(
    job_key: str,
    status: str,
    result: dict | None = None,
    last_error: str | None = None,
    reports: list[dict] | None = None,
    vps_host: str = "",
):
    offset_access = get_dual_access_token()
    now = time.time()

    if reports:
        for rep in reports:
            try:
                payload = rep.get("payload") or {}
                rend_result = rep.get("result") or {}
                await _report_to_toastflix(payload, rend_result, vps_host, offset_access)
            except Exception as r_err:
                print(f"[complete_job_record] ToastFlix reporting error: {r_err}")

    with _connect_db() as conn:
        if status in ("done", "incompatible"):
            actual_dur = None
            if result and result.get("video_duration"):
                try:
                    actual_dur = float(result["video_duration"])
                except (ValueError, TypeError):
                    actual_dur = None
            if actual_dur and actual_dur > 0:
                conn.execute("""
                    UPDATE plugin_jobs
                    SET status = ?, result = ?, video_duration = ?, updated_at = ?
                    WHERE job_key = ?
                """, (status, json.dumps(result) if result else None, actual_dur, now, job_key))
            else:
                conn.execute("""
                    UPDATE plugin_jobs
                    SET status = ?, result = ?, updated_at = ?
                    WHERE job_key = ?
                """, (status, json.dumps(result) if result else None, now, job_key))
        else:
            conn.execute("""
                UPDATE plugin_jobs
                SET status = 'failed', last_error = ?, updated_at = ?
                WHERE job_key = ?
            """, (last_error or "Unknown error", now, job_key))


async def _report_to_toastflix(payload: dict, result: dict, host: str, access_token: str):
    base_url = (host or os.getenv("TOASTFLIX_URL", os.getenv("OFFSET_API_URL", "https://toastflix.stremio-italia.eu"))).strip().rstrip("/")
    if not base_url:
        return
    api_url = f"{base_url}/dual/offset/report" if not base_url.endswith("/dual/offset") else f"{base_url}/report"

    body = {
        "access": payload.get("access") or access_token,
        "media_key": payload["media_key"],
        "resolution": payload["resolution"],
        "video_fingerprint": payload["video_fingerprint"],
        "audio_fingerprint": payload["audio_fingerprint"],
        "cache_key": payload.get("cache_key") or offset_cache_key(
            payload["media_key"], payload["resolution"], payload["video_fingerprint"], payload["audio_fingerprint"]
        ),
        "offset": result,
    }

    api_token = os.getenv("OFFSET_API_TOKEN", "")
    headers = {"Authorization": f"Bearer {api_token}"} if api_token else {}
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(api_url, json=body, headers=headers)
            if resp.status_code >= 400:
                print(f"[report_to_toastflix] ToastFlix returned {resp.status_code}: {resp.text[:200]}")
            else:
                print(f"[report_to_toastflix] Successfully reported to ToastFlix for {payload['media_key']} ({payload['resolution']}p)")
    except Exception as e:
        print(f"[report_to_toastflix] Network error reporting to ToastFlix: {e}")


def get_dual_access_token() -> str:
    raw = os.getenv("OFFSET_API_ACCESS", "").strip()
    if not raw:
        return ""
    if len(raw) == 32 and all(c in "0123456789abcdefABCDEF" for c in raw):
        return raw.lower()
    return hmac.new(raw.encode(), b"dual-remuxed", hashlib.sha256).hexdigest()[:32]


async def _execute_job(job: dict, stage_callback, report_callback, tag: str = "worker"):
    print(f"[{tag}] Processing {job['media_key']} ({job['provider']} {job['video_duration']}s)...")

    # Autonomous Movy / DualSync (Vidfast/Vidcore/Vidup) stream extraction via WARP proxy to bypass client IP-lock
    prov_lower = str(job.get("provider") or "").lower()
    is_cinejoy_job = (
        prov_lower == "cinejoy"
        or any(
            any(k in str(r.get("url") or "").lower() for k in ("lightspeed.st", "cinejoy"))
            for r in job.get("renditions") or []
        )
    )
    is_goldenkite_job = (
        prov_lower.startswith("movy")
        or prov_lower in ("vidfast", "vidcore", "vidup", "dualsync")
        or any(
            any(k in str(r.get("url") or "").lower() for k in ("goldenkite", "vividstone", "zenoak", "mildtrail", "wecollege", "racz.to", "movy.sx", "vidy.st"))
            for r in job.get("renditions") or []
        )
    )
    if is_cinejoy_job:
        try:
            fresh_renditions = await extract_cinejoy_stream(job["media_key"], preferred_server=job.get("server"))
            if fresh_renditions:
                job["renditions"] = fresh_renditions
                if fresh_renditions[0].get("server"):
                    job["server"] = fresh_renditions[0]["server"]
                print(f"[{tag}] Cinejoy extraction retrieved {len(fresh_renditions)} fresh rendition(s) for {job['media_key']}")
                if _db_path:
                    try:
                        with _connect_db() as conn:
                            conn.execute(
                                "UPDATE plugin_jobs SET renditions = ?, server = ? WHERE job_key = ?",
                                (json.dumps(fresh_renditions), job["server"], job.get("job_key", "")),
                            )
                    except Exception as db_err:
                        print(f"[{tag}] Warning updating DB with fresh Cinejoy renditions: {db_err}")
        except Exception as cinejoy_err:
            print(f"[{tag}] Cinejoy extraction warning for {job['media_key']}: {cinejoy_err}")
    elif is_goldenkite_job:
        try:
            fresh_renditions = await extract_movy_stream(job["media_key"], preferred_server=job.get("server"))
            if fresh_renditions:
                job["renditions"] = fresh_renditions
                if fresh_renditions[0].get("server"):
                    job["server"] = fresh_renditions[0]["server"]
                print(f"[{tag}] Autonomous extraction retrieved {len(fresh_renditions)} fresh rendition(s) for {job['media_key']} (provider: {job['provider']})")
                if _db_path:
                    try:
                        with _connect_db() as conn:
                            conn.execute(
                                "UPDATE plugin_jobs SET renditions = ?, server = ? WHERE job_key = ?",
                                (json.dumps(fresh_renditions), job["server"], job.get("job_key", "")),
                            )
                    except Exception as db_err:
                        print(f"[{tag}] Warning updating DB with fresh renditions: {db_err}")
        except Exception as movy_err:
            print(f"[{tag}] Autonomous extraction warning for {job['media_key']}: {movy_err}")

    # Pick highest resolution rendition as primary measurement candidate
    target_rend = sorted(job["renditions"], key=lambda r: int(r.get("resolution") or 0), reverse=True)[0]

    audio_tracks = job["audio_tracks"]
    if str(job.get("audio_source") or "").lower() in ("vx", "vixsrc") or not any(t.get("playlist") for t in audio_tracks):
        try:
            resolved = await resolve_vx_tracks(job["media_key"])
            if resolved:
                audio_tracks = resolved
                print(f"[{tag}] VX extracted {len(resolved)} fresh track(s) for {job['media_key']}")
        except Exception as vx_err:
            print(f"[{tag}] VX extraction warning for {job['media_key']}: {vx_err}")

    measure_payload = {
        "media_key": job["media_key"],
        "resolution": target_rend.get("resolution", 1080),
        "provider": job["provider"],
        "server": job["server"],
        "video_url": target_rend["url"],
        "video_audio_url": target_rend.get("audio_url") or "",
        "video_headers": target_rend.get("headers") or {},
        "video_proxy": target_rend.get("proxy") or "",
        "audio_tracks": audio_tracks,
        "audio_source": job["audio_source"],
    }

    try:
        if not _engine:
            raise RuntimeError("OffsetEngine not initialized")
        excluded_proxies: set[str] = set()
        res = None
        for m_attempt in range(3):
            try:
                res = await _engine.measure(measure_payload, stage_callback=stage_callback)
                break
            except Exception as m_err:
                if not is_goldenkite_job or "403" not in str(m_err) or m_attempt >= 2:
                    raise
                failed_proxy = target_rend.get("proxy") or get_warp_proxy()
                if failed_proxy:
                    excluded_proxies.add(failed_proxy)
                print(f"[{tag}] 403 on {job['media_key']} via {failed_proxy}, re-extracting with next proxy (attempt {m_attempt + 2}/3)...")
                retry_rends = await extract_movy_stream(
                    job["media_key"],
                    preferred_server=job.get("server"),
                    exclude_proxies=excluded_proxies,
                )
                if not retry_rends:
                    raise
                job["renditions"] = retry_rends
                target_rend = sorted(job["renditions"], key=lambda r: int(r.get("resolution") or 0), reverse=True)[0]
                if target_rend.get("server"):
                    job["server"] = target_rend["server"]
                measure_payload["resolution"] = target_rend.get("resolution", 1080)
                measure_payload["server"] = job["server"]
                measure_payload["video_url"] = target_rend["url"]
                measure_payload["video_audio_url"] = target_rend.get("audio_url") or ""
                measure_payload["video_headers"] = target_rend.get("headers") or {}
                measure_payload["video_proxy"] = target_rend.get("proxy") or ""
        status = res.get("status")
        offset_access = get_dual_access_token()

        if status == "ok":
            print(f"[{tag}] Sync OK for {job['media_key']}: offset={res.get('offset')}s, rate={res.get('rate')}")
            reports = []
            for rend in job["renditions"]:
                try:
                    r_url = rend["url"]
                    r_res = int(rend.get("resolution") or 1080)
                    r_headers = rend.get("headers") or {}
                    r_fp = video_source_fingerprint({"url": r_url, "provider": job["provider"], "server": job["server"]})
                    r_proxy = rend.get("proxy") or ""
                    r_vst = (
                        await _engine._media_start_time(r_url, r_headers, proxy_override=r_proxy)
                        if r_proxy
                        else await _engine._media_start_time(r_url, r_headers)
                    )

                    rend_result = dict(res)
                    raw_offset = res.get("offset", 0.0) - res.get("video_start_time", 0.0)
                    rend_result["offset"] = round(raw_offset + r_vst, 3)
                    rend_result["video_start_time"] = r_vst

                    report_payload = {
                        "access": offset_access,
                        "media_key": job["media_key"],
                        "resolution": r_res,
                        "video_fingerprint": r_fp,
                        "audio_fingerprint": res.get("audio_fingerprint", ""),
                        "cache_key": offset_cache_key(job["media_key"], r_res, r_fp, res.get("audio_fingerprint", "")),
                    }
                    reports.append({"payload": report_payload, "result": rend_result})
                except Exception as r_err:
                    print(f"[{tag}] Report prep error for rendition {rend.get('resolution')}: {r_err}")

            await report_callback(status="done", result=res, reports=reports)

        elif status == "incompatible" and res.get("measurements"):
            print(f"[{tag}] Sync INCOMPATIBLE for {job['media_key']}")
            r_fp = video_source_fingerprint({"url": target_rend["url"], "provider": job["provider"], "server": job["server"]})
            report_payload = {
                "access": offset_access,
                "media_key": job["media_key"],
                "resolution": int(target_rend.get("resolution") or 1080),
                "video_fingerprint": r_fp,
                "audio_fingerprint": res.get("audio_fingerprint", ""),
                "cache_key": offset_cache_key(job["media_key"], int(target_rend.get("resolution") or 1080), r_fp, res.get("audio_fingerprint", "")),
            }
            reports = [{"payload": report_payload, "result": res}]
            await report_callback(status="incompatible", result=res, reports=reports)

        else:
            err_msg = res.get("error") or "Tracce audio non correlabili"
            print(f"[{tag}] Sync inconclusive for {job['media_key']} ({job['provider']}): {err_msg}")
            await report_callback(status="failed", error=err_msg)

    except Exception as exc:
        err_msg = str(exc)[:300]
        print(f"[{tag}] Error on {job['media_key']} ({job['provider']}): {err_msg}")
        await report_callback(status="failed", error=err_msg)


async def _worker_loop(worker_id: int = 1):
    tag = f"plugin_jobs worker {worker_id}"
    master_url = os.getenv("AUTOSYNC_MASTER_URL", "").strip().rstrip("/")
    worker_key = os.getenv("PRISYNX_SECRET", "prisynx-hmac-secure-2026").strip()

    if master_url:
        print(f"[{tag}] Worker started in REMOTE mode -> connected to {master_url}")
        headers = {"X-Worker-Key": worker_key}
        async with httpx.AsyncClient(timeout=30.0) as client:
            while _worker_stop_event and not _worker_stop_event.is_set():
                try:
                    resp = await client.post(f"{master_url}/plugin/worker/next-job", headers=headers)
                    if resp.status_code != 200:
                        print(f"[{tag}] Master returned status {resp.status_code}: {resp.text[:100]}")
                        await asyncio.sleep(5.0)
                        continue

                    data = resp.json()
                    job = data.get("job")
                    if not job:
                        await asyncio.sleep(2.0)
                        continue

                    job_key = job["job_key"]

                    async def _remote_stage(stage_name: str):
                        try:
                            await client.post(
                                f"{master_url}/plugin/worker/stage",
                                json={"job_key": job_key, "stage": stage_name},
                                headers=headers,
                            )
                        except Exception as s_err:
                            print(f"[{tag}] Error sending stage '{stage_name}': {s_err}")

                    async def _remote_report(status: str, result: dict = None, error: str = None, reports: list = None):
                        payload = {
                            "job_key": job_key,
                            "status": status,
                            "result": result,
                            "last_error": error,
                            "reports": reports or [],
                            "vps_host": job.get("vpsHost", ""),
                        }
                        for attempt in range(3):
                            try:
                                r = await client.post(
                                    f"{master_url}/plugin/worker/complete-job",
                                    json=payload,
                                    headers=headers,
                                )
                                if r.status_code == 200:
                                    break
                                print(f"[{tag}] complete-job attempt {attempt + 1} status {r.status_code}")
                            except Exception as c_err:
                                print(f"[{tag}] complete-job attempt {attempt + 1} error: {c_err}")
                            await asyncio.sleep(2.0)

                    await _execute_job(job, stage_callback=_remote_stage, report_callback=_remote_report, tag=tag)

                except Exception as loop_err:
                    print(f"[{tag}] Unexpected loop error: {loop_err}")
                    await asyncio.sleep(2.0)
    else:
        print(f"[{tag}] Worker started in LOCAL MASTER mode")
        while _worker_stop_event and not _worker_stop_event.is_set():
            try:
                job = pop_next_job()
                if not job:
                    await asyncio.sleep(2.0)
                    continue

                job_key = job["job_key"]

                async def _local_stage(stage_name: str):
                    try:
                        update_job_stage(job_key, stage_name)
                    except Exception as s_err:
                        print(f"[{tag}] Error setting stage '{stage_name}': {s_err}")

                async def _local_report(status: str, result: dict = None, error: str = None, reports: list = None):
                    await complete_job_record(
                        job_key=job_key,
                        status=status,
                        result=result,
                        last_error=error,
                        reports=reports,
                        vps_host=job.get("vpsHost", ""),
                    )

                await _execute_job(job, stage_callback=_local_stage, report_callback=_local_report, tag=tag)

            except Exception as loop_err:
                print(f"[{tag}] Unexpected loop error: {loop_err}")
                await asyncio.sleep(2.0)


def start_worker(engine: OffsetEngine, db_path: Path):
    global _engine, _worker_tasks, _worker_stop_event
    init_db(db_path)
    _engine = engine
    _worker_stop_event = asyncio.Event()
    worker_count = int(os.getenv("AUTOSYNC_WORKERS", "2"))
    _worker_tasks = [asyncio.create_task(_worker_loop(i + 1)) for i in range(worker_count)]


async def stop_worker():
    global _worker_tasks, _worker_stop_event
    if _worker_stop_event:
        _worker_stop_event.set()
    if _worker_tasks:
        for t in _worker_tasks:
            try:
                await asyncio.wait_for(t, timeout=5.0)
            except Exception:
                t.cancel()
        _worker_tasks = []
