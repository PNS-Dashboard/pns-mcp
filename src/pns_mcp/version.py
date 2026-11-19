"""Версія pns-mcp і чи є новіша — щоб людина зі старою версією дізналась про це від агента.

Перевірка — раз на запуск сервера, у фоні, через git самого клону (`git ls-remote`):
репозиторій приватний, тож без власних прав git на GitHub не зазирнути. Немає git, мережі
чи це не клон — просто мовчимо.
"""
from __future__ import annotations

import subprocess
import threading
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

PROJECT = Path(__file__).resolve().parents[2]

try:
    __version__ = version("pns-mcp")
except PackageNotFoundError:  # pragma: no cover — запуск без встановлення
    __version__ = "0"

_state: dict[str, str | bool | None] = {"behind": None, "checked": False, "branch": None}


def _git(*args: str, timeout: float = 8.0) -> str:
    return subprocess.run(["git", "-C", str(PROJECT), *args], capture_output=True, text=True,
                          timeout=timeout, check=True).stdout.strip()


def _check() -> None:
    try:
        branch = _git("rev-parse", "--abbrev-ref", "HEAD")
        if branch != "main":
            _state["branch"] = branch               # робоча гілка розробника — не нагадуємо
            return
        local = _git("rev-parse", "HEAD")
        remote = _git("ls-remote", "origin", "refs/heads/main", timeout=10).split()[0]
        _state["behind"] = local != remote and not _is_ancestor(remote, local)
    except Exception:  # noqa: BLE001 — нема git/мережі/доступу: оновлення просто не підкажемо
        pass
    finally:
        _state["checked"] = True


def _is_ancestor(a: str, b: str) -> bool:
    """a вже є в історії b (локально новіше, ніж на GitHub) — тоді оновлюватись нема чого."""
    try:
        _git("merge-base", "--is-ancestor", a, b)
        return True
    except Exception:  # noqa: BLE001 — коміту a локально немає, тобто він новіший
        return False


def start_check() -> None:
    threading.Thread(target=_check, daemon=True).start()


def update_note() -> str:
    """Рядок для відповідей агента, якщо є новіша версія; інакше порожньо."""
    if _state["behind"]:
        return ("ℹ️ Вийшла нова версія pns-mcp. Онови: у теці pns-mcp виконай "
                "`uv run pns-mcp-setup --update`, потім перезапусти Claude.")
    return ""
