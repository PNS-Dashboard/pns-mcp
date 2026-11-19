"""Посещаемость (mod_attendance) на ПНС — чтение сессий.

Лише читання журналу. Самовідмітки тут немає навмисно: відмічається людина сама в ПНС.
Відкрите заняття видно за посиланням attendance.php?sessid=… (can_mark), але саму сторінку
не відкриваємо: з автостатусом ПНС записує присутність уже самим GET.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from pns_mcp.moodle.auth import MoodleSession
from pns_mcp.moodle.soup import main_soup

log = logging.getLogger("pns.parse")

# скорочення укр. місяців (родовий відмінок), перші 3 літери
_MONTHS_UK = {"січ": 1, "лют": 2, "бер": 3, "кві": 4, "тра": 5, "чер": 6,
              "лип": 7, "сер": 8, "вер": 9, "жов": 10, "лис": 11, "гру": 12}
_KYIV = ZoneInfo("Europe/Kyiv")
_DT_RE = re.compile(r"(\d{1,2})\s+([а-яіїєґ]{3,})\s+(\d{4})\D+(\d{1,2}):(\d{2})")


def parse_session_dt(date_text: str) -> datetime | None:
    """'чт 7 тра 2026 15:50PM' → datetime (UTC). Час сайту — за Києвом."""
    m = _DT_RE.search(date_text.lower())
    if not m:
        return None
    day, mon_s, year, hh, mm = m.groups()
    month = _MONTHS_UK.get(mon_s[:3])
    if not month:
        return None
    try:
        local = datetime(int(year), month, int(day), int(hh), int(mm), tzinfo=_KYIV)
        return local.astimezone(timezone.utc)
    except ValueError:
        return None

_CMID_RE = re.compile(r"/mod/attendance/view\.php\?id=(\d+)")
_SESSID_RE = re.compile(r"attendance\.php\?sessid=(\d+)")


@dataclass
class AttSession:
    date: str               # "чт 14 тра 2026 15:50"
    description: str         # "Регулярні заняття"
    status: str              # "Присутній" / "Відсутній" / "?" (не відмічено)
    points: str              # "1 / 1" / "? / 1"
    can_mark: bool           # відкрита для самовідмітки зараз
    sessid: int | None       # id сесії для сабміту (якщо відкрита)
    cmid: int | None = None  # модуль посещаемости
    module: str = ""         # назва журналу («Лекційні заняття») — курс має їх кілька


# «Відвідуваність (Лекційні заняття)» → «Лекційні заняття»: у курсі таких журналів
# буває кілька (лекції / лабораторні / окремо по групах), і в списку занять вони
# зливались в одну купу — однакові дати, не зрозуміти, де чия пара.
# Ріжемо ЛИШЕ дужки: спроба зрізати слово «Відвідуваність» з будь-якої назви давала
# уламки на кшталт «занять» і «лекцій» (на живих акаунтах таких 200 рядків) — назва
# без дужок лишається цілою, хай і довгою.
_MODULE_PARENS_RE = re.compile(r"\(([^)]{2,})\)\s*$")


def _module_label(text: str) -> str:
    name = " ".join((text or "").split())
    m = _MODULE_PARENS_RE.search(name)
    return m.group(1).strip() if m else name


def get_attendance_modules(sess: MoodleSession, course_id: int) -> list[tuple[int, str]]:
    """(cmid, коротка назва) усіх модулів посещаемости курсу, у порядку сторінки."""
    r = sess.client.get("/mod/attendance/index.php", params={"id": course_id})
    if r.status_code != 200:
        return []
    soup = BeautifulSoup(r.text, "lxml")
    out: list[tuple[int, str]] = []
    seen: set[int] = set()
    for a in soup.select("a[href*='/mod/attendance/view.php']"):
        m = _CMID_RE.search(a.get("href", ""))
        if not m:
            continue
        cmid = int(m.group(1))
        if cmid in seen:
            continue
        seen.add(cmid)
        out.append((cmid, _module_label(a.get_text(" ", strip=True))))
    return out


def get_attendance_cmids(sess: MoodleSession, course_id: int) -> list[int]:
    """cmid усіх модулів посещаемости в курсі."""
    return [cmid for cmid, _ in get_attendance_modules(sess, course_id)]


_INT_RE = re.compile(r"-?\d+")

# У колонці статусу Moodle іноді пише не статус, а «Запис студента на курс починається
# 9.09.2026»: заняття було ДО того, як людину зарахували. На живих акаунтах таких рядків
# понад тисяча у 15 людей — у списку занять вони виглядали як дивний статус-речення.
# Це не прогул і не присутність, тож показуємо прочерк.
_NOT_ENROLLED_RE = re.compile(r"^(запис студента на курс|enrol(?:l)?ment starts)", re.I)


def _status_text(raw: str) -> str:
    """Текст статусу заняття: «?» коли порожньо, «—» коли людини тоді ще не було на курсі."""
    if _NOT_ENROLLED_RE.match(raw.strip()):
        return "—"
    return raw or "?"


def _parse_sessions(soup: BeautifulSoup) -> list[AttSession]:
    target = None
    for t in soup.select("table"):
        heads = [th.get_text(strip=True) for th in t.select("th")]
        if any("Дата" in h for h in heads):
            target = t
            break
    if target is None:
        if soup.select("table"):
            log.warning("PARSE-EMPTY: attendance sessions table not found — markup changed?")
        return []
    out: list[AttSession] = []
    for row in target.select("tbody tr"):
        cells = row.select("td")
        # Відкрите заняття має ІНШУ форму рядка: Moodle зливає «Статус» і «Бали» в одну
        # комірку з colspan і кладе туди посилання «Відправити відвідуваність» — усього
        # 3 td замість 5. Стара перевірка (len < 4) викидала саме такий рядок, тож
        # can_mark не піднімався ЖОДНОГО разу, і авто-відмітка мовчала. Порогу вистачає
        # дати+опису; статус і бали читаємо через cell() лише коли вони справді є.
        if len(cells) < 2:
            continue
        sessid = None
        mark_link = row.select_one("a[href*='attendance.php?sessid=']")
        if mark_link:
            m = _SESSID_RE.search(mark_link.get("href", ""))
            sessid = int(m.group(1)) if m else None

        def cell(i: int) -> str:
            return cells[i].get_text(" ", strip=True) if i < len(cells) else ""

        # У відкритому рядку в cells[2] лежить текст посилання, а не статус — не плутаємо.
        open_now = sessid is not None
        out.append(AttSession(
            date=cell(0),
            description=cell(1),
            status="?" if open_now else _status_text(cell(2)),
            points="" if open_now else cell(3),
            can_mark=open_now, sessid=sessid))
    return out


# офіційна зведена таблиця Moodle (без th, рядки «Мітка: значення»)
_SUMMARY_KEYS = {
    "відвідані заняття": "attended",
    "загальна кількість занять": "total",
    "бали за всі відвідані заняття": "earned_attended",   # "X / Y"
    "бали за всі заняття": "earned_all",                   # "X / Z"
    "максимум можливих балів": "max_points",               # "M / M"
}


def parse_summary(soup: BeautifulSoup) -> dict:
    """Офіційна статистика модуля: відвідано/усього + бали (з вагами всіх статусів)."""
    raw: dict[str, str] = {}
    for t in soup.select("table"):
        if t.select("th"):
            continue  # таблиця занять, не зведення
        for tr in t.select("tr"):
            cells = tr.select("td, th")
            if len(cells) < 2:
                continue
            key = _SUMMARY_KEYS.get(cells[0].get_text(" ", strip=True).rstrip(":").strip().lower())
            if key:
                raw[key] = cells[-1].get_text(" ", strip=True)
    if not raw:
        log.warning("PARSE-EMPTY: attendance summary not found — markup changed?")
        return {}

    def first(s: str) -> int:
        m = _INT_RE.search(s or "")
        return int(m.group()) if m else 0

    def second(s: str) -> int:
        nums = _INT_RE.findall(s or "")
        return int(nums[1]) if len(nums) > 1 else 0

    earned = first(raw.get("earned_attended", raw.get("earned_all", "")))
    return {
        "attended": first(raw.get("attended", "0")),
        "total": first(raw.get("total", "0")),
        "earned": earned,
        "max_attended": second(raw.get("earned_attended", "")),
        "max_points": second(raw.get("max_points", "")) or first(raw.get("max_points", "")),
    }


def get_module_data(sess: MoodleSession, cmid: int) -> tuple[list[AttSession], dict]:
    """Сесії + офіційна зведена статистика одного модуля (один запит view.php).

    view=5 — «всі заняття» (інакше Moodle показує лише поточний період).
    """
    r = sess.client.get("/mod/attendance/view.php", params={"id": cmid, "view": 5})
    if r.status_code != 200:
        return [], {}
    soup = main_soup(r.text)
    return _parse_sessions(soup), parse_summary(soup)


def get_sessions(sess: MoodleSession, cmid: int) -> list[AttSession]:
    return get_module_data(sess, cmid)[0]


# (userid, курс) → [(cmid, назва)] з останнього запиту індексу. Повний синк перечитує
# індекс щоразу; частий прохід самовідмітки (cached=True) бере звідси. Список модулів
# курсу майже не змінюється, а індекс щохвилини по кожному курсу — третина часу
# проходу (прод, 13.10.2026: 73 с із 237). Свіжість — один повний синк.
_MODULES: dict[tuple[int, int], list[tuple[int, str]]] = {}


def get_course_modules(sess: MoodleSession, course_id: int,
                       cached: bool = False) -> list[tuple[int, list[AttSession], dict]]:
    """(cmid, сесії, зведення) по кожному модулю посещаемости курсу."""
    out: list[tuple[int, list[AttSession], dict]] = []
    key = (sess.userid, course_id)
    modules = _MODULES.get(key) if cached else None
    if modules is None:
        modules = _MODULES[key] = get_attendance_modules(sess, course_id)
    for cmid, label in modules:
        sessions, summary = get_module_data(sess, cmid)
        for s in sessions:
            s.cmid = cmid
            s.module = label
        out.append((cmid, sessions, summary))
    return out


def course_stats(modules: list[tuple[int, list[AttSession], dict]]) -> dict:
    """Агрегована офіційна статистика курсу (сума по модулях)."""
    agg = {"attended": 0, "total": 0, "earned": 0, "max_attended": 0, "max_points": 0}
    for _, _, sm in modules:
        for k in agg:
            agg[k] += sm.get(k, 0)
    return agg


def get_course_attendance(sess: MoodleSession, course_id: int) -> list[AttSession]:
    """Усі сесії всіх модулів посещаемості курсу (для деталей курсу)."""
    return [s for _, sessions, _ in get_course_modules(sess, course_id) for s in sessions]


# ── підсумок заняття: присутній / пропуск — незалежно від того, як викладач назвав статус
# Рахувати присутності балами («1 бал = 1 присутність») ламається, коли викладач дав
# статусам 0 балів: на проді курс із 13 «Присутній» по «0 / 0» показував «0 присутній,
# 13 пропущено». Назви статусів теж кастомні («Був», «П», «+»…). Тож дивимось на обидва:
# бали, коли вони є (рахує сам ПНС), інакше — назву; незнайоме з «0 / 0» не вважаємо
# пропуском — краще недорахувати, ніж налякати людину фальшивими прогулами.
_POINTS_RE = re.compile(r"(-?\d+(?:[.,]\d+)?)\s*/\s*(\d+(?:[.,]\d+)?)")
_PRESENT_RE = re.compile(r"^(присут|present|був|була|були|запізн|late|півпар|частков|онлайн|online|\+$|п$|пр$|p$)", re.I)
_ABSENT_RE = re.compile(r"^(відсут|absent|не\s*був|не\s*була|прогул|н$|нб$|н/б$|a$|-$|−$)", re.I)
_EXCUSED_RE = re.compile(r"^(поважн|excused|хвор|звільн|e$)", re.I)


def session_outcome(status: str | None, points: str | None) -> str | None:
    """'present' | 'absent' | 'excused' | None (ще не відмічено або не розібрати)."""
    st = (status or "").strip()
    if st in ("", "?", "—", "-"):
        return None if st != "-" else "absent"
    if _EXCUSED_RE.match(st):
        return "excused"
    m = _POINTS_RE.search(points or "")
    if m:
        got, mx = (float(x.replace(",", ".")) for x in m.groups())
        if mx > 0:                       # бали несуть сенс — їх рахує сам ПНС
            return "present" if got > 0 else "absent"
    if _PRESENT_RE.match(st):
        return "present"
    if _ABSENT_RE.match(st):
        return "absent"
    return None
