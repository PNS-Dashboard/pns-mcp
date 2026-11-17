"""MCP-сервер ПНС ХНЕУ (pns.hneu.edu.ua): Claude ходить у Moodle напряму від імені студента.

Налаштування — змінні оточення (або файл .env у корені проєкту):
    PNS_USERNAME / PNS_PASSWORD                  акаунт за замовчуванням ("default")
    PNS_USERNAME__<NAME> / PNS_PASSWORD__<NAME>  додаткові акаунти, звертання — account="<name>"
    PNS_MAX_PARALLEL                             скільки акаунтів опитувати одночасно (5)
    PNS_BASE_URL                                 за замовчуванням https://pns.hneu.edu.ua

Кожен інструмент приймає account: "" — акаунт за замовчуванням, "anna" — один акаунт,
"anna,bob" — кілька, "all" — усі. Для кількох акаунтів відповідь —
{"results": {name: ...}, "errors": {name: "..."}}; запити йдуть паралельно.

Сесії Moodle живуть у пам'яті процесу, окремо для кожного акаунта: логін при першому
виклику, а коли ПНС викидає на сторінку входу чи AJAX каже «потрібен вхід» — один
перелогін і повтор.
"""
from __future__ import annotations

import dataclasses
import os
import re
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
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


# ── акаунти ───────────────────────────────────────────────────────────────────

DEFAULT = "default"
ALL = "all"
_USER_KEY = re.compile(r"PNS_USERNAME__([A-Za-z0-9_]+)", re.IGNORECASE)


def _load_accounts() -> dict[str, tuple[str, str]]:
    """name → (логін, пароль). На Windows ключі env завжди у верхньому регістрі,
    тож імена акаунтів нормалізуємо до нижнього."""
    found: dict[str, tuple[str, str]] = {}
    user, pwd = os.environ.get("PNS_USERNAME"), os.environ.get("PNS_PASSWORD")
    if user and pwd:
        found[DEFAULT] = (user, pwd)
    for key in sorted(os.environ):
        m = _USER_KEY.fullmatch(key)
        if not m:
            continue
        suffix = m.group(1)
        pwd = os.environ.get(f"PNS_PASSWORD__{suffix}") or os.environ.get(f"PNS_PASSWORD__{suffix.upper()}")
        if os.environ[key] and pwd:
            found[suffix.lower()] = (os.environ[key], pwd)
    return found


_ACCOUNTS = _load_accounts()


def _key(text: str) -> str:
    """Порівняння імен/алиасів без регістру й зайвих пробілів («Аня » == «аня»)."""
    return " ".join(text.split()).casefold()


def _load_aliases() -> tuple[dict[str, list[str]], dict[str, str]]:
    """PNS_ALIASES=… (для default) і PNS_ALIASES__<NAME>=Анна,Аня,Іваненко.
    → (name → алиаси як написано, ключ алиаса → name). Конфлікт — перший виграє."""
    by_account: dict[str, list[str]] = {n: [] for n in _ACCOUNTS}
    lookup: dict[str, str] = {_key(n): n for n in _ACCOUNTS}
    for name in _ACCOUNTS:
        env = "PNS_ALIASES" if name == DEFAULT else f"PNS_ALIASES__{name.upper()}"
        raw = os.environ.get(env) or os.environ.get(env.lower()) or ""
        for alias in (a.strip() for a in raw.split(",")):
            if not alias:
                continue
            k = _key(alias)
            if k in lookup and lookup[k] != name:
                print(f"pns-mcp: алиас «{alias}» уже належить {lookup[k]}, для {name} пропущено",
                      file=sys.stderr)
                continue
            lookup[k] = name
            by_account[name].append(alias)
    return by_account, lookup


_ALIASES, _LOOKUP = _load_aliases()
_MAX_PARALLEL = max(1, int(os.environ.get("PNS_MAX_PARALLEL") or 5))


def _default_name() -> str:
    if not _ACCOUNTS:
        raise RuntimeError("Немає жодного акаунта — задай PNS_USERNAME / PNS_PASSWORD "
                           "(або PNS_USERNAME__<NAME> / PNS_PASSWORD__<NAME>) у .env чи в конфігу MCP")
    return DEFAULT if DEFAULT in _ACCOUNTS else next(iter(_ACCOUNTS))


def _resolve(account: str) -> tuple[list[str], bool]:
    """account → (імена, чи це запит до кількох). "" — за замовчуванням, "all" — усі."""
    raw = _key(account or "")
    if not raw:
        return [_default_name()], False
    if raw == ALL:
        _default_name()  # кине зрозумілу помилку, якщо акаунтів немає
        return list(_ACCOUNTS), True
    tokens = [t for t in (_key(p) for p in raw.split(",")) if t]
    unknown = [t for t in tokens if t not in _LOOKUP]
    if unknown:
        raise ValueError(f"Невідомі акаунти: {', '.join(unknown)}. Є: {_accounts_hint() or '—'}")
    names = list(dict.fromkeys(_LOOKUP[t] for t in tokens))  # «anna,Аня» → один акаунт
    return names, len(names) > 1


def _accounts_hint() -> str:
    """«default (Вадим), anna (Анна, Аня), bob» — щоб Claude бачив, хто є хто."""
    return ", ".join(f"{n} ({', '.join(_ALIASES[n])})" if _ALIASES[n] else n for n in _ACCOUNTS)


# ── сесії ─────────────────────────────────────────────────────────────────────

class SessionExpired(RuntimeError):
    pass


_sessions: dict[str, MoodleSession] = {}
_locks: dict[str, threading.Lock] = {name: threading.Lock() for name in _ACCOUNTS}
T = TypeVar("T")


def _expiry_hook(r: httpx.Response) -> None:
    """Після входу ми ніколи самі не йдемо на /login/ — отже це протухла сесія."""
    if "/login/index.php" in r.headers.get("location", "") or r.request.url.path == "/login/index.php":
        raise SessionExpired("сесія ПНС завершилась")


def _new_session(name: str) -> MoodleSession:
    user, pwd = _ACCOUNTS[name]
    try:
        sess = login(BASE_URL, user, pwd)
    except BadCredentials as e:
        raise RuntimeError(f"ПНС не прийняв логін/пароль акаунта {name}: {e}") from e
    sess.client.event_hooks["response"].append(_expiry_hook)
    return sess


def _run(name: str, fn: Callable[[MoodleSession], T]) -> T:
    """Виконати fn із живою сесією акаунта; протухла → перелогін і ще одна спроба.
    Кожен акаунт має свій lock, тож різні акаунти працюють паралельно."""
    with _locks[name]:
        for attempt in range(2):
            sess = _sessions.get(name)
            if sess is None:
                sess = _sessions[name] = _new_session(name)
            try:
                return fn(sess)
            # AjaxError — теж: протухлий sesskey ПНС описує по-різному («сеанс закінчився»,
            # servicerequireslogin, invalidsesskey), тож свіжа сесія — найпростіша перевірка
            except (SessionExpired, ajax.AjaxError):
                if attempt:
                    raise
                sess.close()
                _sessions.pop(name, None)
        raise AssertionError("unreachable")


def _each(account: str, fn: Callable[[MoodleSession], Any]) -> Any:
    """Один акаунт → результат fn як є. Кілька → паралельно,
    {"results": {name: ...}, "errors": {name: "..."}}: збій одного не валить решту."""
    names, multi = _resolve(account)
    if not multi:
        return _run(names[0], fn)

    def one(name: str) -> tuple[str, Any, str | None]:
        try:
            return name, _run(name, fn), None
        except Exception as e:  # noqa: BLE001 — помилку віддаємо Claude по акаунту
            return name, None, f"{type(e).__name__}: {e}"

    results: dict[str, Any] = {}
    errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=min(_MAX_PARALLEL, len(names))) as pool:
        for name, value, err in pool.map(one, names):
            if err is None:
                results[name] = value
            else:
                errors[name] = err
    return {"results": results, "errors": errors}


def _single(account: str) -> str:
    """Для дій, що щось змінюють у ПНС, — рівно один акаунт."""
    names, multi = _resolve(account)
    if multi:
        raise ValueError("Ця дія виконується лише для одного акаунта за раз")
    return names[0]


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


ACCOUNT_DOC = ('account: "" — акаунт за замовчуванням, "name" або алиас — один, "a,b" — кілька, '
               '"all" — усі (тоді відповідь {"results": {name: ...}, "errors": {name: ...}}). '
               'Імена людей з розмови зіставляй з алиасами. Акаунти: ' + (_accounts_hint() or '—') + '.')


# ── акаунти й профіль ─────────────────────────────────────────────────────────

@mcp.tool(annotations=READ)
def list_accounts() -> list[dict]:
    """Налаштовані акаунти ПНС (імена для параметра account) і чи є вже жива сесія.
    Паролі не повертаються."""
    default = _default_name() if _ACCOUNTS else None
    out = []
    for name, (user, _) in _ACCOUNTS.items():
        s = _sessions.get(name)
        out.append({"account": name, "aliases": _ALIASES[name], "username": user,
                    "default": name == default,
                    "logged_in": s is not None, "fullname": s.fullname if s else None})
    return out


@mcp.tool(annotations=READ)
def whoami(account: str = "") -> Any:
    """Під ким залогінений сервер у ПНС: userid і ПІБ."""
    return _each(account, lambda s: {"userid": s.userid, "fullname": s.fullname, "base_url": BASE_URL})


@mcp.tool(annotations=READ)
def list_courses(include_hidden: bool = False, account: str = "") -> Any:
    """Усі курси, на які зарахований студент (id — moodle id для інших інструментів).
    include_hidden=True — разом з архівними/прихованими."""
    return _each(account, lambda s: _plain(
        [c for c in ajax.get_all_courses(s) if include_hidden or not c.hidden]))


@mcp.tool(annotations=READ)
def deadlines(days_ahead: int = 60, account: str = "") -> Any:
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
    return _each(account, go)


# ── розклад ───────────────────────────────────────────────────────────────────

@mcp.tool(annotations=READ)
def schedule(week: int | None = None, account: str = "") -> Any:
    """Тижневий розклад занять з «Єдиного кабінету» ХНЕУ (cabinet.hneu.edu.ua/schedule/).
    week=None — поточний тиждень; інший тиждень — його номер (поле week/current_week).
    days: [{weekday, date, lessons: [{pair, time, subject, type, room, teacher, subgroup}]}]."""
    return _each(account, lambda s: _plain(
        cabinet_schedule.fetch_schedule(s.userid, s.username, week)))


# ── індивідуальний план (усі семестри) ────────────────────────────────────────

@mcp.tool(annotations=READ)
def personal_plan(account: str = "") -> Any:
    """Індивідуальний план з «Єдиного кабінету» ХНЕУ: оцінки з предметів за ВСІ семестри.
    semesters: [{semester, n, courses: [{name, grade, grade_raw, hours, credits, teacher, date,
    kind}]}], новіші семестри першими. kind: exam (екзамен) | zalik (залік) | ""."""
    return _each(account, lambda s: _plain(
        cabinet_plan.fetch_personal_plan(s.userid, s.username)))


# ── оцінки ────────────────────────────────────────────────────────────────────

@mcp.tool(annotations=READ)
def grades_overview(account: str = "") -> Any:
    """Підсумкові бали по всіх курсах (звіт «Огляд оцінок» ПНС), з ECTS якщо є."""
    return _each(account, lambda s: _plain(grades.get_overview(s)))


@mcp.tool(annotations=READ)
def course_grades(course_id: int, account: str = "") -> Any:
    """Детальні оцінки курсу: кожне завдання з балом, діапазоном, відгуком викладача і
    статусом здачі (graded / submitted / not_submitted), плюс підсумок курсу."""
    def go(s: MoodleSession) -> dict:
        items = grades.get_course_grades(s, course_id)
        total, total_raw = grades.course_total(items)
        return {
            "total": total,
            "total_raw": total_raw,
            "items": _plain([i for i in items if not i.is_header]),
        }
    return _each(account, go)


# ── вміст курсу ───────────────────────────────────────────────────────────────

@mcp.tool(annotations=READ)
def course_contents(course_id: int, account: str = "") -> Any:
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
    return _each(account, go)


@mcp.tool(annotations=READ)
def assignment(cmid: int, account: str = "") -> Any:
    """Умова завдання (mod/assign) і прикріплені файли. cmid — id модуля з course_contents."""
    def go(s: MoodleSession) -> dict:
        r = s.client.get("/mod/assign/view.php", params={"id": cmid})
        r.raise_for_status()
        parsed = parse_assign_intro(r.text)
        if parsed is None:
            raise RuntimeError("Це не сторінка завдання або немає доступу")
        text, files, _ = parsed
        return {"text": text, "files": files, "url": f"{BASE_URL}/mod/assign/view.php?id={cmid}"}
    return _each(account, go)


@mcp.tool(annotations=READ)
def search(query: str, category: str = "core-course-content", my_courses_only: bool = False,
           account: str = "") -> Any:
    """Глобальний пошук ПНС (як сторінка «Пошук»). category: core-all (усі),
    core-course-content (зміст курсу, за замовчуванням), core-courses (курси), core-users (користувачі).
    my_courses_only=True — лише у курсах, на які записаний студент."""
    if category not in search_mod.CATEGORIES:
        raise ValueError(f"category має бути одним із: {', '.join(search_mod.CATEGORIES)}")
    return _each(account, lambda s: _plain(search_mod.search(s.client, query, category, my_courses_only)))


@mcp.tool(annotations=READ)
def read_page(path: str, max_chars: int = 8000, account: str = "") -> Any:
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
    return _each(account, go)


# ── відвідуваність ────────────────────────────────────────────────────────────

@mcp.tool(annotations=READ)
def course_attendance(course_id: int, account: str = "") -> Any:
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
    return _each(account, go)


@mcp.tool(annotations=READ)
def open_attendance(account: str = "") -> Any:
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
    return _each(account, go)


@mcp.tool(annotations=WRITE)
def attendance_options(sessid: int, account: str = "") -> dict:
    """Варіанти статусів для відкритого заняття (sessid з open_attendance того ж акаунта).
    account — рівно один акаунт ("" — за замовчуванням).

    УВАГА: це не просто читання. Якщо в журналі ввімкнено автостатус без пароля, ПНС
    записує присутність уже самим відкриттям форми (тоді recorded=True). Викликай лише
    коли користувач справді хоче відмітитись."""
    form = _run(_single(account), lambda s: att.get_mark_form(s, sessid))
    if form is None:
        raise RuntimeError("Форма відмітки недоступна — заняття закрите чи вже відмічене")
    return {
        "statuses": _plain(form.statuses),
        "needs_password": form.password_field is not None,
        "recorded": form.recorded,
        "suggested_present": att.present_status_id(form),
    }


@mcp.tool(annotations=WRITE)
def attendance_mark(sessid: int, statusid: str, password: str | None = None, account: str = "") -> dict:
    """Відмітитись на занятті. statusid — з attendance_options (suggested_present = «присутній»),
    password — якщо викладач поставив пароль на заняття. account — рівно один акаунт."""
    label = _run(_single(account), lambda s: att.submit_mark(s, sessid, statusid, password))
    if label is None:
        raise RuntimeError("ПНС не прийняв відмітку (невірний пароль, статус чи заняття вже закрите)")
    return {"ok": True, "status": label}


# Опис параметра account — у кінець опису кожного читаючого інструмента, що його приймає
for _tool in mcp._tool_manager.list_tools():
    if "account" in _tool.parameters.get("properties", {}) and "рівно один акаунт" not in _tool.description:
        _tool.description = _tool.description.rstrip() + "\n" + ACCOUNT_DOC


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
