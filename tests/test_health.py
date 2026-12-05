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
