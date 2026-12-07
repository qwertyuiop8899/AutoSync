import asyncio
import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from cinejoy_extractor import (
    _parse_master_renditions,
    _sort_servers,
    cinejoy_headers,
    extract_cinejoy_stream,
)
from offset_engine import OffsetEngine


def test_sort_servers_prefers_4k_and_preferred():
    servers = [
        {"name": "Nebula", "status": "ok", "4k": False},
        {"name": "Light", "status": "ok", "4k": True},
        {"name": "Dead", "status": "down", "4k": True},
        {"name": "Sirius", "status": "ok", "4k": True},
    ]
    ordered = _sort_servers(servers, preferred_server="Sirius")
    assert [s["name"] for s in ordered] == ["Sirius", "Light", "Nebula"]


def test_parse_master_renditions_extracts_4k_and_1080p():
    master = (
        "#EXTM3U\n"
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="ENG",LANGUAGE="en",DEFAULT=YES,URI="audio-en/playlist.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=12000000,RESOLUTION=3840x2160,AUDIO="audio"\n'
        "2160p/playlist.m3u8\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080,AUDIO="audio"\n'
        "1080p/playlist.m3u8\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720,AUDIO="audio"\n'
        "720p/playlist.m3u8\n"
    )
    rends = _parse_master_renditions(master, "https://lightspeed.st/hls/abc/1/master.m3u8")
    assert rends == [
        {"resolution": 2160, "url": "https://lightspeed.st/hls/abc/1/2160p/playlist.m3u8", "audio_url": "https://lightspeed.st/hls/abc/1/audio-en/playlist.m3u8"},
        {"resolution": 1080, "url": "https://lightspeed.st/hls/abc/1/1080p/playlist.m3u8", "audio_url": "https://lightspeed.st/hls/abc/1/audio-en/playlist.m3u8"},
    ]


def test_offset_engine_routes_lightspeed_via_warp_with_cinejoy_headers(monkeypatch):
    captured = {}

    class FakeClient:
        def __init__(self, **kwargs):
            captured["proxy"] = kwargs.get("proxy")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            captured["headers"] = dict(headers or {})
            return httpx.Response(200, text="#EXTM3U", request=httpx.Request("GET", url))

    monkeypatch.setattr("offset_engine.httpx.AsyncClient", FakeClient)
    monkeypatch.setattr("offset_engine.resolves_publicly", AsyncMock(return_value=True))

    engine = OffsetEngine(warp_proxy="socks5://warp:1080")
    resp = asyncio.run(engine._get("https://lightspeed.st/hls/test/1/master.m3u8", {}))
    assert resp.status_code == 200
    assert captured["proxy"] == "socks5://warp:1080"
    assert captured["headers"]["Origin"] == "https://cinejoy.pk"
    assert captured["headers"]["Referer"] == "https://cinejoy.pk/"


def test_offset_engine_retries_cinejoy_404_via_warp(monkeypatch):
    calls = []

    class FakeClient:
        def __init__(self, **kwargs):
            self.proxy = kwargs.get("proxy")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            calls.append(self.proxy)
            status = 404 if self.proxy is None else 200
            return httpx.Response(status, text="#EXTM3U", request=httpx.Request("GET", url))

    monkeypatch.setattr("offset_engine.httpx.AsyncClient", FakeClient)
    monkeypatch.setattr("offset_engine.resolves_publicly", AsyncMock(return_value=True))

    engine = OffsetEngine(warp_proxy="socks5://warp:1080")
    resp = asyncio.run(
        engine._get(
            "https://nebula.bright67.online/hls/test/master.m3u8",
            {"Referer": "https://cinejoy.pk/"},
        )
    )
    assert resp.status_code == 200
    assert calls == [None, "socks5://warp:1080"]


def test_extract_cinejoy_stream_mocked(monkeypatch):
    master = (
        "#EXTM3U\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=15000000,RESOLUTION=3840x2160\n"
        "2160p/playlist.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=1920x1080\n"
        "1080p/playlist.m3u8\n"
    )
    monkeypatch.setattr(
        "cinejoy_extractor.parse_media_key",
        AsyncMock(return_value=(True, 157336, "tt0816692", 0, 0, "Interstellar", "2014")),
    )

    class FakeClient:
        def __init__(self, **kwargs):
            self.proxy = kwargs.get("proxy")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            if url.endswith("/servers"):
                return httpx.Response(
                    200,
                    json={"servers": [{"name": "Light", "status": "ok", "4k": True}]},
                    request=httpx.Request("GET", url),
                )
            if "enc-cinejoy" in url:
                return httpx.Response(
                    200,
                    json={"result": {"data": "AQID", "state": {"k": "v"}}},
                    request=httpx.Request("GET", url),
                )
            if "lightspeed.st" in url:
                assert self.proxy == "socks5://warp:1080"
                return httpx.Response(200, text=master, request=httpx.Request("GET", url))
            raise AssertionError(f"Unexpected GET {url}")

        async def post(self, url, content=None, json=None, headers=None):
            if url.endswith("/g"):
                return httpx.Response(200, content=b"sealed", request=httpx.Request("POST", url))
            if "dec-cinejoy" in url:
                return httpx.Response(
                    200,
                    json={
                        "result": {
                            "data": {
                                "stream": [{"playlist": "https://lightspeed.st/hls/id1/1/master.m3u8"}]
                            }
                        }
                    },
                    request=httpx.Request("POST", url),
                )
            raise AssertionError(f"Unexpected POST {url}")

    monkeypatch.setattr("cinejoy_extractor.httpx.AsyncClient", FakeClient)
    rends = asyncio.run(
        extract_cinejoy_stream("movie:tt0816692:0:0", preferred_server="Light", warp_proxy="socks5://warp:1080")
    )
    assert len(rends) == 2
    assert rends[0]["resolution"] == 2160
    assert rends[0]["server"] == "Light"
    assert rends[0]["headers"] == cinejoy_headers()
