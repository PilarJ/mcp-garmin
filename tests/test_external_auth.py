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


ALICE_ID = 1001
BOUNDED_JWKS_MIN = (3, 4, 9)  # first fastmcp with rate-limited JWKS refresh


def make_token(key=KEY, aud=AUDIENCE, iss=ISSUER, sub=f"github:{ALICE_ID}",
               github_login="alice", exp_in=600, drop=()):
    """`drop` removes claims entirely, to test that they are required."""
    now = int(time.time())
    claims = {"iss": iss, "aud": aud, "sub": sub, "github_login": github_login,
              "iat": now, "exp": now + exp_in, "jti": "j"}
    for name in drop:
        claims.pop(name)
    return jwt.encode({"alg": "RS256", "kid": key.thumbprint()}, claims, key)


@pytest.fixture
def client(tmp_path):
    settings = Settings(
        BASE_URL=BASE, AUTH_MODE="external", AUTH_ISSUER=ISSUER,
        GARMIN_ALLOWED_SUBJECTS=f"github:{ALICE_ID}", DATA_DIR=str(tmp_path),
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
    {"drop": ("iss",)},                      # required claims must be present
    {"drop": ("aud",)},
    {"drop": ("exp",)},
    {"drop": ("sub",)},                      # no durable identity
    {"sub": "alice"},                        # pre-migration token: login as sub
    {"sub": "github:alice"},                 # non-numeric id
    {"sub": "github:"},
    {"sub": "github:0"},
    {"sub": "github:-1"},
    {"sub": "github:1001 "},
    {"sub": " github:1001"},
    {"sub": "github:01001"},                 # not the canonical form of 1001
    {"sub": "github:١٠٠١"},                  # non-ASCII digits
    {"sub": "google:1001"},                  # other provider, same number
    {"sub": 1001},                           # not a string
])
def test_bad_tokens_rejected(client, token_kwargs):
    assert call(client, make_token(**token_kwargs)).status_code == 401


def test_unsigned_token_rejected(client):
    import base64, json
    b64 = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    token = f"{b64({'alg': 'none'})}.{b64({'iss': ISSUER, 'aud': AUDIENCE, 'sub': 'github:1001', 'exp': 9999999999})}."
    assert call(client, token).status_code == 401


def denied(response):
    # MCP reports the denial as a JSON-RPC error inside a 200 response.
    return b'"error"' in response.content and b"serverInfo" not in response.content


def test_subject_outside_allowlist_rejected_even_with_valid_token(client):
    assert denied(call(client, make_token(sub="github:9999", github_login="mallory")))


def test_reused_login_with_other_id_is_denied(client):
    # The reviewer's scenario: alice (1001) renamed her account and another
    # account (2002) registered the freed login "alice". Same login, other ID.
    assert denied(call(client, make_token(sub="github:2002", github_login="alice")))


def test_renamed_allowed_account_is_still_allowed(client):
    # Authorization follows the numeric ID; the login claim is informational.
    r = call(client, make_token(sub=f"github:{ALICE_ID}", github_login="alice-new-name"))
    assert r.status_code == 200 and b"serverInfo" in r.content


def test_token_without_login_claim_is_allowed(client):
    r = call(client, make_token(drop=("github_login",)))
    assert r.status_code == 200 and b"serverInfo" in r.content


def test_legacy_login_claim_is_never_authorization(client):
    token = make_token(sub="github:9999", github_login="alice")
    assert denied(call(client, token))


def test_empty_allowlist_denies_everyone(tmp_path):
    settings = Settings(BASE_URL=BASE, AUTH_MODE="external", AUTH_ISSUER=ISSUER,
                        DATA_DIR=str(tmp_path))
    mcp = build_server(settings, http_client=httpx.AsyncClient(transport=jwks_transport()))
    with TestClient(mcp.http_app(), base_url=BASE) as c:
        assert denied(call(c, make_token()))


@pytest.mark.parametrize("raw", ["alice", "github:alice", "github:", "github:1,bob",
                                 "1001", "github:1001;github:2"])
def test_allowlist_rejects_malformed_entries_at_startup(tmp_path, raw):
    with pytest.raises(ValueError, match="GARMIN_ALLOWED_SUBJECTS"):
        Settings(BASE_URL=BASE, AUTH_MODE="external", AUTH_ISSUER=ISSUER,
                 GARMIN_ALLOWED_SUBJECTS=raw, DATA_DIR=str(tmp_path))


def test_allowlist_parses_multiple_subjects(tmp_path):
    settings = Settings(BASE_URL=BASE, AUTH_MODE="external", AUTH_ISSUER=ISSUER,
                        GARMIN_ALLOWED_SUBJECTS=" github:1, github:22 ,", DATA_DIR=str(tmp_path))
    assert settings.allowed_subjects == frozenset({"github:1", "github:22"})


def test_external_mode_rejects_login_allowlist(tmp_path):
    with pytest.raises(ValueError, match="ALLOWED_GITHUB_LOGINS"):
        Settings(BASE_URL=BASE, AUTH_MODE="external", AUTH_ISSUER=ISSUER,
                 ALLOWED_GITHUB_LOGINS="alice", GARMIN_ALLOWED_SUBJECTS="github:1",
                 DATA_DIR=str(tmp_path))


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


def test_fastmcp_minimum_has_bounded_jwks_refresh():
    import tomllib
    from importlib.metadata import version
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    spec = next(d for d in tomllib.loads((root / "pyproject.toml").read_text())
                ["project"]["dependencies"] if d.startswith("fastmcp"))
    minimum = tuple(int(x) for x in spec.split(">=")[1].split(",")[0].split("."))
    assert minimum >= BOUNDED_JWKS_MIN
    assert tuple(int(x) for x in version("fastmcp").split(".")[:3]) >= BOUNDED_JWKS_MIN


def test_unknown_kid_does_not_refetch_jwks_on_every_request(tmp_path):
    fetches = []

    def handler(request):
        fetches.append(request.url)
        jwk = KEY.as_dict(private=False)
        jwk.update({"kid": KEY.thumbprint(), "use": "sig", "alg": "RS256"})
        return httpx.Response(200, json={"keys": [jwk]})

    settings = Settings(BASE_URL=BASE, AUTH_MODE="external", AUTH_ISSUER=ISSUER,
                        GARMIN_ALLOWED_SUBJECTS=f"github:{ALICE_ID}", DATA_DIR=str(tmp_path))
    mcp = build_server(settings, http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with TestClient(mcp.http_app(), base_url=BASE) as c:
        for _ in range(10):
            assert call(c, make_token(key=OTHER_KEY)).status_code == 401
    assert len(fetches) <= 2
