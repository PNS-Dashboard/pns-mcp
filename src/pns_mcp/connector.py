"""Конектор ПНС для Claude, ChatGPT, Gemini та інших — окремий сервіс (`pns-mcp-connector`).

Людина в Claude додає посилання https://<сайт>/mcp. Відкривається НАША сторінка входу:
той самий логін і пароль, що на pns.hneu.edu.ua. Ми одразу пробуємо ними увійти в ПНС —
не пустив, то й дозволу немає. Пустив — видаємо застосунку код, і далі він питає від імені
людини. Ні від дашборда, ні від чого іншого сервіс не залежить.

Що зберігаємо: пароль ПНС — зашифрованим (Fernet, ключ із CONNECTOR_SECRET), бо без нього
сесію ПНС не відновити; коди й токени — лише sha256. Змінила людина пароль у ПНС —
старий більше не пускає, і конектор просить підключитися заново. Відключити доступ —
у самому застосунку (він кличе /revoke).

Інструменти — лише читання (hosted.LOCAL_ONLY): здачі робіт і відмітки тут немає.

Змінні: CONNECTOR_SECRET (обов'язково, від 32 символів), CONNECTOR_PUBLIC_URL,
CONNECTOR_DB (/data/connector.db), PNS_BASE_URL, CONNECTOR_ALLOWED_ORIGINS (ще Origin через кому,
якщо новий клієнт отримує 403 «Invalid Origin header»).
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
from html import escape
from pathlib import Path
from typing import Any, Callable

import anyio
from cryptography.fernet import Fernet
from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams,
                                      RefreshToken, TokenError, construct_redirect_uri)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from pns_mcp import hosted

REQUEST_TTL, CODE_TTL, ACCESS_TTL, REFRESH_TTL = 10 * 60, 5 * 60, 60 * 60, 60 * 24 * 3600
MAX_TRIES_PER_REQUEST = 5
MAX_FAILS_PER_IP, FAIL_WINDOW = 10, 15 * 60

# (логін, пароль) → (moodle userid, ПІБ); кидає BadCredentials. Тести підставляють своє.
LoginCheck = Callable[[str, str], tuple[int, str]]


def _h(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _fernet(secret: str) -> Fernet:
    return Fernet(base64.urlsafe_b64encode(hmac.new(secret.encode(), b"pns-connector-creds", hashlib.sha256).digest()))


def pns_login_check(base_url: str) -> LoginCheck:
    from pns_mcp.moodle.auth import login

    def check(username: str, password: str) -> tuple[int, str]:
        sess = login(base_url, username, password)
        try:
            return sess.userid, sess.fullname
        finally:
            sess.client.close()
    return check


# ── сховище ───────────────────────────────────────────────────────────────────

_SCHEMA = """
create table if not exists clients (client_id text primary key, info text not null);
create table if not exists requests (id text primary key, client_id text not null, params text not null,
                                     expires_at integer not null, tries integer not null default 0);
create table if not exists grants (id integer primary key autoincrement, pns_username text not null,
    moodle_userid integer, fullname text not null default '', password_enc text not null,
    client_id text not null, client_name text not null, created_at integer not null, last_used_at integer);
create table if not exists secrets (hash text primary key, grant_id integer not null, kind text not null,
                                    expires_at integer not null, extra text not null default '');
create index if not exists secrets_grant on secrets(grant_id);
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
    def __init__(self, store: Store, secret: str, public_url: str, login_check: LoginCheck):
        if len(secret) < 32:
            raise ValueError("CONNECTOR_SECRET має бути випадковим рядком від 32 символів")
        self.s, self.public_url, self.login_check = store, public_url.rstrip("/"), login_check
        self.box = _fernet(secret)
        self._fails: dict[str, list[float]] = {}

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
        return f"{self.public_url}/login?req={rid}"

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

    # вхід і облікові дані ──────────────────────────────────────────────────
    def credentials(self, token: AccessToken) -> tuple[str, str, str]:
        """Для hosted: логін і пароль ПНС цього дозволу."""
        g = self._grant(token.grant_id)          # type: ignore[attr-defined]
        if g is None:
            raise PermissionError("Доступ відкликано — підключи конектор ще раз")
        return f"u-{g['pns_username']}", g["pns_username"], self.box.decrypt(g["password_enc"].encode()).decode()

    def request_info(self, rid: str) -> dict | None:
        req = self.s.one("select * from requests where id = ?", rid)
        if req is None or req["expires_at"] < time.time():
            return None
        client = self.s.one("select info from clients where client_id = ?", req["client_id"])
        name = OAuthClientInformationFull.model_validate_json(client["info"]).client_name if client else None
        params = AuthorizationParams.model_validate_json(req["params"])
        return {"req": req, "params": params, "client_name": name or "Застосунок",
                "redirect_host": params.redirect_uri.host or ""}

    def _too_many(self, ip: str) -> bool:
        now = time.time()
        recent = [t for t in self._fails.get(ip, []) if now - t < FAIL_WINDOW]
        self._fails[ip] = recent
        return len(recent) >= MAX_FAILS_PER_IP

    def deny(self, rid: str) -> str:
        info = self.request_info(rid)
        if info is None:
            raise LookupError("Запит застарів — почни підключення в застосунку ще раз")
        self.s.q("delete from requests where id = ?", rid)
        return construct_redirect_uri(str(info["params"].redirect_uri), error="access_denied", state=info["params"].state)

    def sign_in(self, rid: str, username: str, password: str, ip: str = "") -> str:
        """Перевірити логін у ПНС і видати код. → куди повернути людину. Помилки — ValueError
        (текст для форми) чи LookupError (запит мертвий)."""
        from pns_mcp.moodle.auth import BadCredentials
        info = self.request_info(rid)
        if info is None:
            raise LookupError("Запит застарів — почни підключення в застосунку ще раз")
        if self._too_many(ip):
            raise ValueError("Забагато невдалих спроб — зачекай 15 хвилин")
        if info["req"]["tries"] >= MAX_TRIES_PER_REQUEST:
            self.s.q("delete from requests where id = ?", rid)
            raise LookupError("Забагато спроб — почни підключення в застосунку ще раз")
        self.s.q("update requests set tries = tries + 1 where id = ?", rid)
        username = username.strip()
        if not username or not password:
            raise ValueError("Введи логін і пароль від ПНС")
        try:
            userid, fullname = self.login_check(username, password)
        except BadCredentials:
            self._fails.setdefault(ip, []).append(time.time())
            raise ValueError("ПНС не прийняв логін чи пароль. Це ті самі, що на pns.hneu.edu.ua")
        except Exception:  # noqa: BLE001 — мережа чи ПНС лежить: людині — причина, не traceback
            raise ValueError("ПНС зараз не відповідає — спробуй за хвилину")
        self.s.q("delete from requests where id = ?", rid)
        params = info["params"]
        redirect = str(params.redirect_uri)
        gid = self.s.insert(
            "insert into grants (pns_username, moodle_userid, fullname, password_enc, client_id, client_name, created_at)"
            " values (?,?,?,?,?,?,?)", username, userid, fullname, self.box.encrypt(password.encode()).decode(),
            info["req"]["client_id"], info["client_name"], int(time.time()))
        code = secrets.token_urlsafe(32)
        self.s.insert("insert into secrets (hash, grant_id, kind, expires_at, extra) values (?,?,?,?,?)",
                      _h(code), gid, "code", int(time.time()) + CODE_TTL, json.dumps({
                          "client_id": info["req"]["client_id"], "scopes": params.scopes or [],
                          "code_challenge": params.code_challenge, "redirect_uri": redirect,
                          "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
                          "resource": params.resource}))
        return construct_redirect_uri(redirect, code=code, state=params.state)


# ── сторінка входу ────────────────────────────────────────────────────────────

_PAGE = """<!doctype html><html lang="uk"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Вхід у ПНС · pns-mcp</title>
<style>
:root{{--bg:#f2f4f8;--card:#fff;--text:#14161c;--muted:#6b7280;--line:#e3e6ee;--accent:#2b3a9b;--err:#b42318}}
@media (prefers-color-scheme:dark){{:root{{--bg:#111318;--card:#1a1d24;--text:#eef0f4;--muted:#9aa1ad;--line:#2a2e38;--accent:#7d8cff;--err:#ff8a7a}}}}
*{{box-sizing:border-box}}body{{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:var(--bg);color:var(--text);font:15px/1.45 -apple-system,"Segoe UI",Roboto,sans-serif;padding:16px}}
.card{{width:100%;max-width:400px;background:var(--card);border:1px solid var(--line);border-radius:22px;padding:26px;
box-shadow:0 10px 30px rgba(0,0,0,.06)}}
h1{{font-size:21px;line-height:1.25;margin:16px 0 6px}}.muted{{color:var(--muted);font-size:13px}}
ul{{padding:0;margin:16px 0;list-style:none;font-size:14px}}li{{margin:6px 0}}
label{{display:block;font-size:13px;color:var(--muted);margin:12px 0 4px}}
input{{width:100%;padding:11px 12px;border:1px solid var(--line);border-radius:12px;background:transparent;color:var(--text);font-size:15px}}
.row{{display:flex;gap:10px;margin-top:20px}}button{{flex:1;padding:12px;border-radius:12px;font-size:15px;font-weight:600;cursor:pointer;
border:1px solid var(--line);background:transparent;color:var(--text)}}button.go{{background:var(--accent);border-color:var(--accent);color:#fff}}
.err{{color:var(--err);font-size:14px;margin-top:12px}}.brand{{display:flex;align-items:center;gap:10px}}
</style></head><body><main class="card">
<div class="brand"><svg width="34" height="34" viewBox="0 0 32 32" aria-hidden="true"><rect width="32" height="32" rx="7" fill="#1c191c"/>
<rect x="11.5" y="11.5" width="14" height="14" rx="3.6" fill="#8a7245"/><rect x="7" y="7" width="14" height="14" rx="3.6" fill="#c9a86a"/></svg>
<span class="muted">pns-mcp · помічник з навчання</span></div>
{body}
</main></body></html>"""


def _form(info: dict, error: str = "", username: str = "") -> str:
    err = f'<p class="err" role="alert">{escape(error)}</p>' if error else ""
    return _PAGE.format(body=f"""
<h1>{escape(info['client_name'])} хоче доступ до твого ПНС</h1>
<p class="muted">Після входу повернешся на <b>{escape(info['redirect_host'])}</b></p>
<ul><li>✅ курси, роботи й терміни, оцінки, розклад, тех. карти</li>
<li>🚫 здавати роботи й відмічатися — ні, це робиш лише ти</li></ul>
<form method="post" action="/login" autocomplete="on">
<input type="hidden" name="req" value="{escape(info['req']['id'])}">
<label for="u">Логін ПНС</label><input id="u" name="username" value="{escape(username)}" autocomplete="username" required autofocus>
<label for="p">Пароль ПНС</label><input id="p" name="password" type="password" autocomplete="current-password" required>
<p class="muted">Ті самі, що на pns.hneu.edu.ua. Вхід через Google тут не працює.</p>
{err}
<div class="row"><button type="submit" name="action" value="deny" formnovalidate>Скасувати</button>
<button class="go" type="submit" name="action" value="allow">Увійти й дозволити</button></div>
</form>""")


def _message(title: str, text: str, status: int = 400) -> HTMLResponse:
    return _html(_PAGE.format(body=f"<h1>{escape(title)}</h1><p class='muted'>{escape(text)}</p>"), status)


def _html(body: str, status: int = 200) -> HTMLResponse:
    return HTMLResponse(body, status_code=status, headers={
        "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src data:; frame-ancestors 'none'"})


# ── HTTP-застосунок ───────────────────────────────────────────────────────────

def build_app(conn: Connector):
    mcp = hosted.build(provider=conn, issuer_url=conn.public_url, resource_url=f"{conn.public_url}/mcp",
                       credentials=conn.credentials,
                       allowed_hosts=[conn.public_url.split("://", 1)[-1]],
                       extra_origins=[o.strip() for o in os.environ.get("CONNECTOR_ALLOWED_ORIGINS", "").split(",")
                                      if o.strip()])

    @mcp.custom_route("/login", methods=["GET"])
    async def login_page(request: Request) -> Response:
        info = conn.request_info(request.query_params.get("req", ""))
        if info is None:
            return _message("Посилання застаріло", "Почни підключення в застосунку ще раз.")
        return _html(_form(info))

    @mcp.custom_route("/login", methods=["POST"])
    async def login_submit(request: Request) -> Response:
        form = await request.form()
        rid = str(form.get("req", ""))
        try:
            if form.get("action") == "deny":
                return RedirectResponse(conn.deny(rid), status_code=303)
            ip = request.client.host if request.client else ""
            url = await anyio.to_thread.run_sync(conn.sign_in, rid, str(form.get("username", "")),
                                                 str(form.get("password", "")), ip)
            return RedirectResponse(url, status_code=303)
        except LookupError as e:
            return _message("Не вийшло", str(e))
        except ValueError as e:
            info = conn.request_info(rid)
            if info is None:
                return _message("Не вийшло", str(e))
            return _html(_form(info, str(e), str(form.get("username", ""))), 400)

    @mcp.custom_route("/health", methods=["GET"])
    async def health(_: Request) -> Response:
        return JSONResponse({"status": "ok"})

    return mcp.streamable_http_app()


def from_env() -> Connector:
    base = os.environ.get("PNS_BASE_URL", "https://pns.hneu.edu.ua").rstrip("/")
    return Connector(Store(os.environ.get("CONNECTOR_DB", "/data/connector.db")), os.environ["CONNECTOR_SECRET"],
                     os.environ.get("CONNECTOR_PUBLIC_URL", "http://localhost:8100"), pns_login_check(base))


def main() -> None:
    import uvicorn
    uvicorn.run(build_app(from_env()), host=os.environ.get("CONNECTOR_HOST", "0.0.0.0"),
                port=int(os.environ.get("CONNECTOR_PORT", "8100")), proxy_headers=True,
                forwarded_allow_ips="*")


if __name__ == "__main__":
    main()
