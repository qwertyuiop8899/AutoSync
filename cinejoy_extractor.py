import base64
import logging
import re
import urllib.parse
from urllib.parse import urljoin

import httpx

from movy_extractor import MOVY_UA, get_warp_proxy, parse_media_key

logger = logging.getLogger(__name__)

CINEJOY_API = "https://api.wing.st"
CINEJOY_ORIGIN = "https://cinejoy.pk"
ENCDEC_API = "https://enc-dec.app/api"


def cinejoy_headers() -> dict[str, str]:
    """Return HTTP headers expected by Cinejoy API and video CDNs."""
    return {
        "User-Agent": MOVY_UA,
        "Accept": "*/*",
        "Origin": CINEJOY_ORIGIN,
        "Referer": f"{CINEJOY_ORIGIN}/",
    }


def _b64url_decode(data: str) -> bytes:
    b64 = data.replace("-", "+").replace("_", "/")
    b64 += "=" * (-len(b64) % 4)
    return base64.b64decode(b64)


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _sort_servers(servers: list[dict], preferred_server: str | None) -> list[dict]:
    preferred = (preferred_server or "").strip().lower()

    def sort_key(srv: dict) -> tuple:
        name = str(srv.get("name") or srv.get("server") or "").strip()
        low = name.lower()
        pref_rank = 0 if preferred and (low == preferred or preferred in low) else 1
        is_4k = 0 if (srv.get("4k") is True or str(srv.get("4k")).lower() == "true") else 1
        premium = 0 if any(k in low for k in ("light", "sirius")) else 1
        return (pref_rank, is_4k, premium, low)

    ok_servers = [s for s in servers if str(s.get("status") or "").lower() == "ok" and (s.get("name") or s.get("server"))]
    return sorted(ok_servers, key=sort_key)


def _parse_audio_tracks(master_text: str, master_url: str) -> dict[str, str]:
    """Extract default/preferred audio playlist URI per AUDIO group-id from master m3u8."""
    groups: dict[str, list[tuple[int, str]]] = {}
    for raw in master_text.splitlines():
        line = raw.strip()
        if not line.startswith("#EXT-X-MEDIA:"):
            continue
        if "TYPE=AUDIO" not in line.upper():
            continue
        grp_m = re.search(r'GROUP-ID="([^"]+)"', line, re.IGNORECASE)
        uri_m = re.search(r'URI="([^"]+)"', line, re.IGNORECASE)
        if not grp_m or not uri_m:
            continue
        lang_m = re.search(r'LANGUAGE="([^"]+)"', line, re.IGNORECASE)
        is_def = "DEFAULT=YES" in line.upper()
        lang = (lang_m.group(1) if lang_m else "").lower()
        prio = 0 if is_def else (1 if lang.startswith("en") else 2)
        groups.setdefault(grp_m.group(1), []).append((prio, urljoin(master_url, uri_m.group(1))))
    return {grp: min(cands, key=lambda x: x[0])[1] for grp, cands in groups.items()}


def _parse_master_renditions(master_text: str, master_url: str) -> list[dict]:
    """Parse HLS master playlist into 2160p/1080p/720p renditions (plus demuxed audio_url if present)."""
    if "#EXT-X-STREAM-INF" not in master_text:
        if "#EXTINF" in master_text:
            return [{"resolution": 1080, "url": master_url, "audio_url": ""}]
        return []

    audio_groups = _parse_audio_tracks(master_text, master_url)
    variants: dict[int, tuple[int, str, str]] = {}
    lines = master_text.splitlines()
    for i, raw in enumerate(lines):
        line = raw.strip()
        if not line.startswith("#EXT-X-STREAM-INF:"):
            continue
        if i + 1 >= len(lines):
            continue
        uri = lines[i + 1].strip()
        if not uri or uri.startswith("#"):
            continue

        res_m = re.search(r"RESOLUTION=\s*\d+x(\d+)", line, re.IGNORECASE)
        bw_m = re.search(r"BANDWIDTH=\s*(\d+)", line, re.IGNORECASE)
        aud_m = re.search(r'AUDIO="([^"]+)"', line, re.IGNORECASE)
        height = int(res_m.group(1)) if res_m else 0
        bw = int(bw_m.group(1)) if bw_m else 0
        audio_url = audio_groups.get(aud_m.group(1), "") if aud_m else ""

        if height >= 2000:
            q = 2160
        elif height >= 1000:
            q = 1080
        elif height >= 700:
            q = 720
        else:
            continue

        abs_url = urljoin(master_url, uri)
        prev = variants.get(q)
        if prev is None or bw > prev[0]:
            variants[q] = (bw, abs_url, audio_url)

    out = [{"resolution": q, "url": url, "audio_url": aud} for q, (_, url, aud) in variants.items() if q in (2160, 1080)]
    if not out and 720 in variants:
        out = [{"resolution": 720, "url": variants[720][1], "audio_url": variants[720][2]}]
    out.sort(key=lambda r: r["resolution"], reverse=True)
    return out


async def _fetch_master_text(url: str, headers: dict[str, str], warp_proxy: str | None) -> str:
    """Fetch master m3u8, routing lightspeed.st via WARP and falling back to WARP on 403/404."""
    use_warp_first = "lightspeed.st" in url.lower()
    if use_warp_first and warp_proxy:
        async with httpx.AsyncClient(proxy=warp_proxy, timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            return resp.text

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        resp = await client.get(url, headers=headers)
        if resp.status_code in (403, 404) and warp_proxy:
            async with httpx.AsyncClient(proxy=warp_proxy, timeout=20.0, follow_redirects=True) as wclient:
                wresp = await wclient.get(url, headers=headers)
                wresp.raise_for_status()
                return wresp.text
        resp.raise_for_status()
        return resp.text


async def extract_cinejoy_stream(
    media_key: str,
    preferred_server: str | None = None,
    warp_proxy: str | None = None,
) -> list[dict]:
    """
    Autonomously extract fresh Cinejoy stream renditions (including Light 4K via WARP).
    Returns list of rendition dicts:
    [{"resolution": quality, "url": stream_url, "headers": headers, "server": server}, ...]
    """
    proxy = warp_proxy or get_warp_proxy()
    is_movie, tmdb_id, imdb_id, season, episode, title, year = await parse_media_key(media_key)
    headers = cinejoy_headers()

    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        srv_resp = await client.get(f"{CINEJOY_API}/servers", headers=headers)
        srv_resp.raise_for_status()
        servers = _sort_servers((srv_resp.json() or {}).get("servers") or [], preferred_server)
        if not servers:
            raise RuntimeError("No active Cinejoy servers available")

        all_renditions: list[dict] = []
        have_qualities: set[int] = set()

        for srv in servers:
            if 2160 in have_qualities and 1080 in have_qualities:
                break

            server_name = str(srv.get("name") or srv.get("server") or "").strip()
            params = {
                "title": title,
                "type": "movie" if is_movie else "series",
                "year": year,
                "imdb": imdb_id,
                "tmdb": str(tmdb_id),
                "server": server_name,
            }
            if not is_movie:
                params["season"] = str(season)
                params["episode"] = str(episode)

            try:
                target_url = f"{CINEJOY_API}/?{urllib.parse.urlencode(params)}"
                enc_url = f"{ENCDEC_API}/enc-cinejoy?url={urllib.parse.quote(target_url, safe='')}"
                enc_resp = await client.get(enc_url, headers={"User-Agent": MOVY_UA})
                enc_resp.raise_for_status()
                sealed = (enc_resp.json() or {}).get("result") or {}
                if not sealed.get("data") or "state" not in sealed:
                    continue

                wing_resp = await client.post(
                    f"{CINEJOY_API}/g",
                    content=_b64url_decode(sealed["data"]),
                    headers={**headers, "Content-Type": "text/plain;charset=UTF-8"},
                )
                wing_resp.raise_for_status()

                dec_resp = await client.post(
                    f"{ENCDEC_API}/dec-cinejoy",
                    json={"text": _b64url_encode(wing_resp.content), "state": sealed["state"]},
                    headers={"Content-Type": "application/json", "User-Agent": MOVY_UA},
                )
                dec_resp.raise_for_status()
                opened = (dec_resp.json() or {}).get("result") or {}
                streams = ((opened.get("data") or {}).get("stream")) or []
            except Exception as exc:
                logger.debug("Cinejoy server %s extraction failed: %s", server_name, exc)
                continue

            for node in streams:
                playlist_url = str((node or {}).get("playlist") or "").strip()
                if not playlist_url.startswith(("http://", "https://")):
                    continue
                try:
                    master_text = await _fetch_master_text(playlist_url, headers, proxy)
                    rends = _parse_master_renditions(master_text, playlist_url)
                except Exception as exc:
                    logger.debug("Cinejoy playlist %s failed: %s", playlist_url, exc)
                    continue

                for r in rends:
                    q = r["resolution"]
                    if q in have_qualities:
                        continue
                    have_qualities.add(q)
                    all_renditions.append({
                        "resolution": q,
                        "url": r["url"],
                        "audio_url": r.get("audio_url") or "",
                        "headers": dict(headers),
                        "server": server_name,
                    })

            if any(r["resolution"] >= 1080 for r in all_renditions):
                break

    if not all_renditions:
        raise RuntimeError(f"No working Cinejoy streams found for {media_key}")

    all_renditions.sort(key=lambda r: r["resolution"], reverse=True)
    return all_renditions
