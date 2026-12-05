"""Selective GZip ASGI middleware and cache-aware StaticFiles for fast SPA delivery.

Why selective instead of Starlette's stock GZipMiddleware:
- MJPEG camera streams (``multipart/x-mixed-replace``) and SSE (``text/event-stream``)
  are live streams that MUST pass straight through without compression buffering.
- Pre-compressed binary assets (PNG, JPEG, WebP, WOFF2, MP4, 3MF, ZIP) waste CPU
  on Raspberry Pi if re-compressed.
- Content-hashed Vite bundles under ``/assets`` and self-hosted ``/fonts`` are safe
  to cache forever (``immutable``), while ``index.html`` stays ``no-cache`` so
  updates take effect immediately.
"""

from __future__ import annotations

import zlib
from typing import Any

from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_COMPRESSIBLE_TYPES = frozenset(
    {
        "text/html",
        "text/css",
        "text/javascript",
        "text/plain",
        "application/javascript",
        "application/json",
        "application/manifest+json",
        "image/svg+xml",
    }
)


class CachedStaticFiles(StaticFiles):
    """StaticFiles mount that stamps a ``Cache-Control`` header on 200 responses."""

    def __init__(self, *args: Any, cache_control: str, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.cache_control = cache_control

    async def get_response(self, path: str, scope: Scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200 and "cache-control" not in response.headers:
            response.headers["Cache-Control"] = self.cache_control
        return response


class SelectiveGZipMiddleware:
    """Pure-ASGI GZip middleware that compresses only text/JS/CSS/JSON responses."""

    def __init__(self, app: ASGIApp, minimum_size: int = 500, compresslevel: int = 5) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        if scope.get("method") not in ("GET", "POST", "PUT", "PATCH"):
            await self.app(scope, receive, send)
            return

        req_headers = Headers(scope=scope)
        if "gzip" not in req_headers.get("accept-encoding", "").lower():
            await self.app(scope, receive, send)
            return

        responder = _SelectiveGZipResponder(
            self.app,
            minimum_size=self.minimum_size,
            compresslevel=self.compresslevel,
        )
        await responder(scope, receive, send)


class _SelectiveGZipResponder:
    def __init__(self, app: ASGIApp, minimum_size: int, compresslevel: int) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.compresslevel = compresslevel
        self.send: Send | None = None
        self.initial_message: Message | None = None
        self.started = False
        self.compress = False
        self.compressor: Any = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.send = send
        await self.app(scope, receive, self.send_with_gzip)

    async def send_with_gzip(self, message: Message) -> None:
        assert self.send is not None
        msg_type = message["type"]

        if msg_type == "http.response.start":
            status = message.get("status", 200)
            headers = Headers(raw=message.get("headers", []))
            content_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            already_encoded = "content-encoding" in headers

            should_compress = status == 200 and not already_encoded and content_type in _COMPRESSIBLE_TYPES
            if should_compress and "content-length" in headers:
                try:
                    if int(headers["content-length"]) < self.minimum_size:
                        should_compress = False
                except ValueError:
                    pass

            if not should_compress:
                # Zero-copy pass-through for MJPEG streams, SSE, images, binary files, small payloads.
                self.started = True
                self.compress = False
                await self.send(message)
                return

            # Defer emitting start until first body chunk so tiny unknown-length
            # responses can still skip compression cleanly.
            self.initial_message = message
            self.compress = True
            return

        if msg_type == "http.response.body":
            if not self.compress:
                await self.send(message)
                return

            body: bytes = message.get("body", b"")
            more_body: bool = message.get("more_body", False)

            if not self.started:
                assert self.initial_message is not None
                if not more_body and len(body) < self.minimum_size:
                    # Single small body — send uncompressed with original headers.
                    self.started = True
                    self.compress = False
                    await self.send(self.initial_message)
                    await self.send(message)
                    return

                headers = MutableHeaders(raw=self.initial_message["headers"])
                headers["Content-Encoding"] = "gzip"
                headers.add_vary_header("Accept-Encoding")
                if "content-length" in headers:
                    del headers["content-length"]

                self.compressor = zlib.compressobj(level=self.compresslevel, wbits=31)
                self.started = True

                if not more_body:
                    compressed = self.compressor.compress(body) + self.compressor.flush()
                    headers["Content-Length"] = str(len(compressed))
                    await self.send(self.initial_message)
                    await self.send({"type": "http.response.body", "body": compressed, "more_body": False})
                    return

                await self.send(self.initial_message)
                compressed = self.compressor.compress(body) if body else b""
                if compressed:
                    await self.send({"type": "http.response.body", "body": compressed, "more_body": True})
                return

            # Subsequent body chunks in streaming compressible response
            assert self.compressor is not None
            if more_body:
                compressed = self.compressor.compress(body) if body else b""
                if compressed:
                    await self.send({"type": "http.response.body", "body": compressed, "more_body": True})
            else:
                compressed = (self.compressor.compress(body) if body else b"") + self.compressor.flush()
                await self.send({"type": "http.response.body", "body": compressed, "more_body": False})
            return

        await self.send(message)
