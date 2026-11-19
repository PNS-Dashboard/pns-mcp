"""Самоперевірка: `uv run pns-mcp-setup --doctor`.

Замість «у мене не працює» — звіт, який можна скинути текстом: версія, акаунти, вхід у ПНС,
мобільний API, кабінет, підключення до Claude. Паролів і повних логінів у звіті немає.
"""
from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from pns_mcp import setup, version

OK, BAD, WARN = "✅", "❌", "⚠️"


def mask(login: str) -> str:
    return login[:2] + "•" * max(1, len(login) - 3) + login[-1:] if len(login) > 3 else "•••"


def _accounts() -> dict[str, tuple[str, str]]:
    env = setup.read_env()
    for k, v in env.items():
        os.environ.setdefault(k, v)
    out = {}
    if env.get("PNS_USERNAME") and env.get("PNS_PASSWORD"):
        out["default"] = (env["PNS_USERNAME"], env["PNS_PASSWORD"])
    for k, v in env.items():
        if k.startswith("PNS_USERNAME__") and v and env.get("PNS_PASSWORD__" + k[14:]):
            out[k[14:].lower()] = (v, env["PNS_PASSWORD__" + k[14:]])
    return out


def check_account(name: str, user: str, pwd: str, lines: list[str]) -> None:
    from pns_mcp.cabinet.personal_plan import fetch_personal_plan
    from pns_mcp.moodle import todo
    from pns_mcp.moodle.auth import BadCredentials, login
    from pns_mcp.moodle.ws import WS
    base = os.environ.get("PNS_BASE_URL", "https://pns.hneu.edu.ua")
    lines.append(f"\nАкаунт {name} ({mask(user)}):")
    try:
        sess = login(base, user, pwd)
    except BadCredentials:
        lines.append(f"  {BAD} ПНС не прийняв логін чи пароль — виправ у .env або запусти майстер")
        return
    except Exception as e:  # noqa: BLE001
        lines.append(f"  {BAD} ПНС недоступний: {type(e).__name__}")
        return
    lines.append(f"  {OK} вхід у ПНС")
    try:
        ws = WS(base, user, pwd)
        n = len(ws.call("core_enrol_get_users_courses", userid=sess.userid))
        lines.append(f"  {OK} мобільний API ПНС: курсів {n}")
        ws.close()
    except Exception as e:  # noqa: BLE001
        lines.append(f"  {BAD} мобільний API ПНС: {str(e)[:120]} — sync_course і tech_card не працюватимуть")
    try:
        plan = fetch_personal_plan(sess.userid, user)
        cur = todo.current_semester(plan.get("semesters") or [], datetime.now(ZoneInfo("Europe/Kyiv")))
        if cur:
            lines.append(f"  {OK} кабінет ХНЕУ: {cur['semester']}, предметів {len(cur.get('courses', []))}")
        else:
            lines.append(f"  {WARN} кабінет ХНЕУ: поточний семестр ще не опубліковано — предмети братимуться з ПНС")
    except Exception as e:  # noqa: BLE001
        lines.append(f"  {WARN} кабінет ХНЕУ недоступний ({type(e).__name__}): розклад і план не працюватимуть")
    sess.client.close()


def check_clients(lines: list[str]) -> None:
    lines.append("\nПідключення:")
    found = False
    for path in setup.desktop_configs():
        if not path.exists():
            continue
        try:
            entry = (json.loads(path.read_text(encoding="utf-8") or "{}").get("mcpServers") or {}).get("pns")
        except ValueError:
            lines.append(f"  {BAD} Claude Desktop: конфіг зіпсований (не JSON) — {path}")
            continue
        if entry:
            found = True
            cmd = entry.get("command", "")
            ok = os.path.isfile(cmd) or shutil.which(cmd)
            lines.append(f"  {OK if ok else BAD} Claude Desktop: pns є" +
                         ("" if ok else f", але команди «{cmd}» не існує — запусти майстер ще раз"))
    if shutil.which("claude"):
        try:
            r = subprocess.run(["claude", "mcp", "list"], capture_output=True, text=True, timeout=60)
            line = next((x for x in r.stdout.splitlines() if x.startswith("pns:")), "")
            if line:
                found = True
                lines.append(f"  {OK if 'Connected' in line else BAD} Claude Code: {line.split(' - ')[-1].strip()}")
        except Exception:  # noqa: BLE001
            pass
    if not found:
        lines.append(f"  {WARN} pns не підключено ні до Claude Desktop, ні до Claude Code — запусти майстер")


def run() -> str:
    version._check()
    lines = [f"pns-mcp {version.__version__} · Python {platform.python_version()} · "
             f"{platform.system()} {platform.release()}"]
    lines.append(f"  {WARN} є новіша версія: uv run pns-mcp-setup --update" if version._state["behind"]
                 else f"  {OK} версія актуальна" if version._state["behind"] is False
                 else f"  {WARN} гілка {version._state['branch']}, не main — оновлення не перевіряю"
                 if version._state["branch"]
                 else f"  {WARN} не вдалося перевірити оновлення (немає git чи мережі)")
    accs = _accounts()
    if not accs:
        lines.append(f"\n{BAD} У .env немає логіна й пароля ПНС — запусти uv run pns-mcp-setup")
    for name, (user, pwd) in accs.items():
        check_account(name, user, pwd, lines)
    check_clients(lines)
    lines.append("\nЗвіт без паролів і повних логінів — його можна скинути тому, хто допомагає.")
    return "\n".join(lines)


def main() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    print("🩺 Перевіряю pns-mcp…", flush=True)
    print(run())
