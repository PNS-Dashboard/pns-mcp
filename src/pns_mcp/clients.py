"""Застосунки з MCP на цьому комп'ютері: чи є, чи підключено до них pns, підключити, відключити.

Конфіги міняємо точково: чужі сервери й решта налаштувань лишаються, попередня версія файлу —
поруч у .bak. Claude Code підключає його власна команда `claude mcp`, бо свій файл він сам
переписує під час роботи.
"""
from __future__ import annotations

import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

from pns_mcp import config

HOME = Path.home()
SYSTEM = platform.system()          # Darwin / Windows / Linux


def _appdata(*parts: str) -> Path:
    base = {"Darwin": HOME / "Library/Application Support",
            "Windows": Path(os.environ.get("APPDATA") or HOME / "AppData/Roaming")}.get(SYSTEM, HOME / ".config")
    return base.joinpath(*parts)


def which(name: str) -> str | None:
    """shutil.which, але й там, куди програми ставляться без запису в PATH: застосунок, який відкрив
    наше вікно (Claude Desktop на macOS), бачить лише системні теки."""
    extra = [str(HOME / ".local/bin"), "/opt/homebrew/bin", "/usr/local/bin"]
    return shutil.which(name, path=os.pathsep.join([os.environ.get("PATH", ""), *extra]))


def entry() -> dict:
    """Чим запускати сервер. Клон репозиторію — через uv: він сам доставить залежності після git pull.
    Встановлена програма — своїм файлом: теку, з якої ставили, можна видалити."""
    if config.flag("PNS_BUNDLE"):
        return {"command": sys.executable, "args": [str(config.PROJECT / "server.py")]}
    if (config.PROJECT / "pyproject.toml").is_file():
        uv = which("uv") or os.environ.get("UV") or "uv"
        return {"command": uv, "args": ["--directory", str(config.PROJECT), "run", "pns-mcp"]}
    exe = "pns-mcp.exe" if SYSTEM == "Windows" else "pns-mcp"
    return {"command": str(Path(sys.executable).with_name(exe)), "args": []}


# ── де в кого конфіг ──────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Client:
    title: str
    after: str                      # що зробити людині, щоб застосунок побачив зміни
    config: Path | None = None      # None — Claude Code, у нього своя команда
    key: str = "mcpServers"


_QUIT = {"Darwin": "Закрий Claude повністю (⌘Q) і відкрий знову.",
         "Windows": "Закрий Claude повністю: правою кнопкою на значок Claude біля годинника → Quit. Потім відкрий "
                    "знову."}.get(SYSTEM, "Закрий Claude повністю й відкрий знову.")

CLIENTS = {
    "desktop": Client("Claude Desktop", _QUIT,
                      _appdata("Claude", "claude_desktop_config.json")),
    "code": Client("Claude Code", "Почни нову сесію."),
    "cursor": Client("Cursor", "Перезапусти Cursor.", HOME / ".cursor/mcp.json"),
    "vscode": Client("VS Code (Copilot)", "Перезапусти VS Code і дозволь сервер pns, якщо він спитає.",
                     _appdata("Code", "User", "mcp.json"), "servers"),
    "codex": Client("Codex", "Перезапусти Codex.", HOME / ".codex/config.toml", "mcp_servers"),
    "gemini": Client("Gemini CLI", "Запусти gemini знову.", HOME / ".gemini/settings.json"),
    "windsurf": Client("Windsurf", "Перезапусти Windsurf.", HOME / ".codeium/windsurf/mcp_config.json"),
}


def desktop_configs() -> list[Path]:
    """Усі місця, де Claude Desktop може тримати конфіг.

    Версія з Microsoft Store (MSIX) не бачить %APPDATA%\\Claude: Windows підміняє їй AppData на
    %LOCALAPPDATA%\\Packages\\…Claude_<id>\\LocalCache\\Roaming. Пишемо туди, що є; не знайшли
    жодного — у стандартне місце."""
    found = []
    if SYSTEM == "Windows":
        local = Path(os.environ.get("LOCALAPPDATA") or HOME / "AppData/Local")
        found = [d / "claude_desktop_config.json"
                 for d in sorted(local.glob("Packages/*Claude_*/LocalCache/Roaming/Claude"))]
    std = CLIENTS["desktop"].config
    return [std, *found] if std.parent.is_dir() or not found else found


def files(cid: str) -> list[Path]:
    if cid == "desktop":
        return desktop_configs()
    if cid == "code":
        base = os.environ.get("CLAUDE_CONFIG_DIR")
        return [Path(base) / ".claude.json" if base else HOME / ".claude.json"]
    return [CLIENTS[cid].config]


def installed(cid: str) -> bool:
    if cid == "code":
        return bool(which("claude"))
    return any(f.parent.is_dir() for f in files(cid))


# ── стан ──────────────────────────────────────────────────────────────────────

def _load(path: Path) -> dict:
    """Конфіг застосунку. ValueError — файл є, але це не той формат: тоді ми його не чіпаємо."""
    if not path.exists():
        return {}
    text = path.read_text(encoding="utf-8-sig").strip()
    data = (tomllib.loads(text) if path.suffix == ".toml" else json.loads(text)) if text else {}
    if not isinstance(data, dict):
        raise ValueError("не той формат")
    return data


def _missing(command: str, args: list[str]) -> str:
    """Шлях у підключенні, якого вже немає: теку з pns-mcp перенесли чи видалили."""
    if not (os.path.isfile(command) or which(command)):
        return command or "команди"
    if "--directory" in args[:-1]:
        folder = args[args.index("--directory") + 1]
        return "" if Path(folder).is_dir() else folder
    return ""


def extension_installed() -> bool:
    """pns уже стоїть у Claude Desktop розширенням (.mcpb) — друге підключення лише подвоїть інструменти."""
    return any(any((f.parent / "Claude Extensions").glob("*pns-mcp*")) for f in desktop_configs())


def state(cid: str) -> dict:
    """state: on — підключено; other — підключено інакше (інша тека чи спосіб); broken — веде туди, де
    нічого немає; bad — конфіг не читається; off — не підключено."""
    client = CLIENTS[cid]
    out = {"id": cid, "title": client.title, "installed": installed(cid), "state": "off", "detail": "",
           "after": client.after}
    if cid == "desktop" and extension_installed():
        return {**out, "state": "on", "detail": "Підключено розширенням", "extension": True}
    # застосунок читає лише один зі своїх файлів, а який саме — не знаємо: показуємо найгірший стан
    found = [_state_at(path, client.key) for path in files(cid)]
    order = ["bad", "broken", "off", "other", "on"]
    worst, detail = min(found, key=lambda x: order.index(x[0]))
    return {**out, "state": worst, "detail": detail}


def _state_at(path: Path, key: str) -> tuple[str, str]:
    try:
        server = (_load(path).get(key) or {}).get("pns")
        command, args = str((server or {}).get("command") or ""), [str(a) for a in (server or {}).get("args") or []]
    except (OSError, ValueError, AttributeError, TypeError):
        return "bad", f"Не можу прочитати {path}"
    if not server:
        return "off", ""
    if gone := _missing(command, args):
        return "broken", f"Не працює: немає {gone}"
    if {"command": command, "args": args} != entry():
        return "other", "Підключено інакше: " + " ".join([command, *args])
    return "on", ""


def states() -> list[dict]:
    return [state(cid) for cid in CLIENTS]


# ── підключити / відключити ───────────────────────────────────────────────────

def snippet(cid: str) -> str:
    """Що вставити руками, якщо самі не змогли."""
    if cid == "code":
        parts = ["claude", "mcp", "add", "pns", "-s", "user", "--", entry()["command"], *entry()["args"]]
        return " ".join(f'"{p}"' if " " in p else p for p in parts)
    if cid == "codex":
        return _codex_block()
    return json.dumps({CLIENTS[cid].key: {"pns": _json_entry(cid, {})}}, ensure_ascii=False, indent=2)


def connect(cid: str) -> None:
    """Підключити pns (або виправити наявне підключення). Кидає RuntimeError з поясненням."""
    _change(cid, on=True)


def disconnect(cid: str) -> None:
    _change(cid, on=False)


def _change(cid: str, on: bool) -> None:
    if cid == "code":
        return _claude_code(on)
    for path in files(cid):
        if not on and not path.exists():
            continue
        try:
            if path.suffix == ".toml":
                text = _codex(path, on)
            else:
                data = _load(path)
                servers = data.setdefault(CLIENTS[cid].key, {})
                if on:
                    servers["pns"] = _json_entry(cid, servers.get("pns") or {})
                else:
                    servers.pop("pns", None)
                text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                shutil.copy2(path, path.with_name(path.name + ".bak"))
            config.save(path.resolve(), text)
        except (OSError, ValueError, AttributeError) as e:
            raise RuntimeError(f"Не вийшло змінити {path}: {e}") from e


def _json_entry(cid: str, old: dict) -> dict:
    """Наша команда поверх того, що було (вимикачі, тайм-аути людини лишаються). Логін і пароль з
    env прибираємо: вони важливіші за вікно налаштувань, тож новий пароль там не подіяв би."""
    env = {k: v for k, v in (old.get("env") or {}).items() if not k.startswith(("PNS_USERNAME", "PNS_PASSWORD"))}
    new = {**({"type": "stdio"} if cid == "vscode" else {}), **old, **entry()}
    new.pop("env", None)
    return {**new, "env": env} if env else new


def _codex_block() -> str:
    e = entry()
    return ("[mcp_servers.pns]\n"
            f"command = {json.dumps(e['command'], ensure_ascii=False)}\n"
            f"args = {json.dumps(e['args'], ensure_ascii=False)}\n"
            "tool_timeout_sec = 600\n")


def _codex(path: Path, on: bool) -> str:
    """config.toml без нашої старої таблиці (разом із підтаблицями) і з новою в кінці."""
    text = path.read_text(encoding="utf-8-sig") if path.exists() else ""
    tomllib.loads(text)                                # зіпсований файл не чіпаємо
    kept, ours = [], False
    for line in text.splitlines():
        if header := re.match(r"\s*\[+\s*([^\]]+?)\s*\]", line):
            ours = re.sub(r"[\s\"']", "", header.group(1)).split(".")[:2] == ["mcp_servers", "pns"]
        if not ours:
            kept.append(line)
    text = "\n".join(kept).rstrip() + "\n"
    if on:
        text = text.lstrip() + "\n" + _codex_block()
    tomllib.loads(text)
    return text


def _claude_code(on: bool) -> None:
    claude = which("claude")
    if not claude:
        raise RuntimeError("Не знайшов команду claude")

    def run(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run([claude, "mcp", *args], capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=60, env=config.outer_env(), stdin=subprocess.DEVNULL)
    try:
        run("remove", "pns", "-s", "user")             # add поверх наявного відмовляє: «already exists»
        if on:
            r = run("add", "pns", "-s", "user", "--", entry()["command"], *entry()["args"])
            if r.returncode != 0:
                raise RuntimeError(f"Claude Code відповів: {(r.stderr or r.stdout).strip()[:300]}")
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"Не вийшло запустити claude: {e}") from e
