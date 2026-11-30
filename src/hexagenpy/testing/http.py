"""``HttpTestClient``: in-process HTTP client for an ASGI app (no sockets, no extra deps).

::

    async with HttpTestClient(HttpApp(app)) as client:
        response = await client.post("/orders", json={"customer": "ACME", "lines": [...]})
        assert response.status == 201
        assert response.json()["id"] == 1
"""

import asyncio
import json as jsonlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Self
from urllib.parse import urlencode

import msgspec

from hexagenpy.transports.http.asgi import ASGIApp
from hexagenpy.transports.http.responses import Message

__all__ = ["FileSpec", "HttpTestClient", "TestResponse", "encode_multipart"]

FileSpec = tuple[str, bytes] | tuple[str, bytes, str]
"""``(filename, content)`` or ``(filename, content, content_type)``."""


def encode_multipart(
    data: Mapping[str, str | list[str]], files: Mapping[str, FileSpec | list[FileSpec]]
) -> tuple[bytes, str]:
    """Encode fields and files as ``multipart/form-data``; returns (body, content type)."""
    boundary = uuid.uuid4().hex
    crlf = b"\r\n"
    out: list[bytes] = []
    for name, values in data.items():
        for value in [values] if isinstance(values, str) else values:
            out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'.encode())
            out.append(crlf + crlf + value.encode() + crlf)
    for name, specs in files.items():
        for spec in specs if isinstance(specs, list) else [specs]:
            filename, content = spec[0], spec[1]
            media = spec[2] if len(spec) == 3 else "application/octet-stream"
            disposition = f'form-data; name="{name}"; filename="{filename}"'
            head = f"--{boundary}\r\nContent-Disposition: {disposition}\r\nContent-Type: {media}"
            out.append(head.encode() + crlf + crlf + content + crlf)
    out.append(f"--{boundary}--".encode() + crlf)
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


@dataclass(frozen=True, slots=True)
class TestResponse:
    __test__ = False

    status: int
    headers: Mapping[str, str]
    content: bytes
    raw_headers: tuple[tuple[str, str], ...] = ()

    def header_list(self, name: str) -> list[str]:
        """Every value of a repeatable header (e.g. ``set-cookie``)."""
        return [value for key, value in self.raw_headers if key == name.lower()]

    @property
    def text(self) -> str:
        return self.content.decode()

    def json(self) -> Any:
        return jsonlib.loads(self.content)

    def lines(self) -> list[Any]:
        """Decode an NDJSON (streaming) body."""
        return [jsonlib.loads(line) for line in self.content.splitlines() if line]


class HttpTestClient:
    """Drives the ASGI app directly, running its lifespan on enter/exit."""

    __test__ = False

    def __init__(self, app: ASGIApp, *, base_headers: Mapping[str, str] | None = None) -> None:
        self.app = app
        self.base_headers = dict(base_headers or {})
        self._to_app: asyncio.Queue[Message] = asyncio.Queue()
        self._from_app: asyncio.Queue[Message] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> Self:
        scope = {"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}
        self._task = asyncio.create_task(self.app(scope, self._to_app.get, self._from_app.put))
        await self._event("startup")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self._event("shutdown")
        if self._task is not None:
            await self._task

    async def _event(self, event: str) -> None:
        await self._to_app.put({"type": f"lifespan.{event}"})
        reply = await self._from_app.get()
        if reply["type"] == f"lifespan.{event}.failed":
            raise RuntimeError(f"lifespan {event} failed: {reply.get('message')}")

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        content: bytes | None = None,
        data: Mapping[str, str | list[str]] | None = None,
        files: Mapping[str, FileSpec | list[FileSpec]] | None = None,
        query: Mapping[str, str | list[str]] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> TestResponse:
        all_headers = {**self.base_headers, **(headers or {})}
        body = content or b""
        if json is not None:
            body = msgspec.json.encode(json)
            all_headers.setdefault("content-type", "application/json")
        elif files is not None:
            body, content_type = encode_multipart(data or {}, files)
            all_headers.setdefault("content-type", content_type)
        elif data is not None:
            body = urlencode(data, doseq=True).encode()
            all_headers.setdefault("content-type", "application/x-www-form-urlencoded")
        if body:
            all_headers["content-length"] = str(len(body))
        path, _, raw_query = path.partition("?")
        if query:
            raw_query = urlencode(query, doseq=True)
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "root_path": "",
            "query_string": raw_query.encode(),
            "headers": [
                (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in all_headers.items()
            ],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
            "state": {},
        }
        return await _call(self.app, scope, body)

    async def get(self, path: str, **kwargs: Any) -> TestResponse:
        return await self.request("GET", path, **kwargs)

    async def post(self, path: str, **kwargs: Any) -> TestResponse:
        return await self.request("POST", path, **kwargs)

    async def put(self, path: str, **kwargs: Any) -> TestResponse:
        return await self.request("PUT", path, **kwargs)

    async def patch(self, path: str, **kwargs: Any) -> TestResponse:
        return await self.request("PATCH", path, **kwargs)

    async def delete(self, path: str, **kwargs: Any) -> TestResponse:
        return await self.request("DELETE", path, **kwargs)


async def _call(app: ASGIApp, scope: dict[str, Any], body: bytes) -> TestResponse:
    received = False
    status = 0
    headers: dict[str, str] = {}
    raw: list[tuple[str, str]] = []
    chunks: list[bytes] = []

    async def receive() -> Message:
        nonlocal received
        if received:
            return {"type": "http.disconnect"}
        received = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: Message) -> None:
        nonlocal status
        if message["type"] == "http.response.start":
            status = message["status"]
            for key, value in message.get("headers", []):
                name = key.decode("latin-1").lower()
                text = value.decode("latin-1")
                headers[name] = f"{headers[name]}, {text}" if name in headers else text
                raw.append((name, text))
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    await app(scope, receive, send)
    return TestResponse(status, headers, b"".join(chunks), tuple(raw))
