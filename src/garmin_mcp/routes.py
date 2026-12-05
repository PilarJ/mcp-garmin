"""Non-MCP HTTP routes."""

from __future__ import annotations

import hmac
import time

import anyio
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import HTMLResponse, PlainTextResponse, Response

from .client import GarminClient
from .settings import Settings

HEALTH_CACHE_SECONDS = 60.0
_NO_STORE = {"Cache-Control": "no-store"}


def _is_fresh(cached: tuple[float, str] | None) -> bool:
    return cached is not None and time.monotonic() - cached[0] < HEALTH_CACHE_SECONDS


def register(mcp: FastMCP, settings: Settings, client: GarminClient) -> None:
    # (monotonic timestamp, status) of the last upstream check. Caching keeps
    # the endpoint from being used to hammer Garmin (which rate-limits logins).
    cached: tuple[float, str] | None = None
    # Single in-flight upstream check: concurrent probes wait here and reuse
    # the fresh result instead of each hitting Garmin's login/rate limits.
    refresh_lock = anyio.Lock()

    @mcp.custom_route("/health/auth", methods=["GET"])
    async def health_auth(request: Request) -> Response:
        nonlocal cached
        expected = settings.health_token
        if not expected:
            return PlainTextResponse("auth_error", status_code=503, headers=_NO_STORE)
        supplied = request.headers.get("x-health-token", "")
        if not hmac.compare_digest(supplied.encode(), expected.encode()):
            return Response(status_code=401, headers=_NO_STORE)

        if not _is_fresh(cached):
            async with refresh_lock:
                # Re-check: another request may have refreshed while we waited.
                if not _is_fresh(cached):
                    status = await client.check_auth()
                    # TTL counts from completion of the check, not its start.
                    cached = (time.monotonic(), status)
        status = cached[1]
        return PlainTextResponse(
            status, status_code=200 if status == "auth_ok" else 503, headers=_NO_STORE
        )

    @mcp.custom_route("/", methods=["GET", "POST"])
    async def index(request: Request) -> Response:
        """Say where the MCP endpoint actually is.

        Clients configured with the bare domain land here and get a bare 404,
        which surfaces as "no MCP server was found at the provided URL" — true
        but easy to misread as a permissions problem.
        """
        return HTMLResponse(
            "<!doctype html><meta charset=utf-8><title>Garmin MCP server</title>"
            "<body style='font-family:system-ui;max-width:40em;margin:4em auto'>"
            "<h1>Garmin MCP server</h1>"
            f"<p>This is an MCP server. The endpoint is "
            f"<code>{settings.base_url}/mcp</code> — configure your client with "
            f"that full URL, including the <code>/mcp</code> suffix.</p></body>",
            status_code=404,
        )
