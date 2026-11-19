"""Конектор ПНС для Claude, ChatGPT та інших — окремий сервіс (`pns-mcp-connector`).

Людина в Claude додає посилання https://<сайт>/mcp, входить і тисне «Дозволити». Сам
конектор не знає ні людей, ні паролів: це робить «паспортний стіл» — дашборд (або будь-що,
що вміє ті самі три кроки). Спілкуються вони підписаними повідомленнями (HMAC, спільний
CONNECTOR_SECRET):

1. /authorize → запит у нашій БД → людину ведемо на {DASHBOARD_URL}/connect?t=<квиток>
   (квиток підписуємо ми: який застосунок і куди поверне — дашборд показує це людині).
2. Дашборд після «Дозволити» веде на /oauth/callback?a=<підтвердження> (підписує він:
   хто, який акаунт ПНС, покоління пароля). Ми видаємо код і повертаємо в застосунок.
3. На кожен виклик інструмента питаємо дашборд внутрішньою мережею: дай логін і пароль
   цього акаунта, якщо дозвіл ще чинний. Пароль живе лише в пам'яті на час виклику, у
   нашій БД його немає; дашборд відмовив — дозвіл видаляємо.

У БД лише sha256 кодів і токенів. Інструменти — лише читання (hosted.LOCAL_ONLY).

Змінні: CONNECTOR_SECRET (обов'язково), CONNECTOR_PUBLIC_URL (https://pns-dashboard.com),
DASHBOARD_URL (= public), DASHBOARD_INTERNAL_URL (http://backend:8000), CONNECTOR_DB.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import httpx
from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams,
                                      RefreshToken, TokenError, construct_redirect_uri)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from pns_mcp import hosted

REQUEST_TTL, CODE_TTL, ACCESS_TTL, REFRESH_TTL = 10 * 60, 5 * 60, 60 * 60, 60 * 24 * 3600
TICKET_TTL = REQUEST_TTL


# ── підписи ───────────────────────────────────────────────────────────────────

def sign(secret: str, payload: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).rstrip(b"=")
    mac = base64.urlsafe_b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).rstrip(b"=")
    return f"{body.decode()}.{mac.decode()}"


def verify(secret: str, token: str) -> dict | None:
    """Підпис і термін (`exp`). Підробка чи прострочене → None."""
    try:
        body, mac = token.split(".", 1)
        good = base64.urlsafe_b64encode(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest()).rstrip(b"=")
        if not hmac.compare_digest(good.decode(), mac):
            return None
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) and data.get("exp", 0) >= time.time() else None


def _h(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


# ── сховище ───────────────────────────────────────────────────────────────────

_SCHEMA = """
create table if not exists clients (client_id text primary key, info text not null);
create table if not exists requests (id text primary key, client_id text not null, params text not null,
                                     expires_at integer not null);
create table if not exists grants (id integer primary key autoincrement, user_id integer not null,
    account_id integer not null, token_version integer not null, client_id text not null,
    client_name text not null, account_label text not null default '', created_at integer not null,
    last_used_at integer);
create table if not exists secrets (hash text primary key, grant_id integer not null, kind text not null,
                                    expires_at integer not null, extra text not null default '');
create index if not exists secrets_grant on secrets(grant_id);
create index if not exists grants_user on grants(user_id);
"""


class Store:
    """SQLite з одним з'єднанням і замком: записів мало (вхід раз на годину на людину)."""

    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.Lock()
        with self.lock:
            self.db.executescript(_SCHEMA)

    def q(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def one(self, sql: str, *args: Any) -> sqlite3.Row | None:
        rows = self.q(sql, *args)
        return rows[0] if rows else None

    def insert(self, sql: str, *args: Any) -> int:
        with self.lock:
            return self.db.execute(sql, args).lastrowid

    def drop_grant(self, grant_id: int) -> None:
        with self.lock:
            self.db.execute("delete from secrets where grant_id = ?", (grant_id,))
            self.db.execute("delete from grants where id = ?", (grant_id,))


class Code(AuthorizationCode):
    grant_id: int


class Refresh(RefreshToken):
    grant_id: int


class Access(AccessToken):
    grant_id: int


class Connector:
    def __init__(self, store: Store, secret: str, public_url: str, dashboard_url: str, dashboard_internal: str,
                 http: httpx.Client | None = None):
        if len(secret) < 32:
            raise ValueError("CONNECTOR_SECRET має бути випадковим рядком від 32 символів")
        self.s, self.secret = store, secret
        self.public_url, self.dashboard_url = public_url.rstrip("/"), dashboard_url.rstrip("/")
        self.http = http or httpx.Client(base_url=dashboard_internal.rstrip("/"), timeout=15.0)

    # секрети ───────────────────────────────────────────────────────────────
    def _secret(self, value: str, kind: str) -> sqlite3.Row | None:
        row = self.s.one("select * from secrets where hash = ? and kind = ?", _h(value), kind)
        if row and row["expires_at"] < time.time():
            self.s.q("delete from secrets where hash = ?", row["hash"])
            return None
        return row

    def _grant(self, grant_id: int) -> sqlite3.Row | None:
        return self.s.one("select * from grants where id = ?", grant_id)

    def _issue(self, grant_id: int, scopes: list[str]) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(40)
        now = int(time.time())
        self.s.insert("insert into secrets (hash, grant_id, kind, expires_at) values (?,?,?,?)",
                      _h(access), grant_id, "access", now + ACCESS_TTL)
        self.s.insert("insert into secrets (hash, grant_id, kind, expires_at) values (?,?,?,?)",
                      _h(refresh), grant_id, "refresh", now + REFRESH_TTL)
        return OAuthToken(access_token=access, token_type="Bearer", expires_in=ACCESS_TTL,
                          refresh_token=refresh, scope=" ".join(scopes) or None)

    # OAuthAuthorizationServerProvider ──────────────────────────────────────
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        row = self.s.one("select info from clients where client_id = ?", client_id)
        return OAuthClientInformationFull.model_validate_json(row["info"]) if row else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        self.s.insert("insert or replace into clients (client_id, info) values (?, ?)",
                      client_info.client_id, client_info.model_dump_json())

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        rid = secrets.token_urlsafe(24)
        self.s.insert("insert into requests (id, client_id, params, expires_at) values (?,?,?,?)",
                      rid, client.client_id, params.model_dump_json(), int(time.time()) + REQUEST_TTL)
        ticket = sign(self.secret, {"req": rid, "client_name": client.client_name or "Застосунок",
                                    "redirect_host": params.redirect_uri.host or "",
                                    "callback": f"{self.public_url}/oauth/callback",
                                    "exp": int(time.time()) + TICKET_TTL})
        return f"{self.dashboard_url}/connect?t={ticket}"

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str) -> Code | None:
        row = self._secret(authorization_code, "code")
        if row is None:
            return None
        x = json.loads(row["extra"])
        if x["client_id"] != client.client_id:
            return None
        return Code(code=authorization_code, grant_id=row["grant_id"], expires_at=row["expires_at"], **x)

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code: Code) -> OAuthToken:
        if not self.s.one("select 1 from secrets where hash = ?", _h(authorization_code.code)):
            raise TokenError("invalid_grant", "код уже використано")
        self.s.q("delete from secrets where hash = ?", _h(authorization_code.code))   # одноразовий
        if self._grant(authorization_code.grant_id) is None:
            raise TokenError("invalid_grant", "дозвіл відкликано")
        return self._issue(authorization_code.grant_id, authorization_code.scopes)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> Refresh | None:
        row = self._secret(refresh_token, "refresh")
        g = self._grant(row["grant_id"]) if row else None
        if g is None or g["client_id"] != client.client_id:
            return None
        return Refresh(token=refresh_token, client_id=client.client_id, scopes=[], expires_at=row["expires_at"],
                       grant_id=g["id"])

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: Refresh,
                                     scopes: list[str]) -> OAuthToken:
        if self._grant(refresh_token.grant_id) is None:
            raise TokenError("invalid_grant", "дозвіл відкликано")
        self.s.q("delete from secrets where hash = ?", _h(refresh_token.token))       # ротація
        return self._issue(refresh_token.grant_id, scopes)

    async def load_access_token(self, token: str) -> Access | None:
        row = self._secret(token, "access")
        g = self._grant(row["grant_id"]) if row else None
        if g is None:
            return None
        if not g["last_used_at"] or time.time() - g["last_used_at"] > 300:
            self.s.q("update grants set last_used_at = ? where id = ?", int(time.time()), g["id"])
        return Access(token=token, client_id=g["client_id"], scopes=[], expires_at=row["expires_at"], grant_id=g["id"])

    async def revoke_token(self, token: Access | Refresh) -> None:
        self.s.drop_grant(token.grant_id)

    # місток до дашборда ────────────────────────────────────────────────────
    def credentials(self, token: AccessToken) -> tuple[str, str, str]:
        """Для hosted: логін і пароль ПНС від дашборда; той сказав «ні» — дозволу більше немає."""
        g = self._grant(token.grant_id)          # type: ignore[attr-defined]
        if g is None:
            raise PermissionError("Доступ відкликано — підключи конектор ще раз")
        r = self.http.post("/internal/connector/credentials",
                           headers={"X-Connector-Secret": self.secret},
                           json={"user_id": g["user_id"], "account_id": g["account_id"],
                                 "token_version": g["token_version"]})
        if r.status_code in (403, 404):
            self.s.drop_grant(g["id"])
            raise PermissionError("Доступ більше не чинний (змінено пароль дашборда чи відключено "
                                  "акаунт ПНС) — підключи конектор ще раз")
        r.raise_for_status()
        d = r.json()
        return f"acc-{g['account_id']}", d["username"], d["password"]

    def callback(self, assertion: str) -> str:
        """Відповідь людини з дашборда → куди повернути її (застосунок з кодом чи з відмовою)."""
        a = verify(self.secret, assertion)
        if a is None or a.get("kind") != "consent":
            raise PermissionError("Підтвердження недійсне або прострочене — почни підключення ще раз")
        req = self.s.one("select * from requests where id = ?", a["req"])
        self.s.q("delete from requests where id = ?", a["req"])
        if req is None or req["expires_at"] < time.time():
            raise PermissionError("Запит застарів — почни підключення в застосунку ще раз")
        params = AuthorizationParams.model_validate_json(req["params"])
        redirect = str(params.redirect_uri)
        if not a.get("allow"):
            return construct_redirect_uri(redirect, error="access_denied", state=params.state)
        client = self.s.one("select info from clients where client_id = ?", req["client_id"])
        name = OAuthClientInformationFull.model_validate_json(client["info"]).client_name if client else None
        gid = self.s.insert(
            "insert into grants (user_id, account_id, token_version, client_id, client_name, account_label, created_at)"
            " values (?,?,?,?,?,?,?)", int(a["user_id"]), int(a["account_id"]), int(a["token_version"]),
            req["client_id"], name or "Застосунок", str(a.get("account_label", "")), int(time.time()))
        code = secrets.token_urlsafe(32)
        self.s.insert("insert into secrets (hash, grant_id, kind, expires_at, extra) values (?,?,?,?,?)",
                      _h(code), gid, "code", int(time.time()) + CODE_TTL, json.dumps({
                          "client_id": req["client_id"], "scopes": params.scopes or [],
                          "code_challenge": params.code_challenge, "redirect_uri": redirect,
                          "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
                          "resource": params.resource}))
        return construct_redirect_uri(redirect, code=code, state=params.state)

    def grants(self, user_id: int) -> list[dict]:
        return [dict(r) for r in self.s.q(
            "select id, client_name, account_id, account_label, created_at, last_used_at from grants"
            " where user_id = ? order by created_at desc", user_id)]

    def revoke(self, user_id: int, grant_id: int) -> bool:
        g = self._grant(grant_id)
        if g is None or g["user_id"] != user_id:
            return False
        self.s.drop_grant(grant_id)
        return True


# ── HTTP-застосунок ───────────────────────────────────────────────────────────

def build_app(conn: Connector):
    mcp = hosted.build(provider=conn, issuer_url=conn.public_url, resource_url=f"{conn.public_url}/mcp",
                       credentials=conn.credentials,
                       allowed_hosts=[conn.public_url.split("://", 1)[-1]])

    def internal(request: Request) -> bool:
        return hmac.compare_digest(request.headers.get("x-connector-secret", ""), conn.secret)

    @mcp.custom_route("/oauth/callback", methods=["GET"])
    async def callback(request: Request) -> Response:
        try:
            return RedirectResponse(conn.callback(request.query_params.get("a", "")), status_code=302)
        except PermissionError as e:
            return Response(str(e), status_code=400, media_type="text/plain; charset=utf-8")

    @mcp.custom_route("/internal/grants", methods=["GET"])
    async def grants(request: Request) -> Response:
        if not internal(request):
            return Response(status_code=403)
        return JSONResponse(conn.grants(int(request.query_params["user_id"])))

    @mcp.custom_route("/internal/grants/revoke", methods=["POST"])
    async def revoke(request: Request) -> Response:
        if not internal(request):
            return Response(status_code=403)
        body = await request.json()
        return JSONResponse({"ok": conn.revoke(int(body["user_id"]), int(body["grant_id"]))})

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    return mcp.streamable_http_app()


def from_env() -> Connector:
    public = os.environ.get("CONNECTOR_PUBLIC_URL", "https://pns-dashboard.com")
    return Connector(Store(os.environ.get("CONNECTOR_DB", "/data/connector.db")), os.environ["CONNECTOR_SECRET"],
                     public, os.environ.get("DASHBOARD_URL", public),
                     os.environ.get("DASHBOARD_INTERNAL_URL", "http://backend:8000"))


def main() -> None:
    import uvicorn
    uvicorn.run(build_app(from_env()), host=os.environ.get("CONNECTOR_HOST", "0.0.0.0"),
                port=int(os.environ.get("CONNECTOR_PORT", "8100")), proxy_headers=True,
                forwarded_allow_ips="*")


if __name__ == "__main__":
    main()
