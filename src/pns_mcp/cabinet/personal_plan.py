"""Індивідуальний план здобувача з «Єдиного кабінету» ХНЕУ (cabinet.hneu.edu.ua/personal_plan/).

Тут зберігаються оцінки за ВСІ семестри — ПНС показує лише поточні курси.
Токен, human_id і група беруться так само, як у розкладі (див. schedule.py).
Парсер — той самий, що в pns-dashboard (backend/app/moodle/cabinet.py).
"""
from __future__ import annotations

import re

import httpx
from bs4 import BeautifulSoup

from pns_mcp.cabinet.schedule import CabinetError, _client, get_available, get_token

_SEM_RE = re.compile(r"(\d+)-й\s+семестр\s*(?:\(([^)]+)\))?", re.IGNORECASE)
_NUM_RE = re.compile(r"-?\d+(?:[.,]\d+)?")


def _grade(text: str) -> tuple[float | None, str]:
    raw = " ".join((text or "").split())
    m = _NUM_RE.search(raw)
    return (float(m.group().replace(",", ".")), raw) if m else (None, raw)


def get_personal_plan(human_id: str, token: str, client: httpx.Client) -> list[dict]:
    """Семестри з предметами, новіші зверху.

    [{"semester": "1-й семестр (2025-26 н.р.)", "n": 1,
      "courses": [{"name","grade","grade_raw","hours","credits","teacher","date","kind"}]}]
    kind: "exam" | "zalik" | "" — з секції плану (ЕКЗАМЕНИ / ЗАЛІКИ…).
    """
    r = client.get(f"/personal_plan/{human_id}/", headers={"Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        raise CabinetError(f"plan {r.status_code}")
    soup = BeautifulSoup(r.text, "lxml")
    semesters: dict[str, dict] = {}
    for table in soup.select("table"):
        head = table.select_one("tr")
        if not head or "з/п" not in head.get_text(" ", strip=True):
            continue  # не таблиця предметів
        sem_node = table.find_previous(string=_SEM_RE)
        if not sem_node:
            continue
        sem_label = " ".join(str(sem_node).split())
        m = _SEM_RE.search(sem_label)
        sem_n = int(m.group(1)) if m else 0
        sec_node = table.find_previous(string=re.compile(r"ЕКЗАМЕН|ЗАЛІК", re.IGNORECASE))
        sec = str(sec_node).upper() if sec_node else ""
        kind = "exam" if "ЕКЗАМЕН" in sec else "zalik" if "ЗАЛІК" in sec else ""

        sem = semesters.setdefault(sem_label, {"semester": sem_label, "n": sem_n, "courses": []})
        for tr in table.select("tr"):
            cells = [td.get_text(" ", strip=True) for td in tr.select("td, th")]
            if len(cells) < 7 or not cells[0].isdigit():
                continue  # заголовки/підзаголовки
            grade, graw = _grade(cells[5])
            sem["courses"].append({
                "name": cells[1], "grade": grade, "grade_raw": graw,
                "hours": cells[2], "credits": cells[3], "teacher": cells[4],
                "date": cells[6], "kind": kind,
            })
    return [s for s in sorted(semesters.values(), key=lambda s: s["n"], reverse=True) if s["courses"]]


def fetch_personal_plan(pns_user_id: int, human_id: str, timeout: float = 25.0) -> dict:
    """Повний цикл: токен → human_id з кабінету → план + група."""
    with _client(timeout) as c:
        token = get_token(pns_user_id, c)
        avail = get_available(token, c)
        hid = avail["human_id"] or human_id
        return {"group": avail["group"], "semesters": get_personal_plan(hid, token, c)}
