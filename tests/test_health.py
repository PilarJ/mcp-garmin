"""GET /health/auth with a faked Garmin upstream (no network, no credentials)."""

from __future__ import annotations

import pytest
from garminconnect import (
    GarminConnectAuthenticationError,
    GarminConnectTooManyRequestsError,
)
from starlette.applications import Starlette
from starlette.testclient import TestClient

from garmin_mcp import routes
from garmin_mcp.client import GarminClient, NotAuthorisedError
from garmin_mcp.settings import Settings


class FakeClient(GarminClient):
    """Real check_auth classification, faked upstream call."""

    def __init__(self, outcome):
        super().__init__(token_dir=None)  # type: ignore[arg-type]
        self.outcome = outcome
        self.calls = 0

    async def call(self, method, *args, **kwargs):
        self.calls += 1
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return {"id": 1}


class FakeMcp:
    def __init__(self):
        self.routes = []

    def custom_route(self, path, methods):
        def deco(fn):
            self.routes.append((path, fn))
            return fn

        return deco


def make_app(outcome, token="s3cret"):
    settings = Settings(
        BASE_URL="http://x",
        GITHUB_CLIENT_ID="a",
        GITHUB_CLIENT_SECRET="b",
        HEALTH_TOKEN=token,
        _env_file=None,
    )
    client = FakeClient(outcome)
    mcp = FakeMcp()
    routes.register(mcp, settings, client)
    from starlette.routing import Route

    app = Starlette(
        routes=[Route(p, f) for p, f in mcp.routes if p == "/health/auth"]
    )
    return TestClient(app), client


H = {"X-Health-Token": "s3cret"}


def test_ok():
    c, _ = make_app(None)
    r = c.get("/health/auth", headers=H)
    assert r.status_code == 200 and "auth_ok" in r.text


@pytest.mark.parametrize(
    "exc", [NotAuthorisedError("no tokens"), GarminConnectAuthenticationError("401 secret@x.cz")]
)
def test_expired(exc):
    c, _ = make_app(exc)
    r = c.get("/health/auth", headers=H)
    assert r.status_code == 503 and r.text == "auth_expired"


@pytest.mark.parametrize(
    "exc", [GarminConnectTooManyRequestsError("429"), RuntimeError("boom secret@x.cz")]
)
def test_error_hides_detail(exc):
    c, _ = make_app(exc)
    r = c.get("/health/auth", headers=H)
    assert r.status_code == 503 and r.text == "auth_error"


@pytest.mark.parametrize("headers", [{}, {"X-Health-Token": "wrong"}, {"X-Health-Token": ""}])
def test_unauthorised(headers):
    c, client = make_app(None)
    r = c.get("/health/auth", headers=headers)
    assert r.status_code == 401 and r.text == ""
    assert client.calls == 0


@pytest.mark.parametrize("token", [None, ""])
def test_unset_token_never_open(token):
    c, client = make_app(None, token=token)
    for headers in ({}, {"X-Health-Token": ""}, H):
        r = c.get("/health/auth", headers=headers)
        assert r.status_code == 503 and r.text == "auth_error"
    assert client.calls == 0


def test_cached_for_60s(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(routes.time, "monotonic", lambda: now[0])
    c, client = make_app(None)
    c.get("/health/auth", headers=H)
    c.get("/health/auth", headers=H)
    assert client.calls == 1
    now[0] += 61
    c.get("/health/auth", headers=H)
    assert client.calls == 2


# --- concurrency / TTL / headers / logging (review of 328364f) ---------------

import asyncio
import logging

import httpx


class SlowClient(FakeClient):
    """Upstream check that yields to the loop, like a real network call."""

    def __init__(self, outcome=None, delay=0.05):
        super().__init__(outcome)
        self.delay = delay

    async def call(self, method, *args, **kwargs):
        self.calls += 1
        await asyncio.sleep(self.delay)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return {"id": 1}


def make_async_app(client, token="s3cret"):
    settings = Settings(
        BASE_URL="http://x",
        GITHUB_CLIENT_ID="a",
        GITHUB_CLIENT_SECRET="b",
        HEALTH_TOKEN=token,
        _env_file=None,
    )
    mcp = FakeMcp()
    routes.register(mcp, settings, client)
    from starlette.routing import Route

    return Starlette(routes=[Route(p, f) for p, f in mcp.routes if p == "/health/auth"])


async def _burst(app, n, headers=H):
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        return await asyncio.gather(*(http.get("/health/auth", headers=headers) for _ in range(n)))


@pytest.mark.parametrize("outcome", [None, GarminConnectAuthenticationError("x"), RuntimeError("boom")])
def test_concurrent_probes_single_upstream_check(outcome):
    client = SlowClient(outcome)
    responses = asyncio.run(_burst(make_async_app(client), 20))
    assert client.calls == 1
    assert len({r.text for r in responses}) == 1  # everyone sees the same result


def test_ttl_counts_from_completion(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(routes.time, "monotonic", lambda: now[0])

    class TimedClient(SlowClient):
        async def call(self, method, *args, **kwargs):
            now[0] += 50  # the check itself takes 50 s
            return await super().call(method, *args, **kwargs)

    client = TimedClient(delay=0)

    async def scenario():
        transport = httpx.ASGITransport(app=make_async_app(client))
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
            await http.get("/health/auth", headers=H)  # starts at 1000, completes at 1050
            now[0] = 1050 + 59  # 59 s after completion (109 s after start)
            await http.get("/health/auth", headers=H)
            assert client.calls == 1
            now[0] = 1050 + 61
            await http.get("/health/auth", headers=H)
            assert client.calls == 2

    asyncio.run(scenario())


@pytest.mark.parametrize("outcome", [None, RuntimeError("x")])
def test_probe_response_no_store(outcome):
    c, _ = make_app(outcome)
    assert c.get("/health/auth", headers=H).headers["cache-control"] == "no-store"


def test_unauthorised_and_unset_token_no_store():
    c, _ = make_app(None)
    assert c.get("/health/auth").headers["cache-control"] == "no-store"
    c, _ = make_app(None, token=None)
    assert c.get("/health/auth").headers["cache-control"] == "no-store"


SECRET = "secret@x.cz token=abc123"


def test_logs_hide_upstream_text(caplog):
    caplog.set_level(logging.DEBUG)

    # check_auth failure path
    c, _ = make_app(RuntimeError(SECRET))
    c.get("/health/auth", headers=H)

    # call() re-auth path: first upstream call fails, login then fails too
    class Api:
        def get_userprofile_settings(self):
            raise RuntimeError(SECRET)

    client = GarminClient(token_dir=None)  # type: ignore[arg-type]
    client._api = Api()  # type: ignore[assignment]

    def broken_login():
        raise RuntimeError(SECRET)

    client._login_sync = broken_login  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        asyncio.run(client.call("get_userprofile_settings"))

    assert caplog.records
    for rec in caplog.records:
        assert "secret@x.cz" not in rec.getMessage()
        assert "abc123" not in rec.getMessage()
        assert rec.exc_info is None
        assert "abc123" not in (rec.exc_text or "")
    assert any("RuntimeError" in r.getMessage() for r in caplog.records)
