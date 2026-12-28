"""Самоперевірка: що саме не працює — текстом, який можна скинути тому, хто допомагає.

Паролів, повних логінів і шляху до домашньої теки у звіті немає.
"""
from __future__ import annotations

import json
import os
import platform
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from pns_mcp import clients, config, version

OK, BAD, WARN = "  [ок]    ", "  [збій]  ", "  [увага] "


def mask(login: str) -> str:
    return login[:2] + "•" * max(1, len(login) - 3) + login[-1:] if len(login) > 3 else "•••"


def check_account(name: str, user: str, pwd: str) -> list[str]:
    from pns_mcp.cabinet.personal_plan import fetch_personal_plan
    from pns_mcp.moodle import todo
    from pns_mcp.moodle.auth import BadCredentials, login
    from pns_mcp.moodle.ws import WS
    base = os.environ.get("PNS_BASE_URL", "https://pns.hneu.edu.ua")
    lines = [f"\nАкаунт {name} ({mask(user)})"]
    try:
        sess = login(base, user, pwd)
    except BadCredentials:
        return [*lines, BAD + "ПНС не прийняв логін чи пароль: введи їх наново у вікні налаштувань"]
    except Exception as e:  # noqa: BLE001
        return [*lines, BAD + f"ПНС недоступний ({type(e).__name__})"]
    with sess:
        lines.append(OK + "вхід у ПНС")
        try:
            ws = WS(base, user, pwd)
            lines.append(OK + f"мобільний API ПНС: курсів {len(ws.call('core_enrol_get_users_courses', userid=sess.userid))}")
            ws.close()
        except Exception as e:  # noqa: BLE001
            lines.append(BAD + f"мобільний API ПНС ({str(e)[:120]}): sync_course і tech_card не працюватимуть")
        try:
            plan = fetch_personal_plan(sess.userid, user)
            cur = todo.current_semester(plan.get("semesters") or [], datetime.now(ZoneInfo("Europe/Kyiv")))
            lines.append(OK + f"кабінет ХНЕУ: {cur['semester']}, предметів {len(cur.get('courses', []))}" if cur else
                         WARN + "кабінет ХНЕУ ще не виклав поточний семестр: предмети беремо з ПНС")
        except Exception as e:  # noqa: BLE001
            lines.append(WARN + f"кабінет ХНЕУ недоступний ({type(e).__name__}): розклад і план не працюватимуть")
    return lines


def check_start(timeout: float = 90) -> str:
    """Запустити сервер тією самою командою, що й застосунок, і дочекатись відповіді."""
    e, started = clients.entry(), time.monotonic()
    hello = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "doctor", "version": "1"}}}
    try:
        p = subprocess.Popen([e["command"], *e["args"]], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                             env=config.outer_env())
    except OSError as err:
        return BAD + f"сервер не запускається: {err}"
    killer = threading.Timer(timeout, p.kill)
    killer.start()
    try:
        p.stdin.write(json.dumps(hello) + "\n")
        p.stdin.flush()
        if '"serverInfo"' in p.stdout.readline():
            return OK + f"сервер запускається за {time.monotonic() - started:.1f} с"
        p.kill()
        return BAD + "сервер не запускається: " + (p.stderr.read().strip()[-400:] or "немає відповіді")
    except OSError:
        return BAD + "сервер не запускається: " + p.stderr.read().strip()[-400:]
    finally:
        killer.cancel()
        p.kill()


def check_clients() -> list[str]:
    lines = ["\nЗастосунки"]
    mark = {"on": OK, "other": WARN, "broken": BAD, "bad": BAD}
    for c in clients.states():
        if c["state"] in mark:
            lines.append(mark[c["state"]] + c["title"] + (f": {c['detail']}" if c["detail"] else ""))
    return lines if len(lines) > 1 else [*lines, WARN + "pns ще нікуди не підключено: зроби це у вікні налаштувань"]


def run() -> str:
    config.load()
    version._check()
    behind, branch = version._state["behind"], version._state["branch"]
    accounts = config.accounts()
    lines = [f"pns-mcp {version.__version__} · Python {platform.python_version()} · "
             f"{platform.system()} {platform.release()}",
             f"Налаштування: {config.path()}"]
    if behind:
        lines.append(WARN + "є новіша версія: " + version.HOW)
    elif branch:
        lines.append(WARN + f"гілка {branch}, не main: оновлення не перевіряю")
    lines.append(check_start())
    if not accounts:
        lines.append(BAD + "немає логіна й пароля ПНС: введи їх у вікні налаштувань")
    for name, (user, pwd) in accounts.items():
        lines += check_account(name, user, pwd)
    if not config.flag("PNS_BUNDLE"):          # розширення саме і є підключенням
        lines += check_clients()
    lines.append("\nПаролів і повних логінів тут немає: звіт можна скинути тому, хто допомагає.")
    return "\n".join(lines).replace(str(Path.home()), "~")
