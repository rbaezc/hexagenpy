"""HTTP authentication: bearer tokens and API keys.

Endpoints opt in with ``@endpoint(..., auth=True)`` (any scheme) or
``auth="bearer"`` (specific schemes). The schemes are configured on the transport::

    async def verify_token(token: str, request: HttpRequest) -> User | None:
        return await users.by_token(token)          # None -> 401 invalid_credentials

    http = HttpApp(app, security=[
        Bearer(verify_token),
        ApiKey(static_api_keys({"k-123": "billing-bot"}), header="x-api-key"),
    ])

The value returned by ``verify`` becomes ``RequestContext.principal``. ``verify`` may be
sync or async; it can raise ``PermissionDenied`` (or any domain error) to reject the call.
"""

import hmac
import inspect
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal

from hexagenpy.errors import ConfigurationError
from hexagenpy.transports.http.request import HttpError, HttpRequest

__all__ = [
    "ApiKey",
    "Bearer",
    "SecurityScheme",
    "Verify",
    "authenticate",
    "static_api_keys",
]

Verify = Callable[[str, HttpRequest], Any]
"""``(credential, request) -> principal | None`` (or an awaitable of it)."""


class SecurityScheme(ABC):
    """Extracts a credential from the request and verifies it."""

    name: str

    def __init__(self, verify: Verify, *, name: str, description: str | None = None) -> None:
        if not name:
            raise ConfigurationError("security schemes need a name")
        self.verify = verify
        self.name = name
        self.description = description
        self._is_async = inspect.iscoroutinefunction(verify)

    @abstractmethod
    def extract(self, request: HttpRequest) -> str | None:
        """The raw credential, or ``None`` when this scheme's credential is absent."""

    @abstractmethod
    def openapi(self) -> dict[str, Any]:
        """The OpenAPI ``securitySchemes`` entry."""

    def challenge(self, *, invalid: bool) -> bytes | None:
        """Value for ``WWW-Authenticate`` on 401, if the scheme defines one."""
        return None

    async def principal(self, credential: str, request: HttpRequest) -> Any:
        result = self.verify(credential, request)
        if self._is_async or inspect.isawaitable(result):
            result = await result
        return result

    def _document(self, spec: dict[str, Any]) -> dict[str, Any]:
        if self.description:
            spec["description"] = self.description
        return spec


class Bearer(SecurityScheme):
    """``Authorization: Bearer <token>`` (RFC 6750)."""

    def __init__(
        self,
        verify: Verify,
        *,
        name: str = "bearer",
        bearer_format: str | None = None,
        realm: str = "api",
        description: str | None = None,
    ) -> None:
        super().__init__(verify, name=name, description=description)
        self.bearer_format = bearer_format
        self.realm = realm

    def extract(self, request: HttpRequest) -> str | None:
        header = request.headers.get("authorization")
        if header is None:
            return None
        scheme, _, token = header.partition(" ")
        token = token.strip()
        return token if scheme.lower() == "bearer" and token else None

    def openapi(self) -> dict[str, Any]:
        spec: dict[str, Any] = {"type": "http", "scheme": "bearer"}
        if self.bearer_format:
            spec["bearerFormat"] = self.bearer_format
        return self._document(spec)

    def challenge(self, *, invalid: bool) -> bytes:
        value = f'Bearer realm="{self.realm}"'
        if invalid:
            value += ', error="invalid_token"'
        return value.encode("latin-1")


class ApiKey(SecurityScheme):
    """An API key sent in a header (default ``x-api-key``), query parameter or cookie."""

    def __init__(
        self,
        verify: Verify,
        *,
        name: str = "api_key",
        header: str | None = None,
        query: str | None = None,
        cookie: str | None = None,
        description: str | None = None,
    ) -> None:
        super().__init__(verify, name=name, description=description)
        if sum(v is not None for v in (header, query, cookie)) > 1:
            raise ConfigurationError(f"{name}: choose one of header=, query= or cookie=")
        self.location: Literal["header", "query", "cookie"] = "header"
        self.param = (header or "x-api-key").lower()
        if query is not None:
            self.location, self.param = "query", query
        elif cookie is not None:
            self.location, self.param = "cookie", cookie

    def extract(self, request: HttpRequest) -> str | None:
        match self.location:
            case "header":
                value = request.headers.get(self.param)
            case "query":
                values = request.query.get(self.param)
                value = values[-1] if values else None
            case _:
                value = request.cookies.get(self.param)
        return value or None

    def openapi(self) -> dict[str, Any]:
        return self._document({"type": "apiKey", "in": self.location, "name": self.param})


def static_api_keys(keys: Mapping[str, Any]) -> Callable[[str, HttpRequest], Any]:
    """A ``verify`` for a fixed set of keys mapped to principals (constant-time compare)."""
    items = [(key.encode(), principal) for key, principal in keys.items()]

    def verify(credential: str, request: HttpRequest) -> Any:
        given = credential.encode()
        found: Any = None
        for key, principal in items:  # no early exit: timing does not reveal the index
            if hmac.compare_digest(key, given):
                found = principal
        return found

    return verify


async def authenticate(request: HttpRequest, schemes: Sequence[SecurityScheme]) -> None:
    """Set ``request.principal`` from the first scheme whose credential verifies."""
    presented = False
    for scheme in schemes:
        credential = scheme.extract(request)
        if credential is None:
            continue
        presented = True
        principal = await scheme.principal(credential, request)
        if principal is not None:
            request.principal = principal
            return
    challenges = [c for s in schemes if (c := s.challenge(invalid=presented)) is not None]
    raise HttpError(
        401,
        "invalid credentials" if presented else "authentication required",
        code="invalid_credentials" if presented else "missing_credentials",
        headers=[(b"www-authenticate", c) for c in challenges],
    )
