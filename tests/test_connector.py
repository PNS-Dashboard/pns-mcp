"""Сервіс-конектор: OAuth, місток до дашборда й усі способи обірвати доступ."""
import asyncio
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull

from pns_mcp import connector as c

SECRET = "s" * 40
CLIENT = OAuthClientInformationFull(client_id="claude", client_name="Claude",
                                    redirect_uris=["https://claude.ai/api/mcp/auth_callback"])


def run(coro):
    return asyncio.run(coro)


@pytest.fixture
def dash():
    """Фальшивий дашборд: дає пароль, лише якщо покоління пароля збігається."""
    state = {"tv": 0, "calls": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        if req.headers.get("x-connector-secret") != SECRET:
            return httpx.Response(403)
        body = __import__("json").loads(req.content)
        if body["token_version"] != state["tv"] or body["account_id"] != 7:
            return httpx.Response(403)
        return httpx.Response(200, json={"username": "111", "password": "pw"})
    state["http"] = httpx.Client(transport=httpx.MockTransport(handler), base_url="http://backend")
    return state


@pytest.fixture
def conn(dash):
    return c.Connector(c.Store(":memory:"), SECRET, "https://pns.test", "https://pns.test", "http://backend",
                       http=dash["http"])


def _consent(conn: c.Connector, allow=True, user_id=1, account_id=7, tv=0) -> str:
    run(conn.register_client(CLIENT))
    url = run(conn.authorize(CLIENT, AuthorizationParams(
        state="st", scopes=[], code_challenge="ch", redirect_uri="https://claude.ai/api/mcp/auth_callback",
        redirect_uri_provided_explicitly=True)))
    ticket = c.verify(SECRET, parse_qs(urlparse(url).query)["t"][0])
    assert ticket["client_name"] == "Claude" and ticket["redirect_host"] == "claude.ai"
    assertion = c.sign(SECRET, {"kind": "consent", "req": ticket["req"], "allow": allow, "user_id": user_id,
                                "account_id": account_id, "token_version": tv, "account_label": "я",
                                "exp": int(time.time()) + 60})
    return conn.callback(assertion)


def _tokens(conn):
    q = parse_qs(urlparse(_consent(conn)).query)
    assert q["state"] == ["st"]
    code = run(conn.load_authorization_code(CLIENT, q["code"][0]))
    return run(conn.exchange_authorization_code(CLIENT, code)), q["code"][0]


def test_full_flow(conn):
    tok, code = _tokens(conn)
    assert run(conn.load_authorization_code(CLIENT, code)) is None            # код одноразовий
    access = run(conn.load_access_token(tok.access_token))
    assert conn.credentials(access) == ("acc-7", "111", "pw")
    rt = run(conn.load_refresh_token(CLIENT, tok.refresh_token))
    tok2 = run(conn.exchange_refresh_token(CLIENT, rt, []))
    assert run(conn.load_refresh_token(CLIENT, tok.refresh_token)) is None    # ротація
    assert run(conn.load_access_token(tok2.access_token))
    assert [g["client_name"] for g in conn.grants(1)] == ["Claude"] and conn.grants(2) == []


def test_deny(conn):
    assert parse_qs(urlparse(_consent(conn, allow=False)).query)["error"] == ["access_denied"]
    assert conn.grants(1) == []


def test_forged_or_replayed_assertion(conn):
    run(conn.register_client(CLIENT))
    with pytest.raises(PermissionError):
        conn.callback(c.sign("x" * 40, {"kind": "consent", "req": "r", "allow": True, "exp": time.time() + 60}))
    _consent(conn)
    with pytest.raises(PermissionError):                                       # той самий req — вдруге ні
        conn.callback(c.sign(SECRET, {"kind": "consent", "req": "missing", "allow": True, "user_id": 1,
                                      "account_id": 7, "token_version": 0, "exp": time.time() + 60}))


def test_dashboard_refusal_drops_grant(conn, dash):
    tok, _ = _tokens(conn)
    access = run(conn.load_access_token(tok.access_token))
    dash["tv"] = 1                                                             # змінили пароль дашборда
    with pytest.raises(PermissionError):
        conn.credentials(access)
    assert run(conn.load_access_token(tok.access_token)) is None and conn.grants(1) == []


def test_revoke_only_own(conn):
    tok, _ = _tokens(conn)
    gid = conn.grants(1)[0]["id"]
    assert not conn.revoke(2, gid) and conn.revoke(1, gid)
    assert run(conn.load_access_token(tok.access_token)) is None


def test_secret_too_short():
    with pytest.raises(ValueError):
        c.Connector(c.Store(":memory:"), "short", "https://a", "https://a", "http://b")


def test_sign_verify_expiry():
    assert c.verify(SECRET, c.sign(SECRET, {"a": 1, "exp": time.time() + 5}))["a"] == 1
    assert c.verify(SECRET, c.sign(SECRET, {"a": 1, "exp": time.time() - 1})) is None
    assert c.verify(SECRET, "garbage") is None


def test_http_routes(conn):
    from starlette.testclient import TestClient
    app = c.build_app(conn)
    with TestClient(app, base_url="https://pns.test") as t:
        assert t.get("/health").json() == {"status": "ok"}
        assert t.post("/mcp", json={}).status_code == 401
        assert t.get("/internal/grants?user_id=1").status_code == 403
        assert t.get("/internal/grants?user_id=1", headers={"X-Connector-Secret": SECRET}).json() == []
        assert t.get("/oauth/callback?a=bad").status_code == 400
        assert t.get("/.well-known/oauth-authorization-server").json()["issuer"].startswith("https://pns.test")
