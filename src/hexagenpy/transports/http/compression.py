"""Response compression (gzip) as a pure ASGI middleware.

::

    http = HttpApp(app, middleware=[gzip(minimum_size=500)])

Compresses when the client sends ``Accept-Encoding: gzip``, the response is not already
encoded and its media type is compressible. Whole responses below ``minimum_size`` are
sent as is; streamed responses (NDJSON, SSE) are compressed chunk by chunk with a sync
flush so each item reaches the client immediately.
"""

import zlib
from collections.abc import Callable, Iterable, MutableMapping
from typing import Any

from hexagenpy.transports.http.request import Receive
from hexagenpy.transports.http.responses import Message, Send

__all__ = ["GZipMiddleware", "gzip"]

Scope = MutableMapping[str, Any]
ASGIApp = Callable[[Scope, Receive, Send], Any]

DEFAULT_TYPES = (
    "application/json",
    "application/problem+json",
    "application/x-ndjson",
    "application/javascript",
    "application/xml",
    "image/svg+xml",
    "text/",
)


def _accepts_gzip(scope: Scope) -> bool:
    for name, value in scope.get("headers", ()):
        if name == b"accept-encoding":
            for item in value.decode("latin-1").lower().split(","):
                coding, _, params = item.strip().partition(";")
                if coding.strip() in ("gzip", "*"):
                    return params.replace(" ", "") not in ("q=0", "q=0.0", "q=0.00", "q=0.000")
    return False


class GZipMiddleware:
    def __init__(
        self,
        app: ASGIApp,
        *,
        minimum_size: int = 500,
        level: int = 6,
        media_types: Iterable[str] = DEFAULT_TYPES,
    ) -> None:
        self.app = app
        self.minimum_size = minimum_size
        self.level = level
        self.media_types = tuple(media_types)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not _accepts_gzip(scope):
            await self.app(scope, receive, send)
            return
        await self.app(scope, receive, _Responder(self, send).send)

    def compressible(self, headers: list[tuple[bytes, bytes]]) -> bool:
        media = b""
        for name, value in headers:
            if name == b"content-encoding":
                return False
            if name == b"content-type":
                media = value.split(b";", 1)[0].strip().lower()
        text = media.decode("latin-1")
        return bool(text) and any(text.startswith(t) for t in self.media_types)


class _Responder:
    """Holds ``http.response.start`` until the first body chunk decides the encoding."""

    __slots__ = ("_compressor", "_mode", "_mw", "_send", "_start")

    def __init__(self, middleware: GZipMiddleware, send: Send) -> None:
        self._mw = middleware
        self._send = send
        self._start: Message = {}
        self._mode = ""  # "" undecided, "plain" or "gzip"
        self._compressor: Any = None

    async def send(self, message: Message) -> None:
        kind = message["type"]
        if kind == "http.response.start":
            self._start = message
        elif kind != "http.response.body" or self._mode == "plain":
            await self._send(message)
        elif self._mode == "gzip":
            await self._chunk(message)
        else:
            await self._first_body(message)

    async def _first_body(self, message: Message) -> None:
        headers = list(self._start.get("headers", ()))
        small = (
            not message.get("more_body") and len(message.get("body", b"")) < self._mw.minimum_size
        )
        if small or not self._mw.compressible(headers):
            self._mode = "plain"
            await self._send(self._start)
            await self._send(message)
            return
        headers = [(k, v) for k, v in headers if k != b"content-length"]
        headers += [(b"content-encoding", b"gzip"), (b"vary", b"Accept-Encoding")]
        self._mode = "gzip"
        self._compressor = zlib.compressobj(self._mw.level, zlib.DEFLATED, 31)
        await self._send({**self._start, "headers": headers})
        await self._chunk(message)

    async def _chunk(self, message: Message) -> None:
        more = bool(message.get("more_body", False))
        data = self._compressor.compress(message.get("body", b""))
        data += self._compressor.flush(zlib.Z_SYNC_FLUSH if more else zlib.Z_FINISH)
        await self._send({"type": "http.response.body", "body": data, "more_body": more})


def gzip(
    *, minimum_size: int = 500, level: int = 6, media_types: Iterable[str] = DEFAULT_TYPES
) -> Callable[[ASGIApp], ASGIApp]:
    """Middleware factory for ``HttpApp(middleware=[...])``."""

    def factory(app: ASGIApp) -> ASGIApp:
        return GZipMiddleware(app, minimum_size=minimum_size, level=level, media_types=media_types)

    return factory
