"""``ResponseMeta``: response headers, cookies and status set from a handler.

The body still comes from the handler's typed return value (so every transport keeps
the same contract); HTTP-only details are set on the request::

    class SessionController(Controller, prefix="/session"):
        def __init__(self, request: HttpRequest) -> None:
            self.request = request

        @endpoint(http="POST /", status=201)
        async def login(self, data: Credentials) -> SessionOut:
            self.request.response.set_cookie("sid", token, max_age=3600)
            self.request.response.set_header("x-session", "new")
            ...

They apply to successful responses only; errors are rendered as Problem Details.
"""

import datetime as dt
from email.utils import format_datetime
from typing import Literal

__all__ = ["ResponseMeta", "SameSite"]

SameSite = Literal["lax", "strict", "none"]
_FORBIDDEN = frozenset("\r\n\0")
_COOKIE_FORBIDDEN = frozenset(' ;,"\\\r\n\0\t')


def _check(kind: str, value: str, forbidden: frozenset[str] = _FORBIDDEN) -> str:
    if not value or any(ch in forbidden for ch in value):
        raise ValueError(f"invalid {kind} {value!r}")
    return value


class ResponseMeta:
    """Mutable, per-request response options."""

    __slots__ = ("headers", "status")

    def __init__(self) -> None:
        self.status: int | None = None
        """Overrides the endpoint's declared success status (e.g. 200 vs 201)."""
        self.headers: list[tuple[bytes, bytes]] = []

    def set_header(self, name: str, value: str) -> None:
        """Add a response header (repeatable; CR/LF are rejected to prevent injection)."""
        _check("header name", name, _FORBIDDEN | {":", " "})
        if any(ch in _FORBIDDEN for ch in value):
            raise ValueError(f"invalid header value {value!r}")
        self.headers.append((name.lower().encode("latin-1"), value.encode("latin-1")))

    def set_cookie(
        self,
        name: str,
        value: str,
        *,
        max_age: int | None = None,
        expires: dt.datetime | None = None,
        path: str | None = "/",
        domain: str | None = None,
        secure: bool = True,
        httponly: bool = True,
        samesite: SameSite | None = "lax",
    ) -> None:
        """Set a cookie. Secure, HttpOnly and SameSite=Lax by default."""
        _check("cookie name", name, _COOKIE_FORBIDDEN | {"="})
        if value and any(ch in _COOKIE_FORBIDDEN for ch in value):
            raise ValueError(f"invalid cookie value {value!r}; encode it first")
        parts = [f"{name}={value}"]
        if max_age is not None:
            parts.append(f"Max-Age={max_age}")
        if expires is not None:
            stamp = expires if expires.tzinfo else expires.replace(tzinfo=dt.UTC)
            parts.append(f"Expires={format_datetime(stamp.astimezone(dt.UTC), usegmt=True)}")
        if path:
            parts.append(f"Path={_check('cookie path', path, _FORBIDDEN | {';'})}")
        if domain:
            parts.append(f"Domain={_check('cookie domain', domain, _COOKIE_FORBIDDEN)}")
        if secure or samesite == "none":
            parts.append("Secure")
        if httponly:
            parts.append("HttpOnly")
        if samesite is not None:
            parts.append(f"SameSite={samesite.capitalize()}")
        self.headers.append((b"set-cookie", "; ".join(parts).encode("latin-1")))

    def delete_cookie(
        self, name: str, *, path: str | None = "/", domain: str | None = None
    ) -> None:
        self.set_cookie(
            name,
            "",
            max_age=0,
            expires=dt.datetime(1970, 1, 1, tzinfo=dt.UTC),
            path=path,
            domain=domain,
        )
