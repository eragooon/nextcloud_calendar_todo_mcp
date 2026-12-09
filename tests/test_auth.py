"""OAuth: login, refresh rotation, revocation (RFC 7009) and refresh-token expiry."""

import base64
import hashlib
import json
import secrets
import time
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

from auth import SimpleOAuthProvider

BASE = "https://obscal.example.org"
CID, CSEC = "test-client", "test-secret"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
MCP_HEADERS = {"accept": "application/json, text/event-stream"}
TOOLS_LIST = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


@pytest.fixture
def client(app_client):
    return app_client


def _login(c: TestClient) -> dict:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    r = c.get("/authorize", follow_redirects=False, params=dict(
        response_type="code", client_id=CID, redirect_uri=REDIRECT, state="s",
        code_challenge=challenge, code_challenge_method="S256", scope="mcp"))
    assert r.status_code == 302, r.text
    code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
    t = c.post("/token", data=dict(grant_type="authorization_code", code=code,
                                   redirect_uri=REDIRECT, client_id=CID,
                                   client_secret=CSEC, code_verifier=verifier))
    assert t.status_code == 200, t.text
    return t.json()


def _mcp(c: TestClient, access: str) -> int:
    return c.post("/mcp", json=TOOLS_LIST,
                  headers={**MCP_HEADERS, "authorization": f"Bearer {access}"}).status_code


def _refresh(c: TestClient, refresh: str):
    return c.post("/token", data=dict(grant_type="refresh_token", refresh_token=refresh,
                                      client_id=CID, client_secret=CSEC))


def _revoke(c: TestClient, token: str, secret: str = CSEC):
    return c.post("/revoke", data=dict(token=token, client_id=CID, client_secret=secret))


def test_metadata_announces_revocation(client):
    meta = client.get("/.well-known/oauth-authorization-server").json()
    assert meta["revocation_endpoint"] == f"{BASE}/revoke"


def test_refresh_rotates_and_invalidates_old_pair(client):
    t1 = _login(client)
    assert _mcp(client, t1["access_token"]) == 200
    t2 = _refresh(client, t1["refresh_token"]).json()
    assert _mcp(client, t2["access_token"]) == 200
    assert _mcp(client, t1["access_token"]) == 401          # old access gone
    assert _refresh(client, t1["refresh_token"]).status_code == 400   # old refresh gone


def test_revoke_refresh_token_kills_its_access_token_only(client):
    a = _login(client)
    b = _login(client)                                       # second, independent login
    assert _revoke(client, a["refresh_token"]).status_code == 200
    assert _mcp(client, a["access_token"]) == 401
    assert _refresh(client, a["refresh_token"]).status_code == 400
    assert _mcp(client, b["access_token"]) == 200            # other session untouched


def test_revoke_access_token(client):
    t = _login(client)
    assert _revoke(client, t["access_token"]).status_code == 200
    assert _mcp(client, t["access_token"]) == 401
    assert _refresh(client, t["refresh_token"]).status_code == 200   # refresh still valid


def test_revoke_needs_client_secret(client):
    t = _login(client)
    assert _revoke(client, t["refresh_token"], secret="wrong").status_code == 401
    assert _mcp(client, t["access_token"]) == 200


def test_unknown_token_revoke_is_ok(client):
    assert _revoke(client, "does-not-exist").status_code == 200


def _provider(path, ttl=30 * 86400) -> SimpleOAuthProvider:
    return SimpleOAuthProvider(CID, CSEC, REDIRECT, BASE, tokens_file=path, refresh_ttl=ttl)


async def test_refresh_token_expires(tmp_path):
    p = _provider(tmp_path / "tokens.json", ttl=1)
    tok = p._issue(CID, ["mcp"])
    client_info = await p.get_client(CID)
    assert await p.load_refresh_token(client_info, tok.refresh_token) is not None
    p._refresh_tokens[tok.refresh_token].expires_at = int(time.time()) - 1
    assert await p.load_refresh_token(client_info, tok.refresh_token) is None
    assert json.loads((tmp_path / "tokens.json").read_text()) == {}


async def test_tokens_persist_with_expiry_and_legacy_is_dropped(tmp_path):
    path = tmp_path / "tokens.json"
    p = _provider(path)
    tok = p._issue(CID, ["mcp"])
    saved = json.loads(path.read_text())
    assert saved[tok.refresh_token]["expires_at"] > time.time() + 29 * 86400
    assert oct(path.stat().st_mode & 0o777) == "0o600"

    saved["legacy-token"] = {"client_id": CID, "scopes": ["mcp"]}          # no expiry
    saved["old-token"] = {"client_id": CID, "scopes": ["mcp"], "expires_at": 1}
    path.write_text(json.dumps(saved))

    p2 = _provider(path)
    client_info = await p2.get_client(CID)
    assert await p2.load_refresh_token(client_info, tok.refresh_token) is not None
    assert await p2.load_refresh_token(client_info, "legacy-token") is None
    assert set(json.loads(path.read_text())) == {tok.refresh_token}
