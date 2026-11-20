"""Майстер налаштування: `uv run pns-mcp-setup`.

1. Логін і пароль ПНС → .env (якщо ще немає).
2. Пробний вхід у ПНС — щоб помилку в паролі побачити зараз, а не в чаті з агентом.
3. Підключення до вибраних клієнтів з уже підставленими шляхами: сам дописує конфіг
   (з резервною копією) або друкує, що вставити.
"""
from __future__ import annotations

import getpass
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[2]
ENV = PROJECT / ".env"
HOME = Path.home()
SYSTEM = platform.system()          # Darwin / Windows / Linux


def _appdata(*parts: str) -> Path:
    base = {"Darwin": HOME / "Library/Application Support",
            "Windows": Path(os.environ.get("APPDATA", HOME / "AppData/Roaming"))}.get(SYSTEM, HOME / ".config")
    return base.joinpath(*parts)


def uv_path() -> str:
    return os.environ.get("UV") or shutil.which("uv") or "uv"


def server_args() -> list[str]:
    return ["--directory", str(PROJECT), "run", "pns-mcp"]


# клієнт → (назва, файл конфігу, ключ серверів) ; Claude Code і Codex — окремо
JSON_CLIENTS = {
    "desktop": ("Claude Desktop", _appdata("Claude", "claude_desktop_config.json"), "mcpServers"),
    "cursor": ("Cursor", HOME / ".cursor/mcp.json", "mcpServers"),
    "windsurf": ("Windsurf", HOME / ".codeium/windsurf/mcp_config.json", "mcpServers"),
    "gemini": ("Gemini CLI", HOME / ".gemini/settings.json", "mcpServers"),
    "vscode": ("VS Code (Copilot)", _appdata("Code", "User", "mcp.json"), "servers"),
}
MENU = [("code", "Claude Code"), *((k, v[0]) for k, v in JSON_CLIENTS.items()), ("codex", "Codex")]


def say(text: str = "") -> None:
    print(text, flush=True)


def ask_yes(question: str) -> bool:
    return input(f"{question} [Т/н] ").strip().lower() in ("", "т", "так", "y", "yes", "д", "да")


def read_env() -> dict[str, str]:
    out = {}
    if ENV.exists():
        for line in ENV.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, _, v = line.partition("=")
                out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def write_creds(user: str, pwd: str) -> None:
    set_env({"PNS_USERNAME": user, "PNS_PASSWORD": pwd})


def set_env(creds: dict[str, str]) -> None:
    """Задати ключі в .env: наявний рядок замінити, нового — дописати (решту не чіпаємо)."""
    src = ENV if ENV.exists() else PROJECT / ".env.example"
    lines = src.read_text(encoding="utf-8").splitlines() if src.exists() else []
    done = set()
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if key in creds:
            lines[i] = f"{key}={creds[key]}"
            done.add(key)
    lines += [f"{k}={v}" for k, v in creds.items() if k not in done]
    ENV.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if SYSTEM != "Windows":
        ENV.chmod(0o600)


def step_creds() -> tuple[str, str]:
    env = read_env()
    user, pwd = env.get("PNS_USERNAME", ""), env.get("PNS_PASSWORD", "")
    if user and pwd and ask_yes(f"У .env уже є логін {user}. Залишити його?"):
        return user, pwd
    say("Введи логін і пароль від pns.hneu.edu.ua. Вони збережуться лише у файлі .env на цьому комп'ютері.")
    user = input("Логін: ").strip()
    pwd = getpass.getpass("Пароль (символи не показуються): ")
    write_creds(user, pwd)
    say(f"✅ Збережено в {ENV}")
    return user, pwd


def step_extra_accounts() -> None:
    """Ще акаунти ПНС (друг, якому допомагаєш, друга освітня програма) — кожен під своїм ім'ям."""
    import re
    while ask_no("\nДодати ще один акаунт ПНС (наприклад, того, кому допомагаєш)?"):
        key = input("Коротке ім'я латиницею, без пробілів (наприклад, katya): ").strip()
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,30}", key):
            say("Лише латинські літери, цифри й _ — спробуй ще раз.")
            continue
        aliases = input("Як ти називаєш цю людину в розмові, через кому (наприклад, Катя, Катерина): ").strip()
        user = input("Логін ПНС: ").strip()
        pwd = getpass.getpass("Пароль ПНС (символи не показуються): ")
        if not step_check(user, pwd):
            continue
        k = key.upper()
        set_env({f"PNS_USERNAME__{k}": user, f"PNS_PASSWORD__{k}": pwd,
                 **({f"PNS_ALIASES__{k}": aliases} if aliases else {})})
        say(f"✅ Додано {key}. У розмові кажи «у {aliases.split(',')[0].strip() or key}…», а курси "
            f"цього акаунта лягатимуть у ~/ПНС/{(aliases.split(',')[0].strip() or key)}/.")


def step_submit() -> None:
    """Здача робіт — лише якщо людина сама цього хоче (і далі кожна — після її «так»)."""
    on = read_env().get("PNS_ALLOW_SUBMIT", "").strip().lower() in ("1", "true", "yes", "так")
    say("\nАгент уміє здавати роботи в ПНС (кожну — лише після твого «так»). За замовчуванням це вимкнено.")
    want = ask_yes("Залишити здачу ввімкненою?") if on else ask_no("Увімкнути здачу робіт?")
    set_env({"PNS_ALLOW_SUBMIT": "1" if want else "0"})
    say("✅ Здачу ввімкнено. Журнал здач — у ~/ПНС/Журнал здач.md." if want
        else "✅ Здачу вимкнено: агент лише перевірятиме роботу й дасть посилання, а здаєш ти сам.")


def step_quiz() -> None:
    """Тести — лише якщо людина сама цього хоче: старт забирає спробу, а відправку не скасувати."""
    on = read_env().get("PNS_ALLOW_QUIZ", "").strip().lower() in ("1", "true", "yes", "так")
    say("\nАгент уміє проходити тести в ПНС (починає й відправляє лише після твого «так»). "
        "За замовчуванням це вимкнено.")
    want = ask_yes("Залишити тести ввімкненими?") if on else ask_no("Увімкнути проходження тестів?")
    set_env({"PNS_ALLOW_QUIZ": "1" if want else "0"})
    say("✅ Тести ввімкнено. Кожен старт і завершення пишуться в ~/ПНС/Журнал здач.md." if want
        else "✅ Тести вимкнено: агент лише покаже інформацію про тест і дасть посилання.")


def ask_no(question: str) -> bool:
    return input(f"{question} [т/Н] ").strip().lower() in ("т", "так", "y", "yes", "д", "да")


def step_check(user: str, pwd: str) -> bool:
    from pns_mcp.moodle.auth import BadCredentials, login
    say("Пробую увійти в ПНС…")
    try:
        sess = login(os.environ.get("PNS_BASE_URL", "https://pns.hneu.edu.ua"), user, pwd)
    except BadCredentials:
        say("❌ ПНС не прийняв логін чи пароль. Запусти майстер ще раз і введи їх наново.")
        return False
    except Exception as e:  # noqa: BLE001 — мережа, ПНС лежить: людині треба причина, не traceback
        say(f"⚠️ Не вдалося достукатися до ПНС ({type(e).__name__}). Перевір інтернет і спробуй пізніше.")
        return False
    say(f"✅ Вхід вдався: {sess.fullname}")
    sess.client.close()
    return True


def merge_json(path: Path, key: str, entry: dict) -> None:
    data = {}
    if path.exists():
        raw = path.read_text(encoding="utf-8").strip()
        data = json.loads(raw) if raw else {}
        shutil.copy2(path, path.with_name(path.name + ".bak"))
    data.setdefault(key, {})["pns"] = entry
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def desktop_configs() -> list[Path]:
    """Усі місця, де Claude Desktop може тримати конфіг.

    Версія з Microsoft Store (MSIX) не бачить %APPDATA%\\Claude: Windows підміняє їй AppData
    на %LOCALAPPDATA%\\Packages\\Claude_<id>\\LocalCache\\Roaming. Пишемо туди, що є; не
    знайшли жодного — у стандартне місце."""
    found = []
    if SYSTEM == "Windows":
        local = Path(os.environ.get("LOCALAPPDATA", HOME / "AppData/Local"))
        found += [d / "LocalCache/Roaming/Claude/claude_desktop_config.json"
                  for d in sorted(local.glob("Packages/Claude_*")) if (d / "LocalCache/Roaming/Claude").is_dir()]
    std = JSON_CLIENTS["desktop"][1]
    if std.parent.is_dir() or not found:
        found.insert(0, std)
    return found


def connect_json(client: str) -> None:
    if client == "desktop":
        for path in desktop_configs():
            _connect_json_at(client, path)
        return
    _connect_json_at(client, JSON_CLIENTS[client][1])


def _connect_json_at(client: str, path: Path) -> None:
    title, _, key = JSON_CLIENTS[client]
    entry = {"command": uv_path(), "args": server_args()}
    if client == "vscode":
        entry = {"type": "stdio", **entry}
    if client == "desktop":
        say("⚠️ Спершу повністю закрий Claude Desktop (на Windows — і в треї), інакше він зітре зміни.")
    if ask_yes(f"Дописати pns у {path}?"):
        try:
            merge_json(path, key, entry)
            say(f"✅ {title}: готово (стара версія — у {path.name}.bak). Перезапусти {title}.")
            return
        except (OSError, ValueError) as e:
            say(f"⚠️ Не вийшло записати ({e}). Встав вручну:")
    say(json.dumps({key: {"pns": entry}}, ensure_ascii=False, indent=2))


def connect_code() -> None:
    cmd = ["claude", "mcp", "add", "pns", "-s", "user", "--", uv_path(), *server_args()]
    if shutil.which("claude") and ask_yes("Підключити до Claude Code зараз?"):
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0:
            say("✅ Claude Code: готово. Почни нову сесію.")
            return
        say(f"⚠️ Claude Code відповів: {(r.stderr or r.stdout).strip()}")
    say("Виконай у терміналі:\n  " + " ".join(f'"{c}"' if " " in c else c for c in cmd))


def connect_codex() -> None:
    path = HOME / ".codex/config.toml"
    block = ("\n[mcp_servers.pns]\n"
             f"command = {json.dumps(uv_path())}\n"
             f"args = {json.dumps(server_args(), ensure_ascii=False)}\n"
             "tool_timeout_sec = 600\n")
    if path.exists() and "[mcp_servers.pns]" in path.read_text(encoding="utf-8"):
        say(f"✅ Codex: pns уже є в {path}")
        return
    if ask_yes(f"Дописати pns у {path}?"):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(block)
        say("✅ Codex: готово. Перезапусти Codex.")
        return
    say(block)


def step_connect() -> None:
    say("\nДо яких застосунків підключити? Номери через кому (Enter — Claude Code):")
    for i, (_, title) in enumerate(MENU, 1):
        say(f"  {i}. {title}")
    raw = input("> ").strip() or "1"
    picked = [MENU[int(x) - 1][0] for x in raw.replace(" ", "").split(",") if x.isdigit() and 0 < int(x) <= len(MENU)]
    for client in picked:
        say(f"\n— {dict(MENU)[client]} —")
        if client == "code":
            connect_code()
        elif client == "codex":
            connect_codex()
        else:
            connect_json(client)


def update() -> None:
    """`uv run pns-mcp-setup --update`: свіжий код з GitHub і залежності, налаштування не чіпає."""
    say("⬇️ Оновлюю pns-mcp…")
    r = subprocess.run(["git", "-C", str(PROJECT), "pull", "--ff-only"], capture_output=True, text=True)
    if r.returncode != 0:
        say("⚠️ git не зміг оновити: " + (r.stderr or r.stdout).strip()[:300])
        say("Якщо ти щось міняв у файлах pns-mcp — збережи свої зміни деінде й спробуй ще раз.")
        sys.exit(1)
    say(r.stdout.strip() or "Уже найновіша версія.")
    subprocess.run([uv_path(), "sync", "--directory", str(PROJECT)], check=False)
    from importlib.metadata import version
    say(f"✅ Готово, версія {version('pns-mcp')}. Перезапусти Claude (повністю), щоб він її підхопив.")


def main() -> None:
    if "--update" in sys.argv[1:]:
        update()
        return
    if "--doctor" in sys.argv[1:]:
        from pns_mcp import doctor
        doctor.main()
        return
    from importlib.metadata import version
    say(f"👋 Налаштування pns-mcp {version('pns-mcp')} — помічника з навчання для ПНС ХНЕУ\n")
    try:
        user, pwd = step_creds()
        if not step_check(user, pwd):
            sys.exit(1)
        step_extra_accounts()
        step_submit()
        step_quiz()
        step_connect()
    except (KeyboardInterrupt, EOFError):
        say("\nПерервано. Запусти ще раз, коли будеш готовий.")
        sys.exit(1)
    say("\n🎉 Готово! Відкрий новий чат і спитай: «що мені здати?»")


if __name__ == "__main__":
    main()
