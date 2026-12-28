"""Авторизация в Moodle ПНС ХНЕУ.

Флоу логина (классический Moodle):
  1. GET /login/index.php  → ставит cookie MoodleSession + отдаёт <input name="logintoken">
  2. POST /login/index.php  с username/password/logintoken
  3. при успехе — редирект, сессия аутентифицирована
  4. с любой залогиненной страницы достаём sesskey и userid

sesskey нужен для AJAX-вызовов, userid — для страниц отчётов по оценкам.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

import httpx
from bs4 import BeautifulSoup

_SESSKEY_RE = re.compile(r'"sesskey":"([^"]+)"')
# userid встречается и как data-userid="77541", и как "userid":77541
_USERID_RE = re.compile(r'userid["\s:=]+(\d+)')


class LoginError(RuntimeError):
    pass


class BadCredentials(LoginError):
    """Логін/пароль не підходять — полагодити може лише сам студент.

    Окремий клас, бо LoginError кидається і на «увійшли, але змінилась розмітка»:
    для людини це різні новини (зміни пароль vs зачекай), тож синк розрізняє їх
    за типом, а не за текстом повідомлення.
    """


@dataclass
class MoodleSession:
    client: httpx.Client
    sesskey: str
    userid: int
    fullname: str
    username: str = ""

    def close(self) -> None:
        self.client.close()

    def __enter__(self) -> "MoodleSession":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _extract_logintoken(html: str) -> str:
    soup = BeautifulSoup(html, "lxml")
    field = soup.find("input", attrs={"name": "logintoken"})
    return field["value"] if field and field.has_attr("value") else ""


def login(base_url: str, username: str, password: str) -> MoodleSession:
    """Логинимся и возвращаем готовую сессию с sesskey/userid."""
    client = httpx.Client(
        base_url=base_url,
        follow_redirects=True,
        timeout=30.0,
        headers={"User-Agent": "Mozilla/5.0 (pns-mcp)"},
    )

    # 1. страница логина → cookie + logintoken
    resp = client.get("/login/index.php")
    resp.raise_for_status()
    logintoken = _extract_logintoken(resp.text)

    # 2. отправляем креды
    resp = client.post(
        "/login/index.php",
        data={
            "username": username,
            "password": password,
            "logintoken": logintoken,
            "anchor": "",
            "rememberusername": "0",
        },
    )
    resp.raise_for_status()

    # 3. проверяем, что вошли: на странице логина при ошибке остаётся форма
    if "logintoken" in resp.text and "loginerrormessage" in resp.text:
        raise BadCredentials("Невірний логін або пароль (Moodle повернув форму з помилкою).")

    # 4. достаём sesskey/userid — берём с дашборда, там они точно есть
    dash = client.get("/my/")
    dash.raise_for_status()
    sesskey = _find(_SESSKEY_RE, dash.text)
    userid = _find(_USERID_RE, dash.text)
    if not sesskey or not userid:
        raise LoginError(
            "Увійшли, але не знайшли sesskey/userid — змінилась розмітка Moodle?"
        )

    fullname = _extract_fullname(dash.text)
    return MoodleSession(client=client, sesskey=sesskey, userid=int(userid), fullname=fullname,
                         username=username)


def _find(pattern: re.Pattern[str], text: str) -> str | None:
    m = pattern.search(text)
    return m.group(1) if m else None


def _extract_fullname(html: str) -> str:
    soup = BeautifulSoup(html, "lxml")
    el = soup.select_one(".usertext, .userbutton, [data-region='user-menu'] .name")
    return el.get_text(strip=True) if el else ""
