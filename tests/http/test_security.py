from typing import Any

import pytest

from hexagenpy import App, Controller, Module, PermissionDenied, RequestContext, endpoint
from hexagenpy.errors import ConfigurationError, ContractError
from hexagenpy.testing.http import HttpTestClient
from hexagenpy.transports.http import ApiKey, Bearer, HttpApp, HttpRequest, static_api_keys


class WhoAmI:
    def __init__(self, ctx: RequestContext) -> None:
        self.ctx = ctx


class Secured(Controller):
    def __init__(self, who: WhoAmI) -> None:
        self.who = who

    @endpoint(http="GET /public")
    async def public(self) -> str:
        return "ok"

    @endpoint(http="GET /me", auth=True)
    async def me(self) -> str:
        return str(self.who.ctx.principal)

    @endpoint(http="GET /bots", auth="key")
    async def bots(self) -> str:
        return str(self.who.ctx.principal)

    @endpoint(http="POST /admin", auth=("bearer",))
    async def admin(self, n: int) -> int:
        return n


async def verify_token(token: str, request: HttpRequest) -> Any:
    if token == "banned":
        raise PermissionDenied("banned user")
    return {"good": "alice"}.get(token)


def make_http() -> HttpApp:
    from hexagenpy import provide

    module = Module("sec", providers=[provide(WhoAmI)], controllers=[Secured])
    return HttpApp(
        App(slices=[module]),
        security=[
            Bearer(verify_token, bearer_format="JWT"),
            ApiKey(static_api_keys({"k-1": "bot-1", "k-2": "bot-2"}), name="key"),
        ],
    )


async def test_public_and_authenticated_calls() -> None:
    async with HttpTestClient(make_http()) as client:
        assert (await client.get("/public")).json() == "ok"
        ok = await client.get("/me", headers={"authorization": "Bearer good"})
        assert ok.json() == "alice"
        by_key = await client.get("/me", headers={"x-api-key": "k-2"})
        assert by_key.json() == "bot-2"
        assert (await client.get("/bots", headers={"x-api-key": "k-1"})).json() == "bot-1"


async def test_missing_and_invalid_credentials() -> None:
    async with HttpTestClient(make_http()) as client:
        missing = await client.get("/me")
        assert missing.status == 401
        assert missing.json()["code"] == "missing_credentials"
        assert missing.headers["www-authenticate"] == 'Bearer realm="api"'

        invalid = await client.get("/me", headers={"authorization": "Bearer nope"})
        assert invalid.json()["code"] == "invalid_credentials"
        assert 'error="invalid_token"' in invalid.headers["www-authenticate"]

        wrong_scheme = await client.get("/me", headers={"authorization": "Basic abc"})
        assert wrong_scheme.json()["code"] == "missing_credentials"

        # /bots only accepts the API key
        bearer_on_bots = await client.get("/bots", headers={"authorization": "Bearer good"})
        assert bearer_on_bots.status == 401
        assert "www-authenticate" not in bearer_on_bots.headers

        banned = await client.get("/me", headers={"authorization": "Bearer banned"})
        assert (banned.status, banned.json()["code"]) == (403, "permission_denied")


async def test_auth_runs_before_validation() -> None:
    async with HttpTestClient(make_http()) as client:
        assert (await client.post("/admin?n=x")).status == 401
        ok = await client.post("/admin?n=3", headers={"authorization": "Bearer good"})
        assert ok.json() == 3


async def test_query_and_cookie_api_keys_with_sync_verify() -> None:
    class C(Controller):
        @endpoint(http="GET /q", auth="q")
        async def q(self) -> str:
            return "q"

        @endpoint(http="GET /c", auth="c")
        async def c(self) -> str:
            return "c"

    def verify(key: str, request: HttpRequest) -> str | None:
        return "user" if key == "s3cret" else None

    http = HttpApp(
        App(slices=[Module("k", controllers=[C])]),
        security=[ApiKey(verify, name="q", query="key"), ApiKey(verify, name="c", cookie="key")],
    )
    async with HttpTestClient(http) as client:
        assert (await client.get("/q?key=s3cret")).status == 200
        assert (await client.get("/q?key=bad")).status == 401
        assert (await client.get("/c", headers={"cookie": "key=s3cret"})).status == 200
        assert (await client.get("/c")).status == 401


def test_openapi_security() -> None:
    doc = make_http().openapi()
    assert doc["components"]["securitySchemes"] == {
        "bearer": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"},
        "key": {"type": "apiKey", "in": "header", "name": "x-api-key"},
    }
    me = doc["paths"]["/me"]["get"]
    assert me["security"] == [{"bearer": []}, {"key": []}]
    assert "401" in me["responses"]
    assert doc["paths"]["/bots"]["get"]["security"] == [{"key": []}]
    assert "security" not in doc["paths"]["/public"]["get"]


def test_configuration_errors() -> None:
    class C(Controller):
        @endpoint(http="GET /x", auth="nope")
        async def x(self) -> str:
            return ""

    app = App(slices=[Module("m", controllers=[C])])
    with pytest.raises(ContractError, match="no security"):
        HttpApp(app)
    with pytest.raises(ContractError, match="unknown security scheme"):
        HttpApp(app, security=[Bearer(verify_token)])
    with pytest.raises(ConfigurationError, match="duplicate"):
        HttpApp(app, security=[Bearer(verify_token), Bearer(verify_token)])
    with pytest.raises(ConfigurationError, match="choose one"):
        ApiKey(verify_token, header="a", query="b")
    with pytest.raises(ConfigurationError, match="need a name"):
        Bearer(verify_token, name="")
    with pytest.raises(ContractError, match="invalid auth"):
        endpoint(http="GET /", auth=())


def test_api_key_description_in_openapi() -> None:
    scheme = ApiKey(verify_token, description="Service key")
    assert scheme.openapi()["description"] == "Service key"
    assert scheme.challenge(invalid=True) is None
