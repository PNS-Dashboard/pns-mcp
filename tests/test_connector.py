"""Сервіс-конектор: вхід логіном ПНС, OAuth і всі способи обірвати доступ."""
import asyncio
from urllib.parse import parse_qs, urlparse

import pytest
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull

from pns_mcp import connector as c
from pns_mcp.moodle.auth import BadCredentials

SECRET = "s" * 40
CLIENT = OAuthClientInformationFull(client_id="claude", client_name="Claude",
                                    redirect_uris=["https://claude.ai/api/mcp/auth_callback"])


def run(coro):
    return asyncio.run(coro)


def fake_pns(username: str, password: str) -> tuple[int, str]:
    if (username, password) != ("111", "pw"):
        raise BadCredentials("bad")
    return 77, "Іваненко Іван"


@pytest.fixture
def conn():
    return c.Connector(c.Store(":memory:"), SECRET, "https://pns.test", fake_pns)


def _request(conn) -> str:
    run(conn.register_client(CLIENT))
    url = run(conn.authorize(CLIENT, AuthorizationParams(
        state="st", scopes=[], code_challenge="ch", redirect_uri="https://claude.ai/api/mcp/auth_callback",
        redirect_uri_provided_explicitly=True)))
    assert url.startswith("https://pns.test/login?req=")
    return parse_qs(urlparse(url).query)["req"][0]


def _tokens(conn):
    q = parse_qs(urlparse(conn.sign_in(_request(conn), "111", "pw")).query)
    assert q["state"] == ["st"]
    code = run(conn.load_authorization_code(CLIENT, q["code"][0]))
    return run(conn.exchange_authorization_code(CLIENT, code)), q["code"][0]


def test_full_flow(conn):
    tok, code = _tokens(conn)
    assert run(conn.load_authorization_code(CLIENT, code)) is None            # код одноразовий
    access = run(conn.load_access_token(tok.access_token))
    assert conn.credentials(access) == ("u-111", "111", "pw")
    rt = run(conn.load_refresh_token(CLIENT, tok.refresh_token))
    tok2 = run(conn.exchange_refresh_token(CLIENT, rt, []))
    assert run(conn.load_refresh_token(CLIENT, tok.refresh_token)) is None    # ротація
    assert run(conn.load_access_token(tok2.access_token))


def test_password_stored_encrypted(conn):
    _tokens(conn)
    row = conn.s.one("select password_enc from grants")
    # шифр — base64, тож «pw» у ньому може трапитись випадково: перевіряємо, що це не відкритий
    # текст і що розшифровується саме в пароль (раніше тест падав раз на кілька прогонів)
    assert row["password_enc"] != "pw" and row["password_enc"].startswith("gAAAAA")
    assert conn.box.decrypt(row["password_enc"].encode()) == b"pw"


def test_wrong_password_and_try_limit(conn):
    rid = _request(conn)
    for _ in range(c.MAX_TRIES_PER_REQUEST):
        with pytest.raises(ValueError, match="не прийняв"):
            conn.sign_in(rid, "111", "nope", "1.1.1.1")
    with pytest.raises(LookupError):                                          # запит спалено
        conn.sign_in(rid, "111", "pw", "1.1.1.1")


def test_ip_limit(conn):
    for _ in range(c.MAX_FAILS_PER_IP // c.MAX_TRIES_PER_REQUEST):
        rid = _request(conn)
        for _ in range(c.MAX_TRIES_PER_REQUEST):
            with pytest.raises(ValueError):
                conn.sign_in(rid, "111", "nope", "2.2.2.2")
    with pytest.raises(ValueError, match="Забагато"):
        conn.sign_in(_request(conn), "111", "pw", "2.2.2.2")
    assert conn.sign_in(_request(conn), "111", "pw", "3.3.3.3")              # інша адреса — пускаємо


def test_deny(conn):
    assert parse_qs(urlparse(conn.deny(_request(conn))).query)["error"] == ["access_denied"]


def test_revoke(conn):
    tok, _ = _tokens(conn)
    run(conn.revoke_token(run(conn.load_access_token(tok.access_token))))
    assert run(conn.load_access_token(tok.access_token)) is None
    assert run(conn.load_refresh_token(CLIENT, tok.refresh_token)) is None


def test_secret_too_short():
    with pytest.raises(ValueError):
        c.Connector(c.Store(":memory:"), "short", "https://a", fake_pns)


def test_http_login_page(conn):
    from starlette.testclient import TestClient
    app = c.build_app(conn)
    rid = _request(conn)
    with TestClient(app, base_url="https://pns.test") as t:
        assert t.get("/health").json() == {"status": "ok"}
        assert t.post("/mcp", json={}).status_code == 401
        page = t.get(f"/login?req={rid}")
        assert "Claude хоче доступ" in page.text and page.headers["x-frame-options"] == "DENY"
        assert t.get("/login?req=nope").status_code == 400
        bad = t.post("/login", data={"req": rid, "username": "111", "password": "x", "action": "allow"})
        assert bad.status_code == 400 and "не прийняв" in bad.text and 'value="111"' in bad.text
        ok = t.post("/login", data={"req": rid, "username": "111", "password": "pw", "action": "allow"},
                    follow_redirects=False)
        assert ok.status_code == 303 and ok.headers["location"].startswith("https://claude.ai/api/mcp/auth_callback?code=")


def test_mcp_accepts_chat_app_origins(conn):
    """Бекенди ChatGPT/Gemini/Claude можуть слати Origin: /mcp не має відповідати 403."""
    from starlette.testclient import TestClient
    tok, _ = _tokens(conn)
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
    head = {"Authorization": f"Bearer {tok.access_token}", "Accept": "application/json, text/event-stream"}
    with TestClient(c.build_app(conn), base_url="https://pns.test") as t:
        for origin in ("https://chatgpt.com", "https://gemini.google.com", "https://claude.ai"):
            assert t.post("/mcp", json=init, headers={**head, "Origin": origin}).status_code == 200, origin
        assert t.post("/mcp", json=init, headers={**head, "Origin": "https://evil.example"}).status_code == 403
        tools = t.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=head).text
        assert "my_semester" in tools and "submit_assignment" not in tools     # лише читання
