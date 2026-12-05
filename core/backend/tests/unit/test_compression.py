"""Unit tests for SelectiveGZipMiddleware and CachedStaticFiles."""

from __future__ import annotations

import gzip
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.testclient import TestClient

from backend.app.core.compression import CachedStaticFiles, SelectiveGZipMiddleware


def _make_app(tmp_path: Path) -> FastAPI:
    app = FastAPI()
    app.add_middleware(SelectiveGZipMiddleware, minimum_size=500, compresslevel=5)

    (tmp_path / "app-abc123.js").write_text("console.log('hello');\n" * 100, encoding="utf-8")
    (tmp_path / "logo.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 1000)
    app.mount(
        "/assets",
        CachedStaticFiles(directory=tmp_path, cache_control="public, max-age=31536000, immutable"),
        name="assets",
    )

    @app.get("/api/large-json")
    async def large_json():
        return JSONResponse({"items": [{"id": i, "name": f"printer-{i}"} for i in range(60)]})

    @app.get("/api/small-json")
    async def small_json():
        return JSONResponse({"ok": True})

    @app.get("/api/camera/stream")
    async def camera_stream():
        async def _gen():
            yield b"--frame\r\nContent-Type: image/jpeg\r\n\r\n" + b"\xff\xd8" + b"0" * 1000 + b"\xff\xd9\r\n"

        return StreamingResponse(_gen(), media_type="multipart/x-mixed-replace; boundary=frame")

    @app.get("/api/binary")
    async def binary():
        return Response(content=b"\x50\x4b\x03\x04" + b"A" * 2000, media_type="application/octet-stream")

    return app


def test_js_asset_is_gzipped_and_immutable_cached(tmp_path: Path):
    client = TestClient(_make_app(tmp_path))
    resp = client.get("/assets/app-abc123.js", headers={"Accept-Encoding": "gzip"})
    assert resp.status_code == 200
    assert resp.headers.get("content-encoding") == "gzip"
    assert resp.headers.get("cache-control") == "public, max-age=31536000, immutable"
    assert "Accept-Encoding" in resp.headers.get("vary", "")
    assert "console.log('hello');" in resp.text


def test_png_asset_is_not_gzipped_but_cached(tmp_path: Path):
    client = TestClient(_make_app(tmp_path))
    resp = client.get("/assets/logo.png", headers={"Accept-Encoding": "gzip"})
    assert resp.status_code == 200
    assert resp.headers.get("content-encoding") is None
    assert resp.headers.get("cache-control") == "public, max-age=31536000, immutable"


def test_large_json_is_gzipped_and_small_json_is_not(tmp_path: Path):
    client = TestClient(_make_app(tmp_path))
    large = client.get("/api/large-json", headers={"Accept-Encoding": "gzip"})
    assert large.status_code == 200
    assert large.headers.get("content-encoding") == "gzip"
    assert len(large.json()["items"]) == 60

    small = client.get("/api/small-json", headers={"Accept-Encoding": "gzip"})
    assert small.status_code == 200
    assert small.headers.get("content-encoding") is None
    assert small.json() == {"ok": True}


def test_mjpeg_stream_and_binary_bypass_gzip(tmp_path: Path):
    client = TestClient(_make_app(tmp_path))
    stream = client.get("/api/camera/stream", headers={"Accept-Encoding": "gzip"})
    assert stream.status_code == 200
    assert stream.headers.get("content-encoding") is None
    assert b"--frame" in stream.content

    binary = client.get("/api/binary", headers={"Accept-Encoding": "gzip"})
    assert binary.status_code == 200
    assert binary.headers.get("content-encoding") is None
    assert len(binary.content) == 2004


def test_no_accept_encoding_returns_uncompressed(tmp_path: Path):
    client = TestClient(_make_app(tmp_path))
    resp = client.get("/api/large-json", headers={"Accept-Encoding": "identity"})
    assert resp.status_code == 200
    assert resp.headers.get("content-encoding") is None
    assert len(resp.json()["items"]) == 60
