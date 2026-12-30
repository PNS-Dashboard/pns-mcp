"""Розклад занять з «Єдиного кабінету» ХНЕУ (cabinet.hneu.edu.ua/schedule/).

Кабінет сам тягне розклад з rozklad.hneu.edu.ua і віддає його HTML через
/schedule/embed/<human_id>/?group_id=&week= — за JWT, який видає за Moodle userid
(без пароля). Парсер і потік — ті самі, що в pns-dashboard (backend/app/moodle/cabinet.py).

human_id — номер здобувача (= логін ПНС). Кабінет точніший: відає його сам у
/api/available_personal_plans/, тож логін є лише запасним варіантом.
"""
from __future__ import annotations

import os
import re

import httpx
from bs4 import BeautifulSoup


class CabinetError(RuntimeError):
    pass


def _base_url() -> str:
    return os.environ.get("CABINET_BASE_URL", "https://cabinet.hneu.edu.ua").rstrip("/")


def _headers() -> dict[str, str]:
    # Origin, який пропускає AllowOnlyCORSOriginsHosts (як у самого ПНС-порталу)
    origin = os.environ.get("PNS_BASE_URL", "https://pns.hneu.edu.ua").rstrip("/")
    return {"Origin": origin, "Referer": origin + "/", "User-Agent": "Mozilla/5.0 (pns-mcp)"}


def _client(timeout: float = 25.0) -> httpx.Client:
    return httpx.Client(base_url=_base_url(), headers=_headers(), timeout=timeout, follow_redirects=True)


_PLAN_ID_RE = re.compile(r"/personal_plan/(\d+)")
_GROUP_RE = re.compile(r"group_id=(\d+)")
_WEEK_RE = re.compile(r"week=(\d+)")
_TIME_RE = re.compile(r"\d{1,2}:\d{2}")
_DATE_RE = re.compile(r"(\d{1,2})\s+([а-яіїєґ']+)\s+(\d{4})")
_MONTHS_GEN = {"січня": 1, "лютого": 2, "березня": 3, "квітня": 4, "травня": 5,
               "червня": 6, "липня": 7, "серпня": 8, "вересня": 9, "жовтня": 10,
               "листопада": 11, "грудня": 12}


def get_token(pns_user_id: int, client: httpx.Client) -> str:
    """JWT доступу до кабінету за Moodle userid."""
    r = client.post("/api/auth/token/pns-user-id/", json={"pns_user_id": int(pns_user_id)})
    if r.status_code != 200:
        raise CabinetError(f"token {r.status_code}: {r.text[:120]}")
    data = r.json().get("data") or []
    token = data[0].get("access") if data else None
    if not token:
        raise CabinetError("у відповіді кабінету немає access-токена")
    return token


def get_available(token: str, client: httpx.Client) -> dict:
    """human_id і група здобувача з кабінету. Best-effort: без них беремо логін ПНС."""
    try:
        r = client.get("/api/available_personal_plans/", headers={"Authorization": f"Bearer {token}"})
        if r.status_code == 200:
            data = r.json().get("data") or []
            if data:
                m = _PLAN_ID_RE.search(data[0].get("url", "") or "")
                return {"human_id": m.group(1) if m else None, "group": data[0].get("group_name", "")}
    except (httpx.HTTPError, ValueError):
        pass
    return {"human_id": None, "group": ""}


def _sched_date(text: str) -> str | None:
    """'1 вересня 2025' → '2025-09-01'. Кабінет пише «сiчня» і «квiтня» з латинською i."""
    m = _DATE_RE.search(text.lower().replace("i", "і"))
    if not m:
        return None
    d, mon, y = m.groups()
    mn = _MONTHS_GEN.get(mon)
    return f"{y}-{mn:02d}-{int(d):02d}" if mn else None


def get_schedule_meta(human_id: str, token: str, client: httpx.Client) -> tuple[str | None, int | None]:
    """group_id і поточний тиждень зі сторінки /schedule/<human_id>/ (src iframe-а)."""
    r = client.get(f"/schedule/{human_id}/", headers={"Authorization": f"Bearer {token}"})
    if r.status_code != 200:
        return None, None
    g = _GROUP_RE.search(r.text)
    w = _WEEK_RE.search(r.text)
    return (g.group(1) if g else None), (int(w.group(1)) if w else None)


def parse_schedule(html: str) -> dict:
    """HTML тижневої сітки → {"days": [{weekday, date, date_text, lessons, ...}], "bands": [...]}.

    lessons: [{pair, time, subject, type, room, teacher, subgroup}]. Кілька предметів в одній
    комірці (підгрупи) — кілька element-table; у вихідних — суфікс "-small".
    """
    # Кабінет інколи віддає HTML-заглушку зі статусом 200 — це не розклад, а збій.
    if "fallback_schedule" in html or "тимчасово недоступний" in html:
        raise CabinetError("розклад тимчасово недоступний (кабінет віддав заглушку)")
    soup = BeautifulSoup(html, "lxml")
    days: list[dict] = []
    for h in soup.find_all(class_="header"):
        t = h.get_text(" ", strip=True)
        if not t:
            continue
        parts = t.split(None, 1)
        days.append({"weekday": parts[0], "date_text": parts[1] if len(parts) > 1 else "",
                     "date": _sched_date(t), "lessons": []})

    bands: list[dict] = []
    seen: set[int] = set()
    for row in soup.find_all("tr"):
        cells = row.find_all("td", recursive=False)
        if not cells or "pair" not in (cells[0].get("class") or []):
            continue
        ptxt = cells[0].get_text(" ", strip=True)
        pm = re.search(r"(\d+)\s*пара", ptxt)
        times = _TIME_RE.findall(ptxt)
        info = {"pair": int(pm.group(1)) if pm else None,
                "time": f"{times[0]}–{times[-1]}" if times else ""}
        if info["pair"] is not None and info["time"] and info["pair"] not in seen:
            seen.add(info["pair"])
            bands.append({"pair": info["pair"], "time": info["time"]})
        for di, cell in enumerate(cells[1:]):
            if di >= len(days):
                break
            for scope_el in _lesson_scopes(cell):
                subj = scope_el["subject"]
                scope = subj.find_parent(["div", "td", "tr"]) or scope_el["box"]

                def _g(name: str, _scope=scope, _box=scope_el["box"]) -> str:
                    el = _find(_scope, name) or _find(_box, name)
                    return el.get_text(" ", strip=True) if el else ""

                days[di]["lessons"].append({
                    **info, "subject": subj.get_text(" ", strip=True),
                    "type": _g("lessonType"), "room": _g("room"),
                    "teacher": _g("teacher"), "subgroup": _g("subgroup"),
                })
    return {"days": days, "bands": bands}


def _find(scope, name: str):
    return scope.find(id=name) or scope.find(id=f"{name}-small")


def _lesson_scopes(cell) -> list[dict]:
    """Пари предметів у комірці: {subject, box} для кожного непорожнього subject."""
    out: list[dict] = []
    boxes = cell.find_all(id="element-table") or [cell]
    for box in boxes:
        for subj in box.find_all(id="subject") + box.find_all(id="subject-small"):
            if subj.get_text(strip=True):
                out.append({"subject": subj, "box": box})
    return out


def fetch_schedule(pns_user_id: int, human_id: str, week: int | None = None,
                   timeout: float = 25.0) -> dict:
    """Тижневий розклад студента. week=None → поточний тиждень кабінету."""
    with _client(timeout) as c:
        token = get_token(pns_user_id, c)
        avail = get_available(token, c)
        hid = avail["human_id"] or human_id
        gid, cur_week = get_schedule_meta(hid, token, c)
        if not gid:
            raise CabinetError("кабінет не віддав group_id для розкладу")
        target = week or cur_week
        params = f"group_id={gid}" + (f"&week={target}" if target else "")
        r = c.get(f"/schedule/embed/{hid}/?{params}", headers={"Authorization": f"Bearer {token}"})
        r.raise_for_status()
        parsed = parse_schedule(r.text)
        return {"group": avail["group"], "week": target, "current_week": cur_week,
                "days": parsed["days"], "bands": parsed["bands"]}
