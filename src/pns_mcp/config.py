"""Налаштування pns-mcp: один файл .env, одне місце, де його читають і пишуть.

Де він лежить: поруч із кодом, якщо вже є там (клон репозиторію), інакше ~/.pns-mcp/.env —
тоді теку з програмою можна перенести чи видалити, а логін і пароль лишаться.

Змінні, які задав сам застосунок (конфіг MCP, вікно розширення Claude Desktop), важливіші за файл.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[2]
HOME_ENV = Path.home() / ".pns-mcp" / ".env"
DEFAULT = "default"

_USER_KEY = re.compile(r"PNS_USERNAME__([A-Za-z0-9_]+)", re.IGNORECASE)
_from_file: dict[str, str] = {}        # що в os.environ поклали ми, а не застосунок
_revision = 0


def path() -> Path:
    local = PROJECT / ".env"
    return local if local.is_file() else HOME_ENV


def read() -> dict[str, str]:
    try:       # utf-8-sig і replace: файл могли правити в Блокноті, а сервер через це не має падати
        text = path().read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return {}
    out = {}
    for line in text.splitlines():
        key, eq, value = line.partition("=")
        key, value = key.strip().upper(), value.strip()
        if not eq or not key or key.startswith("#"):
            continue
        if len(value) > 1 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]                    # рівно одна пара: лапка може бути частиною пароля
        out[key] = value
    return out


def _quote(value: str) -> str:
    if "\n" in value or "\r" in value:
        raise ValueError("Значення не може містити перенесення рядка")
    risky = value != value.strip() or (len(value) > 1 and value[0] == value[-1] and value[0] in "\"'")
    return f'"{value}"' if risky else value


def write(changes: dict[str, str | None]) -> None:
    """Змінити ключі (None — прибрати), решту файлу разом із коментарями лишити як є."""
    target = path().resolve()
    lines = target.read_text(encoding="utf-8-sig", errors="replace").splitlines() if target.exists() else []
    left = {k: None if v is None else f"{k}={_quote(v)}" for k, v in changes.items()}
    out = []
    for line in lines:
        key = line.partition("=")[0].strip().upper()
        if key not in changes:
            out.append(line)
        elif left.get(key):
            out.append(left.pop(key))
    out += [v for v in left.values() if v]
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    save(target, "\n".join(out) + "\n")


def adopt(folder: Path) -> None:
    """Перше встановлення поверх старої теки з .env: забрати її налаштування собі."""
    old = folder / ".env"
    if old.is_file() and not HOME_ENV.exists():
        HOME_ENV.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        save(HOME_ENV, old.read_text(encoding="utf-8-sig", errors="replace"))


def save(target: Path, text: str) -> None:
    """Записати файл одним рухом і лише для власника: обрив посередині не лишить половини."""
    tmp = target.with_name(target.name + ".tmp")
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp, target)


def load() -> int:
    """Файл → os.environ. → номер версії налаштувань: росте, коли щось змінилось."""
    global _revision
    new = {k: v for k, v in read().items() if k in _from_file or not os.environ.get(k)}
    if new == _from_file:
        return _revision
    for key in _from_file.keys() - new.keys():
        os.environ.pop(key, None)
    os.environ.update(new)
    _from_file.clear()
    _from_file.update(new)
    _revision += 1
    return _revision


def outer_env() -> dict[str, str]:
    """Оточення без того, що ми поклали з файлу: дочірнім процесам паролі ні до чого, а вікно
    налаштувань за ним відрізняє «задав застосунок» від «лежить у файлі»."""
    return {k: v for k, v in os.environ.items() if k not in _from_file}


def locked(key: str) -> bool:
    """Значення задав застосунок, тож змінювати його у файлі марно."""
    return bool(os.environ.get(key)) and key not in _from_file


def flag(key: str) -> bool:
    return (os.environ.get(key) or "").strip().lower() in ("1", "true", "yes", "так")


def folder(key: str, default: str) -> Path:
    return Path(os.path.expanduser(os.environ.get(key) or default))


def accounts() -> dict[str, tuple[str, str]]:
    """ім'я → (логін, пароль). На Windows ключі env завжди у верхньому регістрі, тож імена — у нижньому."""
    found: dict[str, tuple[str, str]] = {}
    user, pwd = os.environ.get("PNS_USERNAME"), os.environ.get("PNS_PASSWORD")
    if user and pwd:
        found[DEFAULT] = (user, pwd)
    for key in sorted(os.environ):
        if not (m := _USER_KEY.fullmatch(key)):
            continue
        name = m.group(1)
        pwd = os.environ.get(f"PNS_PASSWORD__{name}") or os.environ.get(f"PNS_PASSWORD__{name.upper()}")
        if os.environ[key] and pwd:
            found[name.lower()] = (os.environ[key], pwd)
    return found


def key(base: str, account: str) -> str:
    """PNS_USERNAME для основного акаунта, PNS_USERNAME__KATYA для інших."""
    return base if account == DEFAULT else f"{base}__{account.upper()}"
