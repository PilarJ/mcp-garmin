"""Resource-server side of the shared authorization server (AUTH_MODE=external)."""

import time

import httpx
import pytest
from joserfc import jwt
from joserfc.jwk import RSAKey
from starlette.testclient import TestClient

from garmin_mcp.server import build_server
from garmin_mcp.settings import Settings

ISSUER = "https://auth.test"
BASE = "https://mcp-garmin.test"
AUDIENCE = f"{BASE}/mcp"
KEY = RSAKey.generate_key(2048)
OTHER_KEY = RSAKey.generate_key(2048)
INIT = {
    "jsonrpc": "2.0", "id": 1, "method": "initialize",
    "params": {"protocolVersion": "2025-06-18", "capabilities": {},
               "clientInfo": {"name": "t", "version": "0"}},
}
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def jwks_transport():
    jwk = KEY.as_dict(private=False)
    jwk.update({"kid": KEY.thumbprint(), "use": "sig", "alg": "RS256"})
    return httpx.MockTransport(lambda r: httpx.Response(200, json={"keys": [jwk]}))


def make_token(key=KEY, aud=AUDIENCE, iss=ISSUER, login="alice", exp_in=600):
    now = int(time.time())
    claims = {"iss": iss, "aud": aud, "sub": login, "login": login,
              "iat": now, "exp": now + exp_in, "jti": "j"}
    return jwt.encode({"alg": "RS256", "kid": key.thumbprint()}, claims, key)


@pytest.fixture
def client(tmp_path):
    settings = Settings(
        BASE_URL=BASE, AUTH_MODE="external", AUTH_ISSUER=ISSUER,
        ALLOWED_GITHUB_LOGINS="alice", DATA_DIR=str(tmp_path),
    )
    mcp = build_server(settings, http_client=httpx.AsyncClient(transport=jwks_transport()))
    with TestClient(mcp.http_app(), base_url=BASE) as c:
        yield c


def call(client, token=None):
    headers = dict(HEADERS)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return client.post("/mcp", json=INIT, headers=headers)


def test_valid_token_accepted(client):
    r = call(client, make_token())
    assert r.status_code == 200 and b"serverInfo" in r.content


def test_missing_token_gets_401_with_resource_metadata_pointer(client):
    r = call(client)
    assert r.status_code == 401
    assert "resource_metadata" in r.headers["www-authenticate"]


@pytest.mark.parametrize("token_kwargs", [
    {"aud": "https://mcp-whoop.test/mcp"},  # token minted for another server
    {"exp_in": -60},                         # expired
    {"key": OTHER_KEY},                      # forged: signed by a different key
    {"iss": "https://evil.test"},            # wrong issuer
])
def test_bad_tokens_rejected(client, token_kwargs):
    assert call(client, make_token(**token_kwargs)).status_code == 401


def test_unsigned_token_rejected(client):
    import base64, json
    b64 = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    token = f"{b64({'alg': 'none'})}.{b64({'iss': ISSUER, 'aud': AUDIENCE, 'login': 'alice', 'exp': 9999999999})}."
    assert call(client, token).status_code == 401


def test_login_outside_allowlist_rejected_even_with_valid_token(client):
    # MCP reports the denial as a JSON-RPC error inside a 200 response.
    r = call(client, make_token(login="mallory"))
    assert b'"error"' in r.content and b"serverInfo" not in r.content


def test_protected_resource_metadata_points_to_shared_issuer(client):
    r = client.get("/.well-known/oauth-protected-resource/mcp")
    assert r.status_code == 200
    body = r.json()
    assert body["authorization_servers"] == [ISSUER + "/"] or body["authorization_servers"] == [ISSUER]
    assert body["resource"] == AUDIENCE


def test_proxy_mode_stays_the_default(tmp_path):
    settings = Settings(
        BASE_URL=BASE, GITHUB_CLIENT_ID="i", GITHUB_CLIENT_SECRET="s",
        ALLOWED_GITHUB_LOGINS="alice", DATA_DIR=str(tmp_path),
    )
    assert settings.auth_mode == "proxy"
    assert type(build_server(settings).auth).__name__ == "GitHubProvider"


def test_proxy_mode_requires_github_credentials(tmp_path):
    with pytest.raises(ValueError):
        Settings(BASE_URL=BASE, ALLOWED_GITHUB_LOGINS="alice", DATA_DIR=str(tmp_path))


def test_external_mode_requires_https_issuer(tmp_path):
    with pytest.raises(ValueError):
        Settings(BASE_URL=BASE, AUTH_MODE="external", AUTH_ISSUER="http://auth.test")
