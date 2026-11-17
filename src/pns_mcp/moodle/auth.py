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


# TLD — саме ЛІТЕРИ (>=2). Інакше регулярка ловила версії бібліотек із HTML як пошту:
# "mathjax@2.7.8", "select2@4.0.13" — і код підтвердження «надсилався» на mathjax@2.7.8.
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}")
# Корпоративні домени ХНЕУ — лише на них можна слати код, коли поля профілю не видно.
CORP_DOMAINS = ("hneu.net", "hneu.edu.ua")


def is_corp_email(value: str) -> bool:
    """Рядок — справжня адреса на корпоративному домені ХНЕУ?

    Домен звіряємо ТОЧНО (частина після останньої «@»), а не суфіксом усього рядка:
    v.endswith(("hneu.net", "hneu.edu.ua")) вважав своїми й attacker@evilhneu.net, і
    x@nothneu.edu.ua — класична пастка suffix-перевірки. Тут це не експлуатувалось
    (єдиний виклик стоїть ПІСЛЯ успішного входу в ПНС, тобто акаунт уже свій), але
    функція не має залежати від того, звідки її покличуть наступного разу.
    """
    v = (value or "").strip().lower()
    if not _EMAIL_RE.fullmatch(v):
        return False
    return v.rsplit("@", 1)[-1] in CORP_DOMAINS


def fetch_email(sess: "MoodleSession") -> str | None:
    """Корпоративна пошта акаунта зі сторінки редагування профілю.

    Беремо значення поля email (input name=email) або перший @hneu-адрес.
    """
    r = sess.client.get("/user/edit.php", params={"id": sess.userid})
    if r.status_code != 200:
        return None
    soup = BeautifulSoup(r.text, "lxml")
    field = soup.find("input", attrs={"name": "email"})
    if field and field.get("value"):
        val = field["value"].strip()
        if _EMAIL_RE.fullmatch(val):     # поле профілю авторитетне, домен будь-який
            return val
    # Фолбек — лише корпоративні адреси з тексту сторінки. Раніше тут стояло
    # `... or "@" in e`, а це ЗАВЖДИ істина (кожен збіг містить @), тож перевірка домену
    # була мертвою і поверталось просто перше, що знайшлось у HTML: версія MathJax або
    # службова пошта самого Moodle (moodlehneu@gmail.com) — тобто код підтвердження міг
    # піти чужій людині.
    for e in _EMAIL_RE.findall(r.text):
        if is_corp_email(e):     # точний домен, не суфікс — див. коментар у is_corp_email
            return e
    return None


def _find(pattern: re.Pattern[str], text: str) -> str | None:
    m = pattern.search(text)
    return m.group(1) if m else None


def _extract_fullname(html: str) -> str:
    soup = BeautifulSoup(html, "lxml")
    el = soup.select_one(".usertext, .userbutton, [data-region='user-menu'] .name")
    return el.get_text(strip=True) if el else ""
