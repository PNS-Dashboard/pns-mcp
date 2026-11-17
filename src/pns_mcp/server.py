"""MCP-сервер ПНС ХНЕУ (pns.hneu.edu.ua): Claude ходить у Moodle напряму від імені студента.

Налаштування — змінні оточення (або файл .env у корені проєкту):
    PNS_USERNAME  логін ПНС
    PNS_PASSWORD  пароль ПНС
    PNS_BASE_URL  за замовчуванням https://pns.hneu.edu.ua

Сесія Moodle живе в пам'яті процесу: логін при першому виклику, а коли ПНС
викидає на сторінку входу чи AJAX каже «потрібен вхід» — один перелогін і повтор.
"""
from __future__ import annotations

import dataclasses
import os
import threading
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, TypeVar
from zoneinfo import ZoneInfo

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from pns_mcp.cabinet import personal_plan as cabinet_plan
from pns_mcp.cabinet import schedule as cabinet_schedule
from pns_mcp.moodle import attendance as att
from pns_mcp.moodle import client as ajax
from pns_mcp.moodle import grades
from pns_mcp.moodle import search as search_mod
from pns_mcp.moodle.assign_page import parse_assign_intro
from pns_mcp.moodle.auth import BadCredentials, MoodleSession, login
from pns_mcp.moodle.course_page import parse_course_page
from pns_mcp.moodle.soup import main_soup


def _load_env_file() -> None:
    path = Path(__file__).resolve().parents[2] / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


_load_env_file()
BASE_URL = os.environ.get("PNS_BASE_URL", "https://pns.hneu.edu.ua").rstrip("/")
_KYIV = ZoneInfo("Europe/Kyiv")

mcp = FastMCP("pns-hneu")
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True)


# ── сесія ─────────────────────────────────────────────────────────────────────

class SessionExpired(RuntimeError):
    pass


_sess: MoodleSession | None = None
_lock = threading.Lock()
T = TypeVar("T")


def _expiry_hook(r: httpx.Response) -> None:
    """Після входу ми ніколи самі не йдемо на /login/ — отже це протухла сесія."""
    if "/login/index.php" in r.headers.get("location", "") or r.request.url.path == "/login/index.php":
        raise SessionExpired("сесія ПНС завершилась")


def _new_session() -> MoodleSession:
    user, pwd = os.environ.get("PNS_USERNAME"), os.environ.get("PNS_PASSWORD")
    if not user or not pwd:
        raise RuntimeError("Немає PNS_USERNAME / PNS_PASSWORD — задай їх у .env чи в конфігу MCP")
    try:
        sess = login(BASE_URL, user, pwd)
    except BadCredentials as e:
        raise RuntimeError(f"ПНС не прийняв логін/пароль: {e}") from e
    sess.client.event_hooks["response"].append(_expiry_hook)
    return sess


def _run(fn: Callable[[MoodleSession], T]) -> T:
    """Виконати fn із живою сесією; протухла → перелогін і ще одна спроба."""
    global _sess
    with _lock:
        for attempt in range(2):
            if _sess is None:
                _sess = _new_session()
            try:
                return fn(_sess)
            # AjaxError — теж: протухлий sesskey ПНС описує по-різному («сеанс закінчився»,
            # servicerequireslogin, invalidsesskey), тож свіжа сесія — найпростіша перевірка
            except (SessionExpired, ajax.AjaxError):
                if attempt:
                    raise
                _sess.close()
                _sess = None
        raise AssertionError("unreachable")


def _plain(obj: Any) -> Any:
    """Датакласи → dict, datetime → ISO за Києвом (Claude бачить місцевий час)."""
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {k: _plain(v) for k, v in dataclasses.asdict(obj).items()}
    if isinstance(obj, datetime):
        return obj.astimezone(_KYIV).isoformat(timespec="minutes")
    if isinstance(obj, dict):
        return {k: _plain(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(v) for v in obj]
    return obj


# ── профіль і курси ───────────────────────────────────────────────────────────

@mcp.tool(annotations=READ)
def whoami() -> dict:
    """Під ким залогінений сервер у ПНС: userid і ПІБ."""
    return _run(lambda s: {"userid": s.userid, "fullname": s.fullname, "base_url": BASE_URL})


@mcp.tool(annotations=READ)
def list_courses(include_hidden: bool = False) -> list[dict]:
    """Усі курси, на які зарахований студент (id — moodle id для інших інструментів).
    include_hidden=True — разом з архівними/прихованими."""
    courses = _run(ajax.get_all_courses)
    return _plain([c for c in courses if include_hidden or not c.hidden])


@mcp.tool(annotations=READ)
def deadlines(days_ahead: int = 60) -> list[dict]:
    """Найближчі події календаря ПНС (здача робіт, тести) на days_ahead днів уперед.
    actionable=False — дію вже виконано (робота здана)."""
    def go(s: MoodleSession) -> list[dict]:
        names = {c.id: c.fullname for c in ajax.get_all_courses(s)}
        out = []
        for d in ajax.get_deadlines(s, days_ahead=max(1, min(180, days_ahead))):
            row = _plain(d)
            row["course"] = names.get(d.course_id, "")
            out.append(row)
        return out
    return _run(go)


# ── розклад ───────────────────────────────────────────────────────────────────

@mcp.tool(annotations=READ)
def schedule(week: int | None = None) -> dict:
    """Тижневий розклад занять з «Єдиного кабінету» ХНЕУ (cabinet.hneu.edu.ua/schedule/).
    week=None — поточний тиждень; інший тиждень — його номер (поле week/current_week).
    days: [{weekday, date, lessons: [{pair, time, subject, type, room, teacher, subgroup}]}]."""
    def go(s: MoodleSession) -> dict:
        return cabinet_schedule.fetch_schedule(
            s.userid, os.environ.get("PNS_USERNAME", ""), week)
    return _plain(_run(go))


# ── індивідуальний план (усі семестри) ────────────────────────────────────────

@mcp.tool(annotations=READ)
def personal_plan() -> dict:
    """Індивідуальний план з «Єдиного кабінету» ХНЕУ: оцінки з предметів за ВСІ семестри.
    semesters: [{semester, n, courses: [{name, grade, grade_raw, hours, credits, teacher, date,
    kind}]}], новіші семестри першими. kind: exam (екзамен) | zalik (залік) | ""."""
    def go(s: MoodleSession) -> dict:
        return cabinet_plan.fetch_personal_plan(
            s.userid, os.environ.get("PNS_USERNAME", ""))
    return _plain(_run(go))


# ── оцінки ────────────────────────────────────────────────────────────────────

@mcp.tool(annotations=READ)
def grades_overview() -> list[dict]:
    """Підсумкові бали по всіх курсах (звіт «Огляд оцінок» ПНС), з ECTS якщо є."""
    return _plain(_run(grades.get_overview))


@mcp.tool(annotations=READ)
def course_grades(course_id: int) -> dict:
    """Детальні оцінки курсу: кожне завдання з балом, діапазоном, відгуком викладача і
    статусом здачі (graded / submitted / not_submitted), плюс підсумок курсу."""
    items = _run(lambda s: grades.get_course_grades(s, course_id))
    total, total_raw = grades.course_total(items)
    return {
        "total": total,
        "total_raw": total_raw,
        "items": _plain([i for i in items if not i.is_header]),
    }


# ── вміст курсу ───────────────────────────────────────────────────────────────

@mcp.tool(annotations=READ)
def course_contents(course_id: int) -> list[dict]:
    """Структура сторінки курсу: секції (теми) і модулі в них — матеріали, завдання,
    тести, Zoom, журнали відвідуваності; з посиланнями та обмеженнями доступу."""
    def go(s: MoodleSession) -> list[dict]:
        r = s.client.get("/course/view.php", params={"id": course_id})
        r.raise_for_status()
        sections = parse_course_page(r.text)
        if sections is None:
            raise RuntimeError("Не вдалось розібрати сторінку курсу (немає доступу чи змінилась верстка)")
        rows = _plain(sections)
        for sec in rows:          # HTML-копії тексту лише роздувають відповідь
            sec.pop("summary_html", None)
            for m in sec["modules"]:
                m.pop("html", None)
        return rows
    return _run(go)


@mcp.tool(annotations=READ)
def assignment(cmid: int) -> dict:
    """Умова завдання (mod/assign) і прикріплені файли. cmid — id модуля з course_contents."""
    def go(s: MoodleSession) -> dict:
        r = s.client.get("/mod/assign/view.php", params={"id": cmid})
        r.raise_for_status()
        parsed = parse_assign_intro(r.text)
        if parsed is None:
            raise RuntimeError("Це не сторінка завдання або немає доступу")
        text, files, _ = parsed
        return {"text": text, "files": files, "url": f"{BASE_URL}/mod/assign/view.php?id={cmid}"}
    return _run(go)


@mcp.tool(annotations=READ)
def search(query: str, category: str = "core-course-content", my_courses_only: bool = False) -> list[dict]:
    """Глобальний пошук ПНС (як сторінка «Пошук»). category: core-all (усі),
    core-course-content (зміст курсу, за замовчуванням), core-courses (курси), core-users (користувачі).
    my_courses_only=True — лише у курсах, на які записаний студент."""
    if category not in search_mod.CATEGORIES:
        raise ValueError(f"category має бути одним із: {', '.join(search_mod.CATEGORIES)}")
    return _plain(_run(lambda s: search_mod.search(s.client, query, category, my_courses_only)))


@mcp.tool(annotations=READ)
def read_page(path: str, max_chars: int = 8000) -> dict:
    """Текст будь-якої сторінки ПНС (лише основний блок, без навігації) — коли окремого
    інструмента немає. path — шлях на pns.hneu.edu.ua, напр. "/mod/page/view.php?id=123"."""
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError("path має бути шляхом на ПНС, що починається з /")

    def go(s: MoodleSession) -> dict:
        r = s.client.get(path)
        r.raise_for_status()
        text = main_soup(r.text).get_text("\n", strip=True)
        return {"url": str(r.url), "text": text[:max(500, min(50000, max_chars))],
                "truncated": len(text) > max_chars}
    return _run(go)


# ── відвідуваність ────────────────────────────────────────────────────────────

@mcp.tool(annotations=READ)
def course_attendance(course_id: int) -> dict:
    """Відвідуваність курсу: усі заняття по кожному журналу + офіційна статистика ПНС.
    can_mark=True і sessid — заняття відкрите для самовідмітки зараз."""
    def go(s: MoodleSession) -> dict:
        modules = att.get_course_modules(s, course_id)
        sessions = [x for _, ss, _ in modules for x in ss]
        rows = []
        for x in sessions:
            row = _plain(x)
            row["outcome"] = att.session_outcome(x.status, x.points)
            rows.append(row)
        return {"stats": att.course_stats(modules), "sessions": rows}
    return _run(go)


@mcp.tool(annotations=READ)
def open_attendance() -> list[dict]:
    """Заняття, де ЗАРАЗ можна відмітитись, по всіх видимих курсах.
    Обходить кожен курс, тож працює кілька секунд."""
    def go(s: MoodleSession) -> list[dict]:
        out = []
        for c in ajax.get_all_courses(s):
            if c.hidden:
                continue
            for _, sessions, _ in att.get_course_modules(s, c.id):
                for x in sessions:
                    if x.can_mark and x.sessid:
                        out.append({**_plain(x), "course_id": c.id, "course": c.fullname})
        return out
    return _run(go)


@mcp.tool(annotations=WRITE)
def attendance_options(sessid: int) -> dict:
    """Варіанти статусів для відкритого заняття (sessid з open_attendance).

    УВАГА: це не просто читання. Якщо в журналі ввімкнено автостатус без пароля, ПНС
    записує присутність уже самим відкриттям форми (тоді recorded=True). Викликай лише
    коли користувач справді хоче відмітитись."""
    form = _run(lambda s: att.get_mark_form(s, sessid))
    if form is None:
        raise RuntimeError("Форма відмітки недоступна — заняття закрите чи вже відмічене")
    return {
        "statuses": _plain(form.statuses),
        "needs_password": form.password_field is not None,
        "recorded": form.recorded,
        "suggested_present": att.present_status_id(form),
    }


@mcp.tool(annotations=WRITE)
def attendance_mark(sessid: int, statusid: str, password: str | None = None) -> dict:
    """Відмітитись на занятті. statusid — з attendance_options (suggested_present = «присутній»),
    password — якщо викладач поставив пароль на заняття."""
    label = _run(lambda s: att.submit_mark(s, sessid, statusid, password))
    if label is None:
        raise RuntimeError("ПНС не прийняв відмітку (невірний пароль, статус чи заняття вже закрите)")
    return {"ok": True, "status": label}


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
