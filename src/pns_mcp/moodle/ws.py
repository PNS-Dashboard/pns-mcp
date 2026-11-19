"""Мобільний веб-сервіс Moodle (/webservice/rest/server.php) за токеном.

Той самий логін/пароль, що й для веб-сесії, але токен видає /login/token.php
(service=moodle_mobile_app). Тут 367 функцій проти кількох ajax-enabled, і структуровані
відповіді замість HTML. Ще одна причина: get_*-функції не пишуть «перегляд» у журнал
курсу, а відкриття /mod/assign/view.php — пише (викладач бачить десятки переглядів).

Лише для читання структури. Файли качаємо веб-сесією (save_file), щоб токен не їздив у
посиланнях.
"""
from __future__ import annotations

import threading
from typing import Any

import httpx


class WSError(RuntimeError):
    pass


def flatten(params: dict[str, Any], prefix: str = "") -> dict[str, Any]:
    """Moodle REST хоче масиви й вкладені структури як name[0][key]=value."""
    out: dict[str, Any] = {}
    for k, v in params.items():
        key = f"{prefix}[{k}]" if prefix else str(k)
        if isinstance(v, (list, tuple)):
            v = dict(enumerate(v))
        if isinstance(v, dict):
            out.update(flatten(v, key))
        elif isinstance(v, bool):
            out[key] = int(v)
        else:
            out[key] = v
    return out


class WS:
    def __init__(self, base_url: str, username: str, password: str):
        self.base_url = base_url.rstrip("/")
        self._creds = (username, password)
        self._token: str | None = None
        self._lock = threading.Lock()
        self.http = httpx.Client(timeout=60.0, headers={"User-Agent": "Mozilla/5.0 (pns-mcp)"})

    def _login(self) -> str:
        user, pwd = self._creds
        r = self.http.post(f"{self.base_url}/login/token.php",
                           data={"username": user, "password": pwd, "service": "moodle_mobile_app"})
        r.raise_for_status()
        data = r.json()
        if "token" not in data:
            raise WSError(f"ПНС не видав токен: {data.get('error') or data}")
        self._token = data["token"]
        return self._token

    def call(self, fn: str, **params: Any) -> Any:
        for attempt in range(2):
            with self._lock:
                token = self._token or self._login()
            r = self.http.post(f"{self.base_url}/webservice/rest/server.php",
                               data={"wstoken": token, "wsfunction": fn, "moodlewsrestformat": "json",
                                     **flatten(params)})
            r.raise_for_status()
            data = r.json()
            if isinstance(data, dict) and data.get("exception"):
                if data.get("errorcode") == "invalidtoken" and attempt == 0:
                    self._token = None     # протух (вихід з мобільного застосунку видаляє токен)
                    continue
                raise WSError(f"{fn}: {data.get('message') or data.get('errorcode')}")
            return data
        raise WSError(f"{fn}: токен не приймається")

    def close(self) -> None:
        self.http.close()
