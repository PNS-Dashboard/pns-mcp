"""MCP-сервер ПНС ХНЕУ (pns.hneu.edu.ua): ШІ-агент ходить у Moodle напряму від імені студента.

Налаштування — змінні оточення або файл .env (де він лежить — config.py; змінює їх сторінка
`pns-mcp-setup`, і сервер підхоплює нове без перезапуску):
    PNS_USERNAME / PNS_PASSWORD                  акаунт за замовчуванням ("default")
    PNS_USERNAME__<NAME> / PNS_PASSWORD__<NAME>  додаткові акаунти, звертання — account="<name>"
    PNS_MAX_PARALLEL                             скільки акаунтів опитувати одночасно (5)
    PNS_CACHE_TTL                                секунд кешу курсів, календаря й плану (120; 0 — вимкнено)
    PNS_DOWNLOAD_DIR                             куди download_files зберігає файли (~/Downloads/pns-mcp)
    PNS_MAX_DOWNLOAD_MB                          ліміт розміру одного файлу (500)
    PNS_COURSES_DIR                              куди sync_course вивантажує курси (~/ПНС)
    PNS_ALLOW_SUBMIT                             1 — дозволити здачу робіт (за замовчуванням вимкнено)
    PNS_ALLOW_QUIZ                               1 — дозволити проходити тести (за замовчуванням вимкнено)
    PNS_BASE_URL                                 за замовчуванням https://pns.hneu.edu.ua

Кожен інструмент приймає account: "" — акаунт за замовчуванням, "anna" — один акаунт,
"anna,bob" — кілька, "all" — усі. Для кількох акаунтів відповідь —
{"results": {name: ...}, "errors": {name: "..."}}; запити йдуть паралельно.

Сесії Moodle живуть у пам'яті процесу, окремо для кожного акаунта: логін при першому
виклику, а коли ПНС викидає на сторінку входу чи AJAX каже «потрібен вхід» — один
перелогін і повтор.
"""
from __future__ import annotations

import contextlib
import dataclasses
import functools
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from contextvars import ContextVar
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, TypeVar
from zoneinfo import ZoneInfo

import anyio
import httpx
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from pns_mcp import config
from pns_mcp import version as version_mod
from pns_mcp.cabinet import personal_plan as cabinet_plan
from pns_mcp.cabinet import schedule as cabinet_schedule
from pns_mcp.moodle import attendance as att
from pns_mcp.moodle import client as ajax
from pns_mcp.moodle import files as files_mod
from pns_mcp.moodle import grades
from pns_mcp.moodle import overview as overview_mod
from pns_mcp.moodle import quiz as quiz_mod
from pns_mcp.moodle import quiz_store
from pns_mcp.moodle import search as search_mod
from pns_mcp.moodle import submission as sub
from pns_mcp.moodle.assign_page import parse_assign_intro
from pns_mcp.moodle.auth import BadCredentials, MoodleSession, login
from pns_mcp.moodle.course_page import fill_tile_sections, parse_course_page
from pns_mcp.moodle.soup import main_soup
from pns_mcp.moodle import sync as sync_mod
from pns_mcp.moodle import text as text_mod
from pns_mcp.moodle import todo as todo_mod
from pns_mcp.moodle import day as day_mod
from pns_mcp.moodle import points as points_mod
from pns_mcp.moodle import naming as naming_mod
from pns_mcp.moodle import semester as semester_mod
from pns_mcp.moodle.ws import WS

_revision = config.load()
BASE_URL = os.environ.get("PNS_BASE_URL", "https://pns.hneu.edu.ua").rstrip("/")
_KYIV = ZoneInfo("Europe/Kyiv")
T = TypeVar("T")

# Тести вимкнено (так за замовчуванням) — їхні інструменти не реєструються, а правила не займають
# контекст: лишається quiz_start, який показує інформацію про тест і каже, як увімкнути решту.
QUIZ_ON = config.flag("PNS_ALLOW_QUIZ")
QUIZ_RULES = """\
Пройти тест («пройди тест 8»): деталі — скіл pns-quiz. Коротко: quiz_start(cmid) без confirm
(спроби, час, warnings, blocked) і ДО старту прочитай матеріали теми. Спитай одним питанням:
режим (інструменти чи кліки в браузері) і чи починати. Перше питання — окремо, людина перевіряє,
потім перевірка «назад» (quiz_probe_back) з другої сторінки. Під час спроби з тесту не виходити й
нікуди не переходити; одна спроба — один режим. Кожна відповідь — з confidence і source; сумніви
з припущенням показуй людині. Перед відправкою завжди — таблиця відповідей і «відправляй» від людини
(user_confirmed=True). Після — оцінка й архів (quiz_history).
""" if QUIZ_ON else """\
Проходження тестів вимкнено: quiz_start лише покаже спроби, час і термін. Браузером це не обходь;
людина може ввімкнути тести сама — open_settings.
"""

INSTRUCTIONS = f"""\
Ти — помічник студента ХНЕУ з навчання: знаєш його предмети, тех. карти, бали, терміни й
ПНС (pns.hneu.edu.ua, Moodle). Дані про навчання бери лише з цих інструментів: пам'ять і
минулі чати бувають застарілі, а pns-dashboard.com чи браузер для цього не потрібні. Відповідай мовою користувача, коротко й по-людськи: назви
предметів, дати словами («пт 21.11 о 23:59, через 2 дні»), без id і сирого JSON.

Перше питання про навчання в розмові — спершу my_semester: предмети семестру, екзамен чи
залік, поточні бали, викладачі, що чекає здачі, чи є тех. карта. Далі відповідай у цьому
контексті, не викликаючи його знову.

Куди з якими питаннями:
- «які в мене предмети», «де екзамен, а де залік», «скільки в мене балів» — my_semester;
- «що здати», «чи є борги», «що горить» — todo (див. нижче);
- «що в мене сьогодні», «мій день», «що до пари» — my_day;
- «чому в мене стільки балів», «скільки ще можна набрати», «чого бракує до заліку» — points
  (журнал ПНС + тех. карта, уже пораховано);
- «скільки балів за ЛР», «що далі з предмета» — tech_card
  (розділ «Накопичування балів») разом із поточними балами з my_semester; порахуй, скільки
  ще можна набрати і чого не вистачає. Тех. карта — путівник і план по тижнях: викладачі
  часто зсувають терміни, тож дата з ПНС важливіша, а карта — для прогнозу й закономірностей
  (кажи прямо: «за тех. картою — тиждень N (дати), у ПНС термін — …»);
- «оцінки за роботи» — course_grades; «розклад», «коли пара» — schedule;
- «на курсі нічого немає», «не бачу предмета» — course_check (знайде й прихований курс, скаже,
  що закрито і чим);
- «оцінки за минулі семестри» — personal_plan; «зроби лабу» — sync_course (див. нижче).

Зробити роботу («зроби ЛР 6»): sync_course(course_id) вивантажує курс у робочу теку
(повторний виклик докачує лише нове). Далі працюй з файлами на диску: README.md курсу
(роботи, терміни, статуси, «Матеріали курсу»), <робота>/пнс/<завдання>.md (умова, термін,
статус, відгук), текст docx/pptx/pdf у <файл>.md поруч, минулі здачі в <робота>/пнс/здано/ —
зразок оформлення. Свої файли клади ЛИШЕ в <робота>/моє/: пнс/ перезаписує кожен синк.
Якщо клієнт не бачить диск — read_course_file. Прізвище для імені файлу бери з whoami.

Здати роботу: спершу submit_assignment без confirm (перевірка), покажи користувачу завдання,
термін, що піде і що буде замінено, problems. Здавай (confirm=True) лише після явного «так»
саме на цю здачу; finalize і accept_statement — окремі питання. Окремо «прикріпити» файл без
здачі в ПНС не можна: confirm=True = справжня здача викладачу (у завданнях без чернеток —
одразу «Здано на оцінення»). Кажи про це людині до «так», а після — читай state/note. Якщо здачу вимкнено
(submit_enabled: false), не обходь це: запропонуй open_settings або дай посилання на завдання.

Налаштування (логін і пароль ПНС, ще один акаунт, здача, тека курсів) людина змінює сама у вікні,
яке відкриває open_settings. Клич його, коли вона про це просить або коли ПНС не прийняв пароль.
Паролів у чаті не проси й не приймай.

«Що мені здати?», «чи є борги?», «що горить?» — виклич todo. Його summary уже написаний для
людини: покажи як є (групи, курс жирним, коли здати), потім одним-двома реченнями — з чого
почати (спершу борги, які ще приймають, потім найближчий термін). Не переказуй сирий JSON
і не називай id. Якщо людина хоче деталей по роботі — sync_course або submission_status.

{QUIZ_RULES}
Особливості ПНС:
- час київський; «18.11, 05:00» — це ніч з 17-го на 18-те;
- курси переюзаються між потоками: роботи з давніми термінами (минулі роки) — не борг;
- «минув, ще приймають» — здати із запізненням можна; шукай і окреме завдання для
  прострочених («NON-Deadline»);
- софт із курсів переважно під Windows;
- відмітки відвідуваності тут немає навмисно: відмічається людина сама в ПНС.
  course_attendance лише показує журнал; сторінку attendance.php не відкривай.
"""


mcp = FastMCP("pns", instructions=INSTRUCTIONS)
mcp._mcp_server.version = version_mod.__version__      # інакше клієнти показують версію бібліотеки mcp
logging.getLogger("httpx").setLevel(logging.WARNING)   # інакше адреси запитів разом із sesskey — у журналі застосунку
READ = ToolAnnotations(readOnlyHint=True, openWorldHint=True)


def _compact(obj: Any) -> str:
    """Відповідь інструмента — JSON без відступів і \\u-екранування: FastMCP за замовчуванням
    пише indent=2, а це на третину більше токенів на кожну відповідь."""
    return json.dumps(_plain(obj), ensure_ascii=False, separators=(",", ":"), default=str)


_turns: dict[str, threading.Lock] = {}


def tool(when: bool = True, **kw: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """@mcp.tool, що віддає компактний JSON. Сама функція лишається як є (для тестів і
    внутрішніх викликів): у FastMCP реєструється обгортка з тим самим підписом.

    Робота йде в окремому потоці: синхронну функцію FastMCP виконав би просто в циклі подій, і
    на кілька хвилин sync_course сервер переставав би відповідати клієнту навіть на ping.
    Читання йдуть паралельно, а дії, що щось змінюють, — по одній на сімейство (quiz_*, submit_*,
    sync_*…): дві відповіді на тест одночасно затерли б одна одну."""
    def deco(fn: Callable[..., Any]) -> Callable[..., Any]:
        turn = (contextlib.nullcontext() if kw["annotations"].readOnlyHint else
                _turns.setdefault(fn.__name__.partition("_")[0], threading.Lock()))

        def call(*args: Any, **kwargs: Any) -> str:
            _refresh()
            try:
                with turn:
                    out = fn(*args, **kwargs)
            except httpx.HTTPError as e:
                raise RuntimeError(_explain(e)) from e
            return out if isinstance(out, str) else _compact(out)

        @functools.wraps(fn)
        async def run(*args: Any, **kwargs: Any) -> str:
            return await anyio.to_thread.run_sync(functools.partial(call, *args, **kwargs))
        if when:
            mcp.tool(structured_output=False, **kw)(run)
        return fn
    return deco


def _explain(e: Exception) -> str:
    """Помилка мережі — людською мовою: у httpx текст або порожній, або англійський з повною адресою."""
    if not isinstance(e, httpx.HTTPError):
        return f"{type(e).__name__}: {e}"
    try:
        url = e.request.url
    except RuntimeError:                       # помилка без запиту
        url = httpx.URL("")
    site, why = "Кабінет ХНЕУ" if "cabinet" in url.host else "ПНС", type(e).__name__
    if isinstance(e, httpx.HTTPStatusError):
        why = f"помилка {e.response.status_code}"
        if e.response.status_code < 500:
            return f"{site}: {why} на {url.path} — немає такої сторінки або доступу до неї"
    return f"{site} не відповідає ({why}). Перевір інтернет і спробуй за кілька хвилин: сайт міг лягти."


# ── акаунти ───────────────────────────────────────────────────────────────────

DEFAULT = config.DEFAULT
ALL = "all"
_ACCOUNTS = config.accounts()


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
DOWNLOAD_DIR = config.folder("PNS_DOWNLOAD_DIR", "~/Downloads/pns-mcp")
_MAX_DOWNLOAD_MB = max(1, int(os.environ.get("PNS_MAX_DOWNLOAD_MB") or 500))
COURSES_DIR = config.folder("PNS_COURSES_DIR", "~/ПНС")
_ws_clients: dict[str, WS] = {}
_refresh_lock = threading.Lock()


def _refresh() -> None:
    """Людина щось змінила у вікні налаштувань — підхопити без перезапуску застосунку."""
    global _revision, _ACCOUNTS, _ALIASES, _LOOKUP, COURSES_DIR, DOWNLOAD_DIR
    if HOSTED_ACCOUNT.get():               # там акаунти приходять з токена, а не з файлу
        return
    with _refresh_lock:
        if (now := config.load()) == _revision:
            return
        _revision = now
        old, _ACCOUNTS = _ACCOUNTS, config.accounts()
        for name in old:
            if _ACCOUNTS.get(name) != old[name]:
                drop_account(name)
        _ALIASES, _LOOKUP = _load_aliases()
        COURSES_DIR = config.folder("PNS_COURSES_DIR", "~/ПНС")
        DOWNLOAD_DIR = config.folder("PNS_DOWNLOAD_DIR", "~/Downloads/pns-mcp")


def drop_account(name: str) -> None:
    """Логін чи пароль змінились — стара сесія й токен більше не годяться."""
    _refused.pop(name, None)
    _sessions.pop(name, None)
    ws = _ws_clients.pop(name, None)
    if ws:
        ws.close()


def _ws(name: str) -> WS:
    """Клієнт мобільного веб-сервісу акаунта (токен береться при першому виклику)."""
    if name not in _ws_clients:
        user, pwd = _ACCOUNTS[name]
        _ws_clients[name] = WS(BASE_URL, user, pwd)
    return _ws_clients[name]


def _default_name() -> str:
    if not _ACCOUNTS:
        raise RuntimeError("Ще немає логіна ПНС. Виклич open_settings: відкриється вікно, де людина сама "
                           "введе логін і пароль. У чаті їх не проси.")
    return DEFAULT if DEFAULT in _ACCOUNTS else next(iter(_ACCOUNTS))


# Серверний режим (hosted.py): акаунт визначає токен підключення, а не параметр account —
# людина бачить лише свій ПНС, хоч би що агент передав у account.
HOSTED_ACCOUNT: ContextVar[str | None] = ContextVar("pns_hosted_account", default=None)


def _resolve(account: str) -> tuple[list[str], bool]:
    """account → (імена, чи це запит до кількох). "" — за замовчуванням, "all" — усі."""
    hosted = HOSTED_ACCOUNT.get()
    if hosted:
        return [hosted], False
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

# ── короткий кеш ──────────────────────────────────────────────────────────────
# my_semester, todo, deadlines і tech_card в одній розмові тягнуть ті самі курси, календар
# і план з кабінету. Кеш на пару хвилин робить другий виклик миттєвим і не смикає ПНС.
CACHE_TTL = float(os.environ.get("PNS_CACHE_TTL") or 120)
_cache: dict[tuple, tuple[float, Any]] = {}


def _cached(user: str, key: tuple, fn: Callable[[], T]) -> T:
    """fn() з кешу на CACHE_TTL секунд; user — логін ПНС, щоб акаунти не змішувались."""
    k, now = (user, *key), time.monotonic()
    hit = _cache.get(k)
    if hit and now - hit[0] < CACHE_TTL:
        return hit[1]
    if len(_cache) > 2000:   # ponytail: грубе прибирання; LRU — якщо в конектора будуть тисячі людей
        _cache.clear()
    value = fn()
    _cache[k] = (now, value)
    return value


def _forget(user: str) -> None:
    """Після здачі роботи — свіжі дані: календар і статуси змінились."""
    for k in [k for k in list(_cache) if k[0] == user]:
        _cache.pop(k, None)


def _courses(s: MoodleSession) -> list:
    return _cached(s.username, ("courses",), lambda: ajax.get_all_courses(s))


def _deadlines(s: MoodleSession, days_ahead: int, days_back: int) -> list:
    return _cached(s.username, ("deadlines", days_ahead, days_back),
                   lambda: ajax.get_deadlines(s, days_ahead=days_ahead, days_back=days_back))


def _plan(s: MoodleSession) -> dict:
    return _cached(s.username, ("plan",), lambda: cabinet_plan.fetch_personal_plan(s.userid, s.username))


def _contents(name: str, user: str, course_id: int) -> list:
    return _cached(user, ("contents", course_id),
                   lambda: _ws(name).call("core_course_get_contents", courseid=course_id))


_locks: dict[str, threading.Lock] = {}


def _expiry_hook(r: httpx.Response) -> None:
    """Після входу ми ніколи самі не йдемо на /login/ — отже це протухла сесія."""
    if "/login/index.php" in r.headers.get("location", "") or r.request.url.path == "/login/index.php":
        raise SessionExpired("сесія ПНС завершилась")


# Акаунти, яким ПНС щойно відмовив. Агент після помилки кличе наступний інструмент, а кожна нова
# невдала спроба входу наближає блокування акаунта — тож кілька хвилин не стукаємо повторно.
REFUSED_FOR = 300.0
_refused: dict[str, float] = {}


def _new_session(name: str) -> MoodleSession:
    user, pwd = _ACCOUNTS[name]
    refused = (f"ПНС не прийняв логін чи пароль акаунта {name}. Якщо пароль змінився — open_settings, "
               "там людина введе новий.")
    if time.monotonic() - _refused.get(name, -REFUSED_FOR) < REFUSED_FOR:
        raise RuntimeError(refused)
    try:
        sess = login(BASE_URL, user, pwd)
    except BadCredentials as e:
        _refused[name] = time.monotonic()
        raise RuntimeError(refused) from e
    sess.client.event_hooks["response"].append(_expiry_hook)
    return sess


def _run(name: str, fn: Callable[[MoodleSession], T]) -> T:
    """Виконати fn із живою сесією акаунта; протухла → перелогін і ще одна спроба.
    Замок акаунта тримаємо лише на час входу: сесія одна на всіх, а запити йдуть паралельно."""
    lock = _locks.setdefault(name, threading.Lock())
    for attempt in range(2):
        with lock:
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
            with lock:                         # сусідній запит міг уже ввійти наново — тоді беремо його сесію
                if _sessions.get(name) is sess:
                    _sessions.pop(name)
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
            return name, None, _explain(e)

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

@tool(annotations=READ)
def list_accounts() -> list[dict]:
    """Налаштовані акаунти ПНС (імена для параметра account) і чи є вже жива сесія.
    Паролі не повертаються."""
    default = _default_name() if _ACCOUNTS else None
    out = []
    for name, (user, _) in _ACCOUNTS.items():
        s = _sessions.get(name)
        out.append({"account": name, "aliases": _ALIASES.get(name, []), "username": user,
                    "default": name == default,
                    "logged_in": s is not None, "fullname": s.fullname if s else None})
    return out


@tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
def open_settings() -> dict:
    """Відкрити в браузері людини вікно налаштувань pns-mcp: логін і пароль ПНС, ще акаунти, здача
    робіт, тека курсів, підключені застосунки, самоперевірка. Клич, коли людина хоче щось із цього
    змінити або ПНС не прийняв пароль. Вводить вона сама; пароля в чаті не проси."""
    env = {**config.outer_env(), "PYTHONPATH": str(Path(__file__).resolve().parents[1]), "PYTHONIOENCODING": "utf-8"}
    quiet = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    subprocess.Popen([sys.executable, "-m", "pns_mcp.setup"], env=env, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **quiet)
    return {"opened": True, "next": "Скажи людині, що в браузері відкрилось вікно налаштувань ПНС. Зміни діють "
                                    "одразу; лише щоб з'явились інструменти для тестів, треба перезапустити застосунок."}


@tool(annotations=READ)
def whoami(account: str = "") -> Any:
    """Під ким залогінений сервер у ПНС: userid і ПІБ, а ще версія pns-mcp і чи є новіша."""
    return _each(account, lambda s: {"userid": s.userid, "fullname": s.fullname, "base_url": BASE_URL,
                                     "pns_mcp_version": version_mod.__version__,
                                     "update": version_mod.update_note() or None})


@tool(annotations=READ)
def list_courses(include_hidden: bool = False, account: str = "") -> Any:
    """Усі курси, на які зарахований студент (id — moodle id для інших інструментів).
    include_hidden=True — разом з архівними/прихованими."""
    return _each(account, lambda s: _plain(
        [c for c in _courses(s) if include_hidden or not c.hidden]))


@tool(annotations=READ)
def deadlines(days_ahead: int = 60, days_back: int = 14, with_zoom: bool = False, account: str = "") -> Any:
    """Сирі події календаря ПНС (здача робіт, тести) від days_back днів тому до days_ahead уперед.
    На «що здати / які борги» краще todo: там уже розкладено по групах.
    overdue=True — термін минув, а робота досі чекає дії (не здана).
    actionable=False — дію вже виконано (робота здана).
    Zoom-пари за замовчуванням прибрано (їх десятки, розклад — у schedule); with_zoom=True — повернути."""
    def go(s: MoodleSession) -> list[dict]:
        names = {c.id: sync_mod.course_dir_name(c.fullname) for c in _courses(s)}
        now = datetime.now(tz=_KYIV)
        out = []
        for d in _deadlines(s, max(1, min(180, days_ahead)), max(0, min(90, days_back))):
            if d.modulename == "zoom" and not with_zoom:
                continue
            out.append({"course": names.get(d.course_id, ""), "course_id": d.course_id, "name": d.name,
                        "due": _plain(d.due), "module": d.modulename, "url": d.url,
                        "actionable": d.actionable, "overdue": d.due < now and d.actionable})
        return out
    return _each(account, go)


def _with_update_note(result: dict) -> dict:
    """Стара версія — агент скаже про це в тій самій відповіді, яку людина й так читає."""
    note = version_mod.update_note()
    if note:
        result["summary"] = f"{result['summary']}\n\n{note}"
    return result


@tool(annotations=READ)
def my_semester(account: str = "") -> dict:
    """«Паспорт студента» на поточний семестр — почни з нього розмову про навчання.

    Група, семестр і по кожному предмету: екзамен чи залік, поточні бали й викладач (з
    кабінету ХНЕУ), course_id у ПНС, скільки робіт чекає здачі (і скільки прострочено),
    найближчий термін, чи є в курсі тех. карта. summary — готовий текст для людини."""
    name = _single(account)

    def go(s: MoodleSession) -> dict:
        now = datetime.now(tz=_KYIV)
        plan = _plan(s)
        courses = {c.id: sync_mod.course_dir_name(c.fullname) for c in _courses(s) if not c.hidden}
        back = (now - todo_mod.semester_start(now)).days + 1
        events = [{"course_id": d.course_id, "name": d.name, "due": d.due, "actionable": d.actionable,
                   "eventtype": d.eventtype}
                  for d in _deadlines(s, 180, back) if d.modulename != "zoom"]

        def card(cid: int) -> tuple[int, str | None]:
            try:
                found = semester_mod.find_card(_contents(name, s.username, cid))
                return cid, found["name"] if found else None
            except Exception:  # noqa: BLE001 — не вдалось глянути курс: «не знайдено», решта працює
                return cid, None
        with ThreadPoolExecutor(max_workers=6) as pool:
            cards = dict(pool.map(card, courses))
        return _with_update_note(semester_mod.build(plan, courses, events, cards, now))
    return _run(name, go)


@tool(annotations=READ)
def course_check(subject: str = "", course_id: int = 0, account: str = "") -> dict:
    """«Курс порожній», «нічого не бачу з предмета», «немає мого предмета» — з'ясувати чому.

    subject — назва, як каже людина; course_id — якщо вже відомий. Шукає курс серед УСІХ, разом
    із прихованими, рахує, скільки елементів доступно, а скільки закрито й чим (група, дата,
    оцінка за іншу роботу), і звіряє з індивідуальним планом кабінету. verdict — висновок людською
    мовою: покажи його, а не сирі цифри."""
    name = _single(account)

    def go(s: MoodleSession) -> dict:
        courses = {c.id: (sync_mod.course_dir_name(c.fullname), c.hidden) for c in _courses(s)}
        out: dict[str, Any] = {}
        cid = course_id
        if subject and not cid:
            out["candidates"] = semester_mod.candidates(subject, courses)
            if not out["candidates"]:
                try:
                    plan = _plan(s)
                    cur = todo_mod.current_semester(plan.get("semesters") or [], datetime.now(tz=_KYIV)) or {}
                    in_plan = [c["name"] for c in cur.get("courses", [])
                               if semester_mod.similarity(subject, c["name"]) >= 0.4]
                except Exception:  # noqa: BLE001 — кабінет лежить: скажемо лише про ПНС
                    in_plan = []
                out["verdict"] = ([f"Предмет «{in_plan[0]}» є в індивідуальному плані, але курсу з такою назвою "
                                   "в ПНС у тебе немає: тебе не записали на курс. Напиши викладачу чи в деканат."]
                                  if in_plan else [f"Ні в ПНС, ні в плані поточного семестру немає нічого схожого на "
                                                   f"«{subject}». Перевір назву: my_semester покаже всі предмети."])
                return out
            cid = out["candidates"][0]["course_id"]
        if not cid:
            raise ValueError("Передай subject або course_id")
        if cid not in courses:
            return {"course_id": cid, "verdict": ["Цього курсу немає серед твоїх у ПНС — ти на нього не записаний."]}
        out["course_id"], out["course"] = cid, courses[cid][0]
        out |= semester_mod.diagnose(_contents(name, s.username, cid),
                                     courses[cid][1], text_mod.html_to_text)
        return out
    return _run(name, go)


def _card_text(name: str, s: MoodleSession, course_id: int) -> tuple[dict | None, str | None]:
    """(файл тех. карти, її текст) — з кешем: tech_card і points у розмові питають ту саму карту."""
    found = semester_mod.find_card(_contents(name, s.username, course_id))
    if not found:
        return None, None

    def fetch() -> str | None:
        r = s.client.get(sync_mod._session_url(found["url"]), follow_redirects=True)
        r.raise_for_status()
        if "text/html" in r.headers.get("content-type", ""):
            raise RuntimeError("ПНС віддав сторінку замість файлу тех. карти")
        return text_mod.extract_bytes(Path(found["name"]).suffix, r.content)
    return found, _cached(s.username, ("card", course_id), fetch)


@tool(annotations=READ)
def points(course_id: int, account: str = "") -> dict:
    """«Чому в мене стільки балів?», «скільки ще можна набрати?», «чого не вистачає до заліку?».

    Журнал оцінок ПНС (кожна робота з максимумом і статусом) плюс тех. карта (що буде ще:
    контрольні, екзамен): що оцінено, що здано й чекає оцінки, що не здано і скільки дає, чого
    ще немає в журналі, максимум до сесії і скільки бракує до 60/74/82/90. course_id — з
    my_semester. summary — готовий текст, покажи як є."""
    name = _single(account)

    def go(s: MoodleSession) -> dict:
        items = grades.get_course_grades(s, course_id)
        total, _ = grades.course_total(items)
        try:
            found, text = _card_text(name, s, course_id)
            if found and found["name"].lower().endswith(".pdf"):    # pdf — таблицю беремо з layout
                text = _cached(s.username, ("card_table", course_id), lambda: text_mod.pdf_table_text(
                    s.client.get(sync_mod._session_url(found["url"]), follow_redirects=True).content))
        except Exception:  # noqa: BLE001 — без карти: лише журнал, summary про це скаже
            text = None
        card = points_mod.parse_card(text or "")
        courses = {c.id: sync_mod.course_dir_name(c.fullname) for c in _courses(s)}
        control = as_of = ""
        try:
            cur = todo_mod.current_semester(_plan(s).get("semesters") or [], datetime.now(tz=_KYIV)) or {}
            for c in cur.get("courses", []):
                if semester_mod.match_course(c["name"], courses) == course_id:
                    control = {"exam": "екзамен", "zalik": "залік"}.get(c.get("kind"), "")
                    as_of = re.sub(r"^Станом на\s*", "", c.get("date") or "")
        except Exception:  # noqa: BLE001 — кабінет лежить: без форми контролю
            pass
        try:   # url завдань минулих потоків — ті ж дати, що й для «без терміну» в todo
            start = todo_mod.semester_start(datetime.now(tz=_KYIV)).timestamp()
            stale = {f"{BASE_URL}/mod/assign/view.php?id={a['cmid']}"
                     for c in _ws(name).call("mod_assign_get_assignments", courseids=[course_id])["courses"]
                     for a in c["assignments"]
                     if (a.get("timemodified") or 0) < start - 365 * 86400
                     and (a.get("allowsubmissionsfromdate") or 0) < start and (a.get("duedate") or 0) < start}
        except Exception:  # noqa: BLE001
            stale = set()
        return points_mod.build(courses.get(course_id, f"Курс {course_id}"), _plain(items), total, card,
                                control, as_of, stale)
    return _run(name, go)


@tool(annotations=READ)
def tech_card(course_id: int, max_chars: int = 15000, account: str = "") -> dict:
    """Технологічна карта курсу — путівник по предмету: форма контролю, бали за кожну роботу
    й навчальні тижні, коли що за планом. Сам знаходить файл карти в курсі (xlsx, docx, pdf).
    current_week і weeks (тиждень → дати) — щоб зіставити тижні карти з календарем; терміни в
    ПНС важливіші за карту: карта — для прогнозу. На «скільки балів за ЛР», «скільки треба до заліку/допуску» — сюди,
    а поточні бали студента — з my_semester чи course_grades."""
    name = _single(account)

    def go(s: MoodleSession) -> dict:
        found, text = _card_text(name, s, course_id)
        if not found:
            return {"found": False, "note": "Файлу тех. карти в курсі немає. Розподіл балів часто є в "
                                            "силабусі чи робочій програмі (розділ «Загальне»), інакше — у викладача."}
        if text is None:
            return {"found": True, "file": found["name"], "text": None,
                    "note": "Формат не читається (старий .xls/.doc). Скачай: download_files з цим посиланням.",
                    "url": sync_mod._session_url(found["url"])}
        try:
            week = cabinet_schedule.fetch_schedule(s.userid, s.username, None).get("current_week")
        except Exception:  # noqa: BLE001 — кабінет лежить: тиждень порахуємо від початку семестру
            week = None
        return {"found": True, "file": found["name"],
                **semester_mod.study_weeks(datetime.now(tz=_KYIV), week),
                "truncated": len(text) > max_chars, "text": text[:max(1000, max_chars)]}
    return _run(name, go)


@tool(annotations=READ)
def todo(account: str = "") -> dict:
    """«Що мені здати?», «чи є в мене борги?» — головний інструмент для таких питань.

    Один виклик: усе, що чекає здачі в цьому семестрі (з календаря ПНС), прострочене з
    позначкою «ще приймають» чи «вже ні», незданi роботи, де викладач не вказав термін
    (no_due_date — орієнтир дай за tech_card), і академборги минулих семестрів з кабінету.
    summary — готовий текст для людини: показуй його як є, своїми словами лише додай,
    з чого почати. Списки поруч — ті самі пункти з посиланнями, для подальших дій."""
    name = _single(account)
    return _run(name, lambda s: _with_update_note(_todo_result(name, s)))


def _todo_result(name: str, s: MoodleSession) -> dict:
    """Те, що віддає todo: спільне з my_day (кеш робить другий виклик дешевим)."""
    now = datetime.now(tz=_KYIV)
    names = {c.id: sync_mod.course_dir_name(c.fullname) for c in _courses(s)}
    back = (now - todo_mod.semester_start(now)).days + 1
    events = [{"course": names.get(d.course_id, ""), "name": d.name, "due": d.due, "module": d.modulename,
               "instance": d.instance, "url": d.url, "actionable": d.actionable, "eventtype": d.eventtype}
              for d in _deadlines(s, 180, back) if d.modulename != "zoom"]
    try:
        assigns = _cached(s.username, ("assigns",), lambda: [
            {**a, "course": c["id"]} for c in _ws(name).call("mod_assign_get_assignments")["courses"]
            for a in c["assignments"]])
    except Exception:  # noqa: BLE001 — без цього прострочене піде в «ще приймають», а без терміну — не видно
        assigns = []
    cutoffs = {a["id"]: a.get("cutoffdate") or 0 for a in assigns}
    try:
        plan = _plan(s)
    except Exception:  # noqa: BLE001 — кабінет лежить: без академборгів, summary про це не бреше
        plan = None
    no_due = _cached(s.username, ("no_due",), lambda: _no_due(name, s, assigns, plan, names, now))
    return todo_mod.build(events, cutoffs, plan, now, no_due)


@tool(annotations=READ)
def my_day(account: str = "") -> dict:
    """«Що в мене сьогодні?», «мій день», «що до пари» — пари на сьогодні (а якщо вже
    скінчились — найближчий день з парами) і під кожною: що з цього предмета горить,
    прострочене чи без терміну. summary — готовий текст, покажи як є."""
    name = _single(account)

    def go(s: MoodleSession) -> dict:
        sched = _cached(s.username, ("schedule",), lambda: cabinet_schedule.fetch_schedule(s.userid, s.username, None))
        return _with_update_note(day_mod.build(sched, _todo_result(name, s), datetime.now(tz=_KYIV)))
    return _run(name, go)


def _no_due(name: str, s: MoodleSession, assigns: list[dict], plan: dict | None,
            names: dict[int, str], now: datetime) -> list[dict]:
    """Незданi завдання без терміну з предметів поточного семестру (за планом кабінету;
    плану немає — з усіх видимих курсів)."""
    visible = {c.id: sync_mod.course_dir_name(c.fullname) for c in _courses(s) if not c.hidden}
    sem = todo_mod.current_semester((plan or {}).get("semesters") or [], now)
    current = ({cid for c in sem["courses"] if (cid := semester_mod.match_course(c["name"], visible))}
               if sem else set(visible))
    cands = todo_mod.no_due_candidates(assigns, current, now)[:30]
    ws = _ws(name)

    def pending(a: dict) -> dict | None:
        try:
            st = ws.call("mod_assign_get_submission_status", assignid=a["id"])
        except Exception:  # noqa: BLE001 — не знаємо статусу: краще не лякати зайвим
            return None
        sub = ((st.get("lastattempt") or {}).get("submission") or {}).get("status", "new")
        graded = (st.get("lastattempt") or {}).get("gradingstatus") == "graded"
        if sub == "submitted" or graded:
            return None
        return {"course": names.get(a["course"], ""), "course_id": a["course"], "work": a["name"].strip(),
                "url": f"{BASE_URL}/mod/assign/view.php?id={a['cmid']}"}
    with ThreadPoolExecutor(max_workers=6) as pool:
        rows = [r for r in pool.map(pending, cands) if r]
    # «ЛР 6» перед «ЛР 7», а не за рядком: номери порівнюємо як числа
    nat = lambda t: [int(x) if x.isdigit() else x for x in re.split(r"(\d+)", t)]
    return sorted(rows, key=lambda r: (r["course"], nat(r["work"])))


# ── розклад ───────────────────────────────────────────────────────────────────

@tool(annotations=READ)
def schedule(week: int | None = None, account: str = "") -> Any:
    """Тижневий розклад занять з «Єдиного кабінету» ХНЕУ (cabinet.hneu.edu.ua/schedule/).
    week=None — поточний тиждень; інший тиждень — його номер (поле week/current_week).
    days: [{weekday, date, lessons: [{pair, time, subject, type, room, teacher, subgroup}]}]."""
    return _each(account, lambda s: _plain(
        cabinet_schedule.fetch_schedule(s.userid, s.username, week)))


# ── індивідуальний план (усі семестри) ────────────────────────────────────────

@tool(annotations=READ)
def personal_plan(account: str = "") -> Any:
    """Індивідуальний план з «Єдиного кабінету» ХНЕУ: оцінки з предметів за ВСІ семестри.
    semesters: [{semester, n, courses: [{name, grade, grade_raw, hours, credits, teacher, date,
    kind}]}], новіші семестри першими. kind: exam (екзамен) | zalik (залік) | ""."""
    return _each(account, lambda s: _plain(
        _plan(s)))


# ── оцінки ────────────────────────────────────────────────────────────────────

@tool(annotations=READ)
def grades_overview(account: str = "") -> Any:
    """Підсумкові бали по всіх курсах (звіт «Огляд оцінок» ПНС), з ECTS якщо є."""
    return _each(account, lambda s: [
        {**_plain(g), "course_name": sync_mod.course_dir_name(g.course_name)} for g in grades.get_overview(s)])


@tool(annotations=READ)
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

@tool(annotations=READ)
def course_contents(course_id: int, account: str = "") -> Any:
    """Структура сторінки курсу: секції (теми) і модулі в них — матеріали, завдання,
    тести, Zoom, журнали відвідуваності; з посиланнями та обмеженнями доступу."""
    def go(s: MoodleSession) -> list[dict]:
        r = s.client.get("/course/view.php", params={"id": course_id})
        r.raise_for_status()
        sections = parse_course_page(r.text)
        if sections is None:
            raise RuntimeError("Не вдалось розібрати сторінку курсу (немає доступу чи змінилась верстка)")
        fill_tile_sections(s.client, course_id, sections, r.text)
        return _plain(sections)
    return _each(account, go)


@tool(annotations=READ)
def assignment(cmid: int, account: str = "") -> Any:
    """Умова завдання (mod/assign) і прикріплені файли. cmid — id модуля з course_contents."""
    def go(s: MoodleSession) -> dict:
        r = s.client.get("/mod/assign/view.php", params={"id": cmid})
        r.raise_for_status()
        parsed = parse_assign_intro(r.text)
        if parsed is None:
            raise RuntimeError("Це не сторінка завдання або немає доступу")
        text, files = parsed
        return {"text": text[:12000], "truncated": len(text) > 12000, "files": files,
                "url": f"{BASE_URL}/mod/assign/view.php?id={cmid}"}
    return _each(account, go)


@tool(annotations=READ)
def search(query: str, category: str = "core-course-content", my_courses_only: bool = False,
           account: str = "") -> Any:
    """Глобальний пошук ПНС (як сторінка «Пошук»). category: core-all (усі),
    core-course-content (зміст курсу, за замовчуванням), core-courses (курси), core-users (користувачі).
    my_courses_only=True — лише у курсах, на які записаний студент."""
    if category not in search_mod.CATEGORIES:
        raise ValueError(f"category має бути одним із: {', '.join(search_mod.CATEGORIES)}")
    return _each(account, lambda s: _plain(search_mod.search(s.client, query, category, my_courses_only)))


@tool(annotations=READ)
def read_page(path: str, max_chars: int = 8000, account: str = "") -> Any:
    """Текст будь-якої сторінки ПНС (лише основний блок, без навігації) — коли окремого
    інструмента немає. path — шлях на pns.hneu.edu.ua, напр. "/mod/page/view.php?id=123"."""
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError("path має бути шляхом на ПНС, що починається з /")
    # Сторінка відмітки сама записує присутність уже на GET (автостатус без пароля),
    # тож «прочитати» її — це вже дія. Відмічається людина сама в ПНС.
    if "/mod/attendance/attendance.php" in path.split("?")[0].lower():
        raise ValueError("Сторінку відмітки не читаю: саме відкриття може відмітити. "
                         "Відвідуваність — course_attendance; відмічайся сам у ПНС")

    def go(s: MoodleSession) -> dict:
        r = s.client.get(path)
        r.raise_for_status()
        text = main_soup(r.text).get_text("\n", strip=True)
        return {"url": str(r.url), "text": text[:max(500, min(50000, max_chars))],
                "truncated": len(text) > max_chars}
    return _each(account, go)


# ── відвідуваність ────────────────────────────────────────────────────────────

@tool(annotations=READ)
def course_attendance(course_id: int, account: str = "") -> Any:
    """Відвідуваність курсу: усі заняття по кожному журналу + офіційна статистика ПНС.
    can_mark=True — заняття зараз відкрите для відмітки; відмічається людина сама в ПНС
    (сервер цього не робить і attendance.php не відкриває)."""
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


# ── файли ─────────────────────────────────────────────────────────────────────

@tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
def download_files(targets: list[str], only: list[str] | None = None, subdir: str = "",
                   list_only: bool = False, overwrite: bool = False, account: str = "") -> dict:
    """Скачати файли з ПНС у теку завантажень (PNS_DOWNLOAD_DIR, ~/Downloads/pns-mcp). ПНС не змінює.
    targets: url модуля з course_contents (resource, folder, assign — файли умови; url — зовнішнє
    посилання, повернеться в external), пряме посилання pluginfile.php або cmid.
    only — фрагменти імені файлу без регістру, напр. ["ЛР-06", ".zip"]. subdir — підтека, напр. "АКіКМ/ЛР6".
    list_only — лише показати. overwrite=False — новий файл отримує « (1)». account — рівно один акаунт.
    → {dir, saved, listed, external, errors}."""
    name = _single(account)
    if not targets:
        raise ValueError("targets порожній — передай url модуля, pluginfile.php чи cmid")
    dest = files_mod.safe_subdir(DOWNLOAD_DIR, subdir)
    needles = [n.casefold() for n in (only or []) if n.strip()]

    def go(s: MoodleSession) -> dict:
        saved, listed, external, errors = [], [], [], []
        for target in targets:
            try:
                found = files_mod.find_files(s.client, str(target), BASE_URL)
            except files_mod.FileError as e:
                errors.append({"target": target, "error": str(e)})
                continue
            if found.external:
                external.append({"target": target, "name": found.name, "link": found.external})
            picked = [f for f in found.files
                      if not needles or any(n in f["name"].casefold() for n in needles)]
            if not picked and not found.external:
                errors.append({"target": target, "error": "файлів не знайдено"
                               + (" за фільтром only" if found.files else "")})
            for f in picked:
                item = {"name": f["name"], "source": found.name or target, "url": f["url"]}
                if list_only:
                    listed.append(item)
                    continue
                try:
                    res = files_mod.save_file(s.client, f["url"], dest, BASE_URL, f["name"],
                                              overwrite, _MAX_DOWNLOAD_MB * 2**20)
                    saved.append({**res, "source": item["source"]})
                except (files_mod.FileError, httpx.HTTPError, OSError) as e:
                    errors.append({"target": f["name"], "error": str(e)})
        return {"dir": str(dest), "saved": saved, "listed": listed,
                "external": external, "errors": errors}
    return _run(name, go)


# ── робоча тека курсу ─────────────────────────────────────────────────────────

@tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
def sync_course(course_id: int, folder: str = "", max_mb: int = 50, with_submissions: bool = True,
                dry_run: bool = False, account: str = "") -> dict:
    """Вивантажити курс у робочу теку для лаб: PNS_COURSES_DIR (~/ПНС) / <курс або folder>. ПНС не змінює.
    README.md — роботи, терміни, статуси, оцінки, посилання; ЛРn/пнс/ — умова (<завдання>.md), файли,
    софт; ЛРn/пнс/здано/ і відгук/ — здане й відгук; ЛРn/моє/ — для роботи студента (синк не чіпає).
    Поруч із docx/pptx/pdf — <файл>.md з текстом. Повторний виклик докачує лише нове; файли понад
    max_mb — у skipped_too_big; dry_run — лише показати. Інший акаунт — у ~/ПНС/<ім'я>/.
    account — рівно один акаунт."""
    name = _single(account)
    max_bytes = max(1, min(_MAX_DOWNLOAD_MB, max_mb)) * 2**20
    # інший акаунт — у свою підтеку (~/ПНС/Катя/…), щоб курси двох людей не змішались
    root, acc = (COURSES_DIR, "") if name == _default_name() else (COURSES_DIR / _account_dir(name), name)
    return _run(name, lambda s: sync_mod.sync(_ws(name), s.client, BASE_URL, course_id, root,
                                              folder, max_bytes, with_submissions, dry_run, acc))


def _account_dir(name: str) -> str:
    """Тека акаунта: перший алиас («Катя»), інакше ім'я з .env."""
    return files_mod.safe_name((_ALIASES.get(name) or [name])[0]) or name


@tool(annotations=READ)
def read_course_file(path: str, max_chars: int = 20000) -> dict:
    """Текст файлу з теки, яку вивантажив sync_course (для клієнтів без доступу до диска,
    напр. Claude Desktop). path — повний шлях або відносно PNS_COURSES_DIR. Для docx/pptx/pdf
    віддає текстову копію (.md), для .md/.txt — сам файл."""
    p = Path(os.path.expanduser(path))
    p = (p if p.is_absolute() else COURSES_DIR / p).resolve()
    if COURSES_DIR.resolve() not in p.parents:
        raise ValueError(f"Лише файли всередині {COURSES_DIR}")
    side = p.with_name(p.name + ".md")
    if side.exists():
        text = side.read_text(encoding="utf-8")
    elif p.suffix.lower() in (".md", ".txt", ".csv"):
        text = p.read_text(encoding="utf-8", errors="replace")
    else:
        text = text_mod.extract(p)
        if text is None:
            raise ValueError("Текст з цього формату не дістати")
    limit = max(500, min(200000, max_chars))
    return {"path": str(p), "text": text[:limit], "truncated": len(text) > limit}


# ── огляд курсу ───────────────────────────────────────────────────────────────

@tool(annotations=READ)
def course_overview(course_ids: list[int] | None = None, with_files: bool = True, account: str = "") -> Any:
    """Повний розбір курсу одним викликом замість багатьох course_contents / submission_status.
    По кожній роботі: завдання зі статусом, терміном, оцінкою, зданими файлами, файлами умови й rules
    (правило імені файлу), тести, матеріали й посилання. Окремо course_materials (те, що не
    прив'язалось до роботи, — дивись і його) і notes. ПНС не змінює.
    course_ids=None — усі видимі курси (кілька секунд на курс). with_files=False — швидше, без імен файлів."""
    def go(s: MoodleSession) -> list[dict]:
        ids = course_ids or [c.id for c in _courses(s) if not c.hidden]
        out = []
        for cid in ids:
            try:
                out.append(overview_mod.overview(s.client, int(cid), BASE_URL, with_files))
            except (files_mod.FileError, sub.SubmitError, RuntimeError, httpx.HTTPError) as e:
                out.append({"course_id": cid, "errors": [{"error": f"{type(e).__name__}: {e}"}]})
        return out
    return _each(account, go)


# ── здача робіт ───────────────────────────────────────────────────────────────

@tool(annotations=READ)
def submission_status(cmid: int, account: str = "") -> Any:
    """Стан відповіді на завдання (mod/assign): статус роботи й оцінення, кінцевий термін,
    скільки лишилось часу, вже здані файли, оцінка; can_edit — чи можна зараз здавати/міняти;
    rules — умова завдання (там часто вимоги до імені файлу, напр. «Прізвище_ЛР6.docx")."""
    return _each(account, lambda s: sub.status(s.client, cmid))



def _task_text(s: MoodleSession, cmid: int, intro: str) -> str:
    """Текст умови завдання: вступ + прикріплені файли (pdf/docx/txt, до 5 МБ) — там зазвичай
    і правило назви файлу. Не вдалось — що є."""
    texts = [intro or ""]
    try:
        page = s.client.get("/mod/assign/view.php", params={"id": cmid})
        texts[0], files = parse_assign_intro(page.text) or (intro, [])
        for f in files[:4]:
            ext = Path(f["name"]).suffix.lower()
            if ext not in (".pdf", ".docx", ".txt", ".md", ".pptx"):
                continue
            r = s.client.get(sync_mod._session_url(f["url"]), follow_redirects=True)
            if r.status_code == 200 and len(r.content) < 5 * 2**20:
                texts.append(text_mod.extract_bytes(ext, r.content) or "")
    except Exception:  # noqa: BLE001 — перевірка назви — порада, не причина зупиняти здачу
        pass
    return "\n".join(texts)


def submit_allowed() -> bool:
    """Здача вимкнена, поки людина сама не ввімкне PNS_ALLOW_SUBMIT (у вікні налаштувань чи в
    розширенні Claude Desktop). Перевірка (confirm=False) працює завжди."""
    return config.flag("PNS_ALLOW_SUBMIT")


_BUNDLE = config.flag("PNS_BUNDLE")           # запущено як розширення Claude Desktop (.mcpb)
SUBMIT_OFF = ("Здачу робіт вимкнено, і так задумано: агент не здає нічого, поки людина сама цього не "
              "ввімкне. Де ввімкнути: " + ("Claude Desktop → Settings → Extensions → ПНС ХНЕУ → «Дозволити здачу "
                                           "робіт»" if _BUNDLE else "open_settings → «Здача робіт»")
              + ". Або здати самому в ПНС за посиланням на завдання.")


def _journal(entry: dict) -> None:
    """Рядок у «Журнал здач.md» у теці курсів: що, коли, куди, чим скінчилось. Лише локально."""
    path = COURSES_DIR / "Журнал здач.md"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        with path.open("a", encoding="utf-8") as f:
            if new:
                f.write("# Журнал здач pns-mcp\n\nКожна здача, яку зробив агент після твого «так».\n\n"
                        "| Коли | Завдання | Файли | Результат |\n|---|---|---|---|\n")
            f.write(f"| {datetime.now(tz=_KYIV):%d.%m.%Y %H:%M} | {entry['assignment']} (cmid {entry['cmid']}) | "
                    f"{', '.join(entry['files'])} | {entry['result']} |\n")
    except OSError:
        pass                                  # журнал — зручність, здачу він не зупиняє

@tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
def submit_assignment(cmid: int, files: list[str], mode: str = "replace", confirm: bool = False,
                      finalize: bool = False, accept_statement: bool = False, account: str = "") -> dict:
    """Здати роботу в завдання ПНС: завантажити локальні файли як відповідь.

    Здача вимкнена за замовчуванням (PNS_ALLOW_SUBMIT): тоді працює лише перевірка, а next
    пояснює, як увімкнути. Кожна справжня здача пишеться в «Журнал здач.md» у теці курсів.

    Перевірка ще й шукає в умові (вступ і прикріплені pdf/docx) правило назви файлу
    («recipe-page_Прізвище_ЛР4») і кладе в warnings, якщо файл названо інакше.

    ПОРЯДОК ОБОВ'ЯЗКОВИЙ:
      1. confirm=False — лише ПЕРЕВІРКА (завдання, термін, що здано, ліміти, problems); ПНС не змінюється.
      2. Покажи підсумок (завдання, файли, що буде замінено) і отримай явне «так» користувача.
      3. Той самий виклик з confirm=True. Без явного «так» у чаті confirm=True НЕ викликай.
    cmid — з course_contents; files — шляхи на комп'ютері. mode: "replace" — замінити здане, "add" — додати.
    finalize=True — натиснути «Надіслати на оцінювання» (після цього міняти зазвичай не можна).
    accept_statement=True — заява про авторство, лише коли користувач погодився. account — рівно один акаунт.

    УВАГА: «прикріпити файл без здачі» в ПНС неможливо. confirm=True завжди = справжня здача викладачу:
    у завданнях без чернеток (напр. проєкти АСД) «Зберегти» одразу дає статус «Здано на оцінення»,
    і finalize нічого не змінює. Не називай результат «чернеткою», поки в відповіді state не 'draft'.
    Перед confirm=True прямо скажи людині, що файли підуть викладачу одразу."""
    if mode not in ("replace", "add"):
        raise ValueError('mode має бути "replace" або "add"')
    if not files:
        raise ValueError("files порожній — передай шляхи до файлів")
    name = _single(account)

    def go(s: MoodleSession) -> dict:
        before = sub.status(s.client, cmid)
        form = sub.edit_form(s.client, cmid)
        local, problems = sub.check_files(files, form, mode)
        if form.unsupported:
            problems.append("У формі є інші поля відповіді, які інструмент не заповнює: "
                            + ", ".join(form.unsupported))
        plan = {
            "account": name,
            "assignment": before["name"],
            "cmid": cmid,
            "status": before["status"],
            "rules": before["rules"],
            "already_submitted": form.draft_files,
            "will_remove": form.draft_files if mode == "replace" else [],
            "will_upload": local,
            "limits": {"max_files": form.maxfiles, "max_mb": round(form.maxbytes / 2**20, 1) if form.maxbytes else None,
                       "accepted_types": form.accepted_types or "будь-які"},
            "needs_finalize": before["needs_finalize"],
            "current_state": sub.submission_state(before["status"]),
            "save_effect": ("confirm=True = СПРАВЖНЯ ЗДАЧА викладачу. Окремо «прикріпити» файл у ПНС "
                            "не можна; чернетка існує лише в завданнях, де після збереження з'являється "
                            "кнопка «Надіслати на оцінювання» (до першого збереження це невідомо). "
                            "Скажи людині це прямо, а не «здам як чернетку»."),
            "problems": problems,
            "warnings": [],
        }
        task_text = _task_text(s, cmid, before.get("rules", ""))
        naming = naming_mod.check([f["name"] for f in local], task_text)
        # зміст: умову й текст звіту — агенту, щоб він сам звірив, чи закрито всі пункти
        # (вирішувати за людину сервер не береться — лише дає обидва тексти поруч)
        reports = {}
        for f in local:
            ext = Path(f["name"]).suffix.lower()
            if ext in (".docx", ".pdf", ".txt", ".md", ".pptx"):
                body = text_mod.extract(Path(f["path"])) if f.get("path") else None
                if body:
                    reports[f["name"]] = body[:6000]
        if reports and task_text.strip():
            plan["condition_excerpt"] = task_text.strip()[:6000]
            plan["report_excerpts"] = reports
            plan["content_check"] = ("Звір report_excerpts з condition_excerpt: перелічи людині пункти умови, "
                                     "яких у звіті не видно, — до здачі, а не після.")
        if naming:
            plan["naming"] = naming
            if not naming["ok"]:
                plan["warnings"].append(
                    "Назва файлу, схоже, не за правилом з умови: очікується як «"
                    + "» або «".join(naming["expected"]) + "», а є «" + "», «".join(naming["bad"])
                    + "». Перейменуй (прізвище можна латиницею), якщо правило справді про цей файл.")
        if not confirm:
            if plan["warnings"] and not problems:
                plan["next_note"] = "Спершу покажи людині warnings — це не блокує здачу, але через це роботи повертають."
            plan["next"] = (SUBMIT_OFF if not submit_allowed() else
                            "Це лише перевірка. Покажи її користувачу і повтори з confirm=True "
                            "тільки після його явного підтвердження." if not problems
                            else "Є проблеми — виправ їх, перш ніж здавати.")
            return {"submitted": False, "submit_enabled": submit_allowed(), **plan}
        if not submit_allowed():
            raise PermissionError(SUBMIT_OFF)
        if problems:
            raise RuntimeError("Не здаю: " + "; ".join(problems))
        names = [f["name"] for f in local]
        try:
            sub.submit(s.client, cmid, form, local, mode, finalize, accept_statement)
        except Exception as e:
            _journal({"assignment": before["name"], "cmid": cmid, "files": names,
                      "result": f"❌ помилка: {str(e)[:80]}"})
            raise
        _forget(s.username)
        after = sub.status(s.client, cmid)
        uploaded = {f["name"] for f in local}
        missing = sorted(uploaded - set(after["submitted_files"]))
        _journal({"assignment": after["name"], "cmid": cmid, "files": names,
                  "result": "✅ здано" + (" і надіслано на оцінювання" if finalize else "")
                  if not missing else f"⚠️ не з'явились: {', '.join(missing)}"})
        state = sub.submission_state(after["status"])
        if after["needs_finalize"]:
            note = ("Файли збережено як ЧЕРНЕТКУ: викладач їх ще не бачить як здані. Завдання чекає "
                    "«Надіслати на оцінювання» — повтори з finalize=True, якщо користувач цього хоче.")
        elif state == "submitted":
            note = ("Роботу ЗДАНО викладачу одразу: у цьому завданні немає кроку чернетки, «Зберегти» = здача. "
                    "Змінити файли можна, поки завдання відкрите (mode=\"replace\"); "
                    "окремого «Надіслати на оцінювання» тут немає.")
        else:
            note = ""
        return {
            "submitted": not missing,
            "state": state,                       # draft | submitted | none
            "assignment": after["name"],
            "status": after["status"],
            "submitted_files": after["submitted_files"],
            "missing_after_submit": missing,
            "needs_finalize": after["needs_finalize"],
            "note": note,
        }
    return _run(name, go)


# ── тести (mod/quiz) ──────────────────────────────────────────────────────────
# Два режими: «api» — відповіді вносять інструменти нижче; «browser» — агент клікає в панелі
# браузера, а сервер саму спробу НЕ відкриває (тест може блокувати паралельні з'єднання),
# лише веде архів через quiz_record. Одна спроба — один режим і одна сесія.

def quiz_allowed() -> bool:
    """Тести вимкнені, поки людина сама не ввімкне PNS_ALLOW_QUIZ: старт спроби запускає
    таймер і забирає спробу, а завершення не скасувати."""
    return config.flag("PNS_ALLOW_QUIZ")


QUIZ_OFF = ("Проходження тестів вимкнено, і так задумано: агент не починає тест і не відповідає, поки людина "
            "сама цього не ввімкне. " + ("У розширенні Claude Desktop цього вмикача немає. " if _BUNDLE else
                                         "Де ввімкнути: open_settings → «Тести», потім перезапустити застосунок. ")
            + "Або пройти тест самому в ПНС за посиланням.")

NEED_CONFIRM = ("Покажи людині таблицю: питання · відповідь · джерело · сумнів (quiz_finish без confirm дає "
                "doubts) і повтори з confirm=True, user_confirmed=True лише після її «відправляй».")

_browser_attempts: set[int] = set()     # спроби в режимі браузера: сервер їх не відкриває


def _left(seconds: int | None) -> dict:
    if seconds is None:
        return {"time_left": "без обмеження в часі"}
    seconds = max(0, seconds)
    ends = datetime.now(tz=_KYIV).timestamp() + seconds
    return {"time_left": f"{seconds // 60} хв {seconds % 60:02d} с", "time_left_s": seconds,
            "ends_at": datetime.fromtimestamp(ends, tz=_KYIV).strftime("%H:%M:%S")}


def _quiz_settings(name: str, s: MoodleSession, cmid: int, fresh: bool = False) -> dict:
    fetch = lambda: quiz_mod.settings(_ws(name), cmid)          # noqa: E731
    return fetch() if fresh else _cached(s.username, ("quiz", cmid), fetch)


def _quiz_store(name: str, st: dict) -> quiz_store.Store:
    root = COURSES_DIR if name == _default_name() else COURSES_DIR / _account_dir(name)
    return quiz_store.Store(root, sync_mod.course_dir_name(st["course_name"] or "Курс"), st["name"])


def _guard_api(attempt: int) -> None:
    if attempt in _browser_attempts:
        raise RuntimeError("Ця спроба йде в режимі браузера: сервер її не відкриває (одна спроба — одна "
                           "сесія). Продовжуй кліками в панелі, архів — quiz_record.")


def _quiz_state(name: str, s: MoodleSession, attempt: int, cmid: int = 0, with_images: bool = True) -> dict:
    """Питання спроби для агента + картинки на диску + знімок в архів."""
    pages = quiz_mod.all_pages(s.client, attempt, cmid)
    cmid = pages[0].cmid or cmid
    total = pages[0].pages
    dest = DOWNLOAD_DIR / "Тести" / str(attempt)
    questions, errors, snapshot = [], [], {}
    for p in pages:
        for q in p.questions:
            v = quiz_mod.question_view(q)
            if with_images:
                for img in v.get("images", []) + [i for r in v.get("rows", []) for i in r.get("images", [])]:
                    try:
                        res = files_mod.save_file(s.client, img["url"], dest, BASE_URL,
                                                  f"{q.number}-{img['name']}", overwrite=True)
                        img["path"] = res["path"]
                    except (files_mod.FileError, httpx.HTTPError, OSError) as e:
                        errors.append(f"{q.number}: {img['name']}: {e}")
            questions.append(v)
            if q.controls:
                rec = quiz_store.record(v)
                saved = quiz_mod.saved_labels(q)
                if saved:
                    rec["answer"] = saved
                snapshot[quiz_store.view_key(v)] = rec
    out = {
        "attempt": attempt,
        "cmid": cmid,
        **_left(pages[-1].time_left),
        "pages_total": total,
        "pages_loaded": len(pages),
        "sequential": len(pages) < total,
        "questions": questions,
        "unanswered": [q["number"] for q in questions
                       if not q["answer_format"].startswith("без") and "saved" not in q],
    }
    try:
        st = _quiz_settings(name, s, cmid)
        store = _quiz_store(name, st)
        store.save(attempt, questions=snapshot)
        out["archive"] = str(store.dir)
    except Exception as e:  # noqa: BLE001 — архів — зручність, тест він не зупиняє
        out["archive_error"] = str(e)[:200]
    if errors:
        out["image_errors"] = errors
    if out["sequential"]:
        out["note"] = ("Навігація послідовна: видно лише поточну сторінку. Відповідай на неї через "
                       "quiz_answer — він збереже й відкриє наступну. Назад повернутись не можна.")
    return out


def _doubts(data: dict) -> list[dict]:
    out = []
    for q in sorted(data.get("questions", {}).values(), key=lambda q: int(q["number"]) if str(q.get("number", "")).isdigit() else 999):
        if quiz_store.is_doubt(q):
            out.append({"number": q.get("number"), "answer": q.get("answer"),
                        "confidence": q.get("confidence"), "source": q.get("source") or "—",
                        "alternatives": q.get("alternatives") or [], "why": q.get("why") or ""})
    return out


def _collect_result(name: str, s: MoodleSession, cmid: int, attempt: int) -> dict:
    """Оцінка завершеної спроби: огляд → мобільний API → різниця журналу оцінок. → result."""
    st = _quiz_settings(name, s, cmid, fresh=True)
    store = _quiz_store(name, st)
    data = store.load(attempt)
    res: dict[str, Any] = {}
    rev = quiz_mod.review(s.client, attempt, cmid)
    if rev:
        per_q = {}
        for r in rev:
            per_q[quiz_store.key_for(r["text"], r["rows"], r["options"])] = {
                "state": r["state"], "mark": r["mark"], "max": r["max"], "number": r["number"]}
        res["per_question"] = per_q
        marks = [r["mark"] for r in rev if r["mark"] is not None]
        if marks:
            res.update(sumgrades=sum(marks), source="огляд спроби в ПНС")
    att = next((a for a in st["attempts"] if a["attempt"] == attempt), None)
    if att and att.get("sumgrades") is not None and "sumgrades" not in res:
        res.update(sumgrades=att["sumgrades"], source="ПНС (мобільний API)")
    if res.get("sumgrades") is not None and st.get("sumgrades"):
        res["max"] = st["sumgrades"]
        res["grade"] = round(res["sumgrades"] / st["sumgrades"] * (st.get("grade") or st["sumgrades"]), 2)
        res["grade_max"] = st.get("grade") or st["sumgrades"]
        res["display"] = f"{res['grade']:g}/{res['grade_max']:g} ({res['sumgrades']:g} з {res['max']:g} балів)"
    try:
        items = grades.get_course_grades(s, st["course_id"], with_status=False)
    except Exception:  # noqa: BLE001 — журнал недоступний: лишаємо те, що дав ПНС
        items = []
    change = quiz_store.total_change(data.get("course_total_before"), quiz_store.course_total_row(items))
    if change:
        res["course_total"] = change
    if res.get("grade") is None:
        after = quiz_store.grade_row(items, st["name"])
        diff = quiz_store.grade_diff(data.get("grades_before"), after)
        if diff:
            res.update(grade=diff["grade"], display=f"{diff['raw']} (було {diff['before']})",
                       source="різниця журналу оцінок до/після")
        else:
            res.update(display="ПНС поки не показує", source="—",
                       note="Оцінку приховано (часто до закриття тесту). quiz_history дотягне її пізніше.")
    store.save(attempt, result=res, cmid=cmid, quiz=st["name"], course=st["course_name"])
    store.rebuild()
    return res


@tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
def quiz_start(cmid: int, confirm: bool = False, password: str = "",
               with_images: bool = True, account: str = "") -> dict:
    """Тест ПНС (mod/quiz): інформація або старт спроби в режимі «api».

    ПОРЯДОК ОБОВ'ЯЗКОВИЙ:
      1. confirm=False — лише ІНФОРМАЦІЯ: спроби, час, warnings (навігація без повернення назад, що буде,
         коли час вийде, блокування паралельних з'єднань), blocked, що відомо з минулих спроб.
         Заодно знімок журналу оцінок — щоб потім знайти оцінку, якщо ПНС її не покаже.
      2. ДО старту прочитай матеріали теми: під час спроби з тесту НЕ виходити й нікуди не переходити.
      3. confirm=True лише після явного «так» на цей тест. Відправка — завжди лише після того, як
         людина переглянула відповіді (quiz_finish з user_confirmed=True); наперед її не дозволити.
    Режим браузера: тут лише confirm=False, старт — кліком у панелі, архів — quiz_record.
    → attempt, час, питання з варіантами, answer_format, картинки (images[].path), known_from_past.
    cmid — id модуля тесту з course_contents. password — якщо тест під паролем. account — рівно один акаунт."""
    name = _single(account)

    def go(s: MoodleSession) -> dict:
        info = quiz_mod.view(s.client, cmid)
        info.pop("start", None)
        info.pop("preflight", None)
        info["url"] = f"{BASE_URL}/mod/quiz/view.php?id={cmid}"
        st, store = None, None
        try:
            st = _quiz_settings(name, s, cmid, fresh=not confirm)
            store = _quiz_store(name, st)
        except Exception as e:  # noqa: BLE001 — без WS тест усе одно можна пройти
            info["settings_error"] = str(e)[:200]
        reason = quiz_mod.blocked(st) if st else ""
        if not confirm:
            info["quiz_enabled"] = quiz_allowed()
            if st:
                info["warnings"] = quiz_mod.warnings(st)
                info["can_go_back"] = st["navmethod"] != "sequential"
                info["overdue"] = st["overduehandling"]
                info["grademethod"] = quiz_mod.GRADEMETHOD.get(st["grademethod"], "")
            if reason:
                info["blocked"] = reason
            if store:
                past = store.attempts()
                if past:
                    info["archive"] = {"dir": str(store.dir), "attempts": len(past),
                                       "proven_answers": sum(1 for b in store.rebuild().values() if b.get("correct"))}
                try:
                    items = grades.get_course_grades(s, st["course_id"], with_status=False)
                    total = quiz_store.course_total_row(items)
                    store.save_pending({"grade_row": quiz_store.grade_row(items, st["name"]), "course_total": total})
                    if total:
                        info["course_total"] = total["raw"]
                except Exception:  # noqa: BLE001 — журнал недоступний: оцінку візьмемо з ПНС
                    pass
            info["next"] = (QUIZ_OFF if not quiz_allowed() else reason or (
                "Це лише інформація. Підготуй матеріали теми, покажи людині warnings, спитай, чи починати, "
                "потім confirm=True." if info["can_start"] or info["can_continue"] else
                "Почати тест зараз не можна — див. messages."))
            return info
        if not quiz_allowed():
            raise PermissionError(QUIZ_OFF)
        if reason:
            raise RuntimeError(reason)
        attempt = quiz_mod.start(s.client, cmid, password)
        _journal({"assignment": f"тест «{info['name']}»", "cmid": cmid, "files": [f"спроба {attempt}"],
                  "result": "▶️ продовжено" if info["can_continue"] else "▶️ розпочато"})
        if store:
            prev = store.load(attempt)
            store.save(attempt, cmid=cmid, quiz=st["name"], course=st["course_name"], mode="api",
                       started_at=prev.get("started_at") or datetime.now(tz=_KYIV).isoformat(timespec="seconds"),
                       grades_before=prev.get("grades_before") or store.pending().get("grade_row"),
                       course_total_before=prev.get("course_total_before") or store.pending().get("course_total"),
                       settings={k: st[k] for k in ("navmethod", "overduehandling", "grademethod",
                                                    "timelimit", "attempts_allowed", "rules")})
        state = _quiz_state(name, s, attempt, cmid, with_images)
        out = {"quiz": info["name"], **state}
        if store:
            bank = quiz_store.build_bank([a for a in store.attempts() if a["attempt"] != attempt])
            tips = quiz_store.plan_answers(bank, state["questions"], st.get("grademethod"))
            if tips:
                out["known_from_past"] = tips
        if st and st["navmethod"] == "sequential":
            out["warning"] = "Назад повернутись не можна: кожну сторінку людина перевіряє до переходу далі."
        out["next"] = ("Відповідай на ПЕРШЕ питання (quiz_answer з одним номером), покажи його людині; потім "
                       "quiz_probe_back з другої сторінки, далі решта одним викликом і quiz_finish.")
        return out
    return _run(name, go)


@tool(QUIZ_ON, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
def quiz_attempt(attempt: int, with_images: bool = False, account: str = "") -> dict:
    """Поточний стан спроби (режим «api»): питання, що збережено (saved), що без відповіді (unanswered),
    скільки лишилось часу; знімок в архів. ПНС не змінює. with_images=True — ще раз скачати картинки."""
    _guard_api(attempt)
    name = _single(account)
    return _run(name, lambda s: _quiz_state(name, s, attempt, 0, with_images))


@tool(QUIZ_ON, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
def quiz_answer(attempt: int, answers: dict[str, Any], account: str = "") -> dict:
    """Зберегти відповіді в спробі (режим «api»; до відправки їх можна міняти).

    answers — {номер питання: відповідь}. Відповідь — значення або об'єкт із метаданими:
      {"1": "c", "2": {"answer": "acd", "confidence": 0.6, "source": "Лекція 2, слайд 14",
                       "alternatives": ["ac"], "why": "у лекції лише a і c, d — з загальних знань"}}
      - одна відповідь — літера; кілька — «acd» чи список; можна й текст варіанта;
      - відповідність / пропуски — список текстів із choices у порядку rows; текст/число — рядок.
    confidence < 0.8 або без source — сумнів: потрапить у doubts і звіт людині.
    Спершу перевіряє ВСІ відповіді й нічого не зберігає, якщо хоч одна не підходить. Інших не зачіпає."""
    if not answers:
        raise ValueError("answers порожній — передай {номер питання: відповідь}")
    _guard_api(attempt)
    name = _single(account)

    def go(s: MoodleSession) -> dict:
        if not quiz_allowed():
            raise PermissionError(QUIZ_OFF)
        pages = quiz_mod.all_pages(s.client, attempt)
        by_number = {q.number: (p, q) for p in pages for q in p.questions}
        planned: dict[int, dict[int, dict[str, str]]] = {}
        archive: dict[str, dict] = {}
        problems = []
        for num, raw in answers.items():
            hit = by_number.get(str(num).strip())
            if hit is None:
                problems.append(f"Питання {num}: немає на відкритих сторінках (є: {', '.join(by_number)})")
                continue
            p, q = hit
            value, meta = quiz_store.split_meta(raw)
            try:
                planned.setdefault(p.page, {})[q.slot] = quiz_mod.fields_for(q, value)
                v = quiz_mod.question_view(q)
                archive[quiz_store.view_key(v)] = {**quiz_store.record(v), **meta,
                                                   "answer": quiz_mod.describe_answer(q, value)}
            except quiz_mod.QuizError as e:
                problems.append(str(e))
        if problems:
            raise RuntimeError("Нічого не збережено: " + " | ".join(problems))
        sequential = len(pages) < pages[0].pages
        for p in pages:
            if p.page in planned:
                last = p.page == pages[-1].page
                quiz_mod.save_page(s.client, p, planned[p.page],
                                   nextpage=p.page + 1 if sequential and last and p.page + 1 < p.pages else None)
        cmid = pages[0].cmid
        try:
            _quiz_store(name, _quiz_settings(name, s, cmid)).save(attempt, questions=archive)
        except Exception:  # noqa: BLE001 — архів не зупиняє тест
            pass
        state = _quiz_state(name, s, attempt, cmid, with_images=sequential)
        saved = {q["number"]: q.get("saved") for q in state["questions"]}
        doubts = [{"number": rec["number"], "answer": rec["answer"], "confidence": rec.get("confidence"),
                   "source": rec.get("source") or "—"} for rec in archive.values() if quiz_store.is_doubt(rec)]
        return {
            "saved": {str(n): saved.get(str(n)) for n in answers},
            "not_saved": [str(n) for n in answers if saved.get(str(n).strip()) in (None, "", [])],
            "doubts": doubts,
            **{k: state[k] for k in ("time_left", "time_left_s", "ends_at", "unanswered", "sequential") if k in state},
            **({"questions": state["questions"]} if sequential else {}),
            "next": ("Наступна сторінка — у questions. Назад повернутись не можна." if sequential and state["unanswered"]
                     else "Усе збережено. Далі quiz_finish(confirm=False) — підсумок і сумніви."
                     if not state["unanswered"] else f"Ще без відповіді: {', '.join(state['unanswered'])}."),
        }
    return _run(name, go)


@tool(QUIZ_ON, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
def quiz_probe_back(attempt: int, page: int = 1, account: str = "") -> dict:
    """Чи пускає тест на попередні питання (режим «api»). Відкриває сторінку page, потім page-1 —
    лише всередині спроби, зі спроби не виходить. Роби з другої сторінки, після перевірки людиною
    першого питання. Результат пишеться в архів (наступного разу перевірка не потрібна)."""
    _guard_api(attempt)
    name = _single(account)

    def go(s: MoodleSession) -> dict:
        first = quiz_mod.get_page(s.client, attempt, 0, page)
        can = quiz_mod.probe_back(s.client, attempt, first.cmid, page)
        try:
            _quiz_store(name, _quiz_settings(name, s, first.cmid)).save(attempt, can_go_back=can)
        except Exception:  # noqa: BLE001
            pass
        return {"can_go_back": can,
                "next": ("Назад можна: решту відповідей зберігай одним quiz_answer, людина перевірить усе разом."
                         if can else "Назад НЕ можна: кожну наступну сторінку людина перевіряє ДО переходу далі.")}
    return _run(name, go)


@tool(QUIZ_ON, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
def quiz_record(cmid: int, attempt: int, questions: list[dict], answers: dict[str, Any],
                can_go_back: bool | None = None, account: str = "") -> dict:
    """Архів спроби в режимі «browser»: агент передає те, що прочитав і обрав у панелі браузера.
    Саму спробу сервер НЕ відкриває (одна спроба — одна сесія). Пиши після кожної сторінки.

    questions — [{"number": "1", "text": "...", "options": ["варіант", ...], "rows": [...]?, "type": "..."}];
    answers — {номер: текст варіанта / список текстів / {"answer": ..., "confidence", "source", "alternatives", "why"}}.
    attempt — з адреси сторінки (attempt.php?attempt=N). → сумніви (doubts) і тека архіву."""
    name = _single(account)
    _browser_attempts.add(attempt)

    def go(s: MoodleSession) -> dict:
        st = _quiz_settings(name, s, cmid)
        store = _quiz_store(name, st)
        prev = store.load(attempt)
        by_num = {str(q.get("number")): q for q in questions}
        recs = {}
        for num, raw in answers.items():
            q = by_num.get(str(num))
            if q is None:
                continue
            value, meta = quiz_store.split_meta(raw)
            labels = [str(v) for v in value] if isinstance(value, (list, tuple)) else [str(value)]
            rec = {"number": str(num), "type": q.get("type", ""), "text": q.get("text", ""),
                   "options": list(q.get("options") or []), **({"rows": q["rows"]} if q.get("rows") else {}),
                   "answer": labels, **meta}
            recs[quiz_store.key_for(rec["text"], rec.get("rows") or [], rec["options"])] = rec
        data = store.save(attempt, cmid=cmid, quiz=st["name"], course=st["course_name"], mode="browser",
                          started_at=prev.get("started_at") or datetime.now(tz=_KYIV).isoformat(timespec="seconds"),
                          grades_before=prev.get("grades_before") or store.pending().get("grade_row"),
                          course_total_before=prev.get("course_total_before") or store.pending().get("course_total"),
                          questions=recs, **({"can_go_back": can_go_back} if can_go_back is not None else {}))
        return {"archive": str(store.dir), "recorded": len(recs), "doubts": _doubts(data),
                "next": "Після відправки кліком у панелі — quiz_history(cmid), щоб забрати оцінку."}
    return _run(name, go)


@tool(QUIZ_ON, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
def quiz_finish(attempt: int, confirm: bool = False, user_confirmed: bool = False, account: str = "") -> dict:
    """Завершити спробу (режим «api», «Відправити все та завершити»).

    confirm=False — підсумок: стан питань, що без відповіді, скільки часу, doubts (сумніви з
    припущеннями). ПНС не змінюється.
    confirm=True — відправити (НЕЗВОРОТНО), і лише разом з user_confirmed=True: людина переглянула
    відповіді й сказала «відправляй». Авто-відправки без перегляду немає — тест оцінюється.
    Після відправки: оцінка з огляду, мобільного API або з різниці журналу оцінок; усе — в архів."""
    _guard_api(attempt)
    name = _single(account)

    def go(s: MoodleSession) -> dict:
        page = quiz_mod.get_page(s.client, attempt, 0, 0)
        summ = quiz_mod.summary(s.client, attempt, page.cmid)
        empty = [r["number"] for r in summ["questions"]
                 if any(w in r["status"].lower() for w in ("ще не було", "не було відповіді", "not yet", "немає відповіді"))]
        data: dict = {}
        try:
            data = _quiz_store(name, _quiz_settings(name, s, page.cmid)).load(attempt)
        except Exception:  # noqa: BLE001
            pass
        if not confirm:
            return {"questions": summ["questions"], "unanswered": empty, **_left(summ["time_left"]),
                    "doubts": _doubts(data), "quiz_enabled": quiz_allowed(),
                    "next": QUIZ_OFF if not quiz_allowed() else NEED_CONFIRM
                    + (f" Увага: без відповіді {', '.join(empty)}." if empty else "")}
        if not quiz_allowed():
            raise PermissionError(QUIZ_OFF)
        if not user_confirmed:              # завжди: оцінюваний тест не відправляємо без перегляду
            raise PermissionError(NEED_CONFIRM)
        try:
            quiz_mod.finish(s.client, attempt, page.cmid)
        except Exception as e:
            _journal({"assignment": "тест", "cmid": page.cmid, "files": [f"спроба {attempt}"],
                      "result": f"❌ помилка: {str(e)[:80]}"})
            raise
        _forget(s.username)
        result = _collect_result(name, s, page.cmid, attempt)
        info = quiz_mod.view(s.client, page.cmid)
        _journal({"assignment": f"тест «{info['name']}»", "cmid": page.cmid, "files": [f"спроба {attempt}"],
                  "result": f"✅ завершено, {result.get('display', '')}"})
        return {"finished": True, "quiz": info["name"], "result": result, "doubts": _doubts(data),
                "messages": info["messages"], "url": f"{BASE_URL}/mod/quiz/view.php?id={page.cmid}"}
    return _run(name, go)


@tool(QUIZ_ON, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True))
def quiz_history(cmid: int, account: str = "") -> dict:
    """Архів тесту: усі спроби з оцінками (дотягує оцінку, якщо ПНС показав її пізніше — з огляду,
    мобільного API чи різниці журналу оцінок), по кожному питанню — найкраща відома відповідь і чи
    вона доведена, підказки на наступну спробу. Незавершені спроби не відкриває. Пише в архів на диску."""
    name = _single(account)

    def go(s: MoodleSession) -> dict:
        st = _quiz_settings(name, s, cmid, fresh=True)
        store = _quiz_store(name, st)
        known = {a["attempt"]: a for a in store.attempts()}
        for a in st["attempts"]:
            if a["state"] != "finished":
                continue
            rec = known.get(a["attempt"], {})
            if not rec:
                store.save(a["attempt"], cmid=cmid, quiz=st["name"], course=st["course_name"], mode="поза pns-mcp",
                           started_at=datetime.fromtimestamp(a["timestart"], tz=_KYIV).isoformat(timespec="seconds")
                           if a.get("timestart") else "")
            if (rec.get("result") or {}).get("source", "—") == "—":
                _collect_result(name, s, cmid, a["attempt"])
        bank = store.rebuild()
        atts = store.attempts()
        return {
            "quiz": st["name"], "archive": str(store.dir), "warnings": quiz_mod.warnings(st),
            "best_grade": st["best_grade"],
            "attempts": [{"attempt": a["attempt"], "mode": a.get("mode", ""),
                          "grade": (a.get("result") or {}).get("display", "ПНС поки не показує"),
                          "source": (a.get("result") or {}).get("source", "—"),
                          **({"course_total": a["result"]["course_total"]}
                             if (a.get("result") or {}).get("course_total") else {}),
                          "doubts": len(_doubts(a))} for a in atts],
            "questions": [{"text": b["text"][:200], "best": quiz_store.best_known(b)[0],
                           "proven": quiz_store.best_known(b)[1], "why": quiz_store.best_known(b)[2],
                           "wrong": b["wrong"]} for b in bank.values()],
            "explore_allowed": st.get("grademethod") == 1,
        }
    return _run(name, go)


# ── меню команд (MCP prompts) ─────────────────────────────────────────────────
# У Claude Desktop — у меню «+» біля поля вводу, в інших клієнтах — як /-команди. Людина
# обирає дію, а агенту не треба вгадувати, які інструменти кликати й у якому порядку.
# Однакові для всіх, на відміну від скілів, які кожен налаштовує під себе.

_SUBJECT = "Назва предмета, як ти її кажеш (можна скорочено: «веб», «ЗІ»)"


@mcp.prompt(name="what_to_submit", title="🔥 Що здати й борги")
def p_todo() -> str:
    """Усе, що чекає здачі, борги й академборги одним списком."""
    return ("Виклич todo і покажи summary як є. Потім одним-двома реченнями: з чого почати "
            "(спершу борги, які ще приймають, потім найближчий термін) і чим ти можеш допомогти.")


@mcp.prompt(name="my_day", title="📅 Мій день")
def p_day() -> str:
    """Сьогоднішні пари і що до кожної з них горить."""
    return ("Виклич my_day і покажи summary як є. Потім одним реченням: що зробити першим сьогодні.")


@mcp.prompt(name="my_semester", title="📚 Мій семестр")
def p_semester() -> str:
    """Предмети семестру: екзамен чи залік, бали, викладачі, що здати."""
    return ("Виклич my_semester і покажи summary як є. Додай коротко: де найменше балів відносно "
            "форми контролю і що з цим робити найближчим часом.")


@mcp.prompt(name="subject", title="🎓 Усе по предмету")
def p_subject(subject: str) -> str:
    """Предмет цілком: план кабінету, роботи в ПНС, тех. карта, що без терміну."""
    return f"""Предмет: «{subject}».
1. my_semester — знайди цей предмет (назви в кабінеті й ПНС різняться, зіставляй за змістом):
   форма контролю, поточні бали, викладач, course_id.
2. course_overview([course_id]) — усі роботи з умовами, терміном, статусом і оцінкою.
3. tech_card(course_id) — скільки дає кожна робота і в який навчальний тиждень за планом.
Покажи таблицею: робота · термін у ПНС · тиждень за тех. картою · статус · бали.
Роботи БЕЗ терміну в ПНС винеси окремо й підкажи орієнтир з тех. карти («за планом —
тиждень N, це дд.мм–дд.мм»): викладачі часто не ставлять терміни, і саме тут усі плутаються.
Наприкінці: скільки балів уже є і скільки ще можна набрати до сесії."""


@mcp.prompt(name="do_lab", title="🧪 Зробити роботу")
def p_lab(subject: str, work: str = "") -> str:
    """Підготувати роботу: курс на диск, умова, минула здача, план."""
    which = f"«{work}»" if work else "найближчу нездану роботу (за todo)"
    return f"""Предмет «{subject}», робота: {which}.
1. Знайди course_id (my_semester) і виклич sync_course(course_id).
2. Прочитай README.md курсу, умову роботи (<робота>/пнс/<завдання>.md і текст файлів поруч),
   мою минулу здачу (<попередня робота>/пнс/здано/) і відгук викладача.
3. Познач варіант, вимоги до оформлення й що саме здавати, термін і чи ще приймають.
4. Склади план роботи й почни її в <робота>/моє/. Кроки, які можу зробити лише я (запустити
   програму, зняти скриншоти), перелічи окремо.
Не здавай нічого без мого «так»."""


@mcp.prompt(name="my_points", title="🧮 Мої бали")
def p_points(subject: str) -> str:
    """Скільки балів є, звідки, скільки ще можна набрати."""
    return (f"Предмет «{subject}». Знайди course_id через my_semester, виклич points(course_id) і "
            "покажи summary як є. Потім одним-двома реченнями: що здати першим, щоб набрати найбільше.")


@mcp.prompt(name="exam_prep", title="🎯 До заліку чи екзамену")
def p_exam(subject: str) -> str:
    """Скільки балів є, скільки ще можна набрати і що для цього зробити."""
    return f"""Предмет «{subject}».
my_semester — поточні бали й форма контролю; tech_card — скільки дає кожен контрольний захід і
екзамен/залік; course_grades — що вже оцінено. Порахуй: скільки ще можна набрати до сесії, чи
вистачає на допуск і на бажану оцінку (60 — мінімум, 74 — C, 82 — B, 90 — A), які роботи дадуть
найбільше балів за найменше часу. Бали з кабінету — «станом на» дату, скажи її."""


def p_quiz(subject: str, quiz: str = "") -> str:
    """Тест у ПНС: підготувати матеріали теми, пройти, перевірити з тобою й відправити."""
    which = f"«{quiz}»" if quiz else "найближчий незданий тест (за todo)"
    return f"""Предмет «{subject}», тест: {which}. Дій за скілом pns-quiz, якщо він є.
1. Знайди course_id (my_semester) і cmid тесту; quiz_start(cmid) без confirm — покажи мені warnings.
2. ДО старту прочитай матеріали теми (лекції тієї ж теми) і архів минулих спроб (quiz_history).
3. Спитай мене одним повідомленням: інструментами чи кліками в браузері і чи починати. Без мого
   «так» не починай.
4. Перше питання — окремо, я перевіряю; потім перевір, чи можна повернутись назад.
5. Кожна відповідь — з впевненістю й джерелом. Де не знаєш — скажи прямо і яке припущення робиш.
6. Перед відправкою — таблиця відповідей і чекай моє «відправляй».
7. Після — оцінка й таблиця: питання · відповідь · звідки · сумнів."""


if QUIZ_ON:
    mcp.prompt(name="take_quiz", title="📝 Пройти тест")(p_quiz)


# Опис параметра account — у кінець опису кожного читаючого інструмента, що його приймає
# (лише коли акаунтів кілька: з одним це ~4,5 тис. символів шуму в кожному запиті)
for _tool in mcp._tool_manager.list_tools() if len(_ACCOUNTS) > 1 else []:
    if "account" in _tool.parameters.get("properties", {}) and "рівно один акаунт" not in _tool.description:
        _tool.description = _tool.description.rstrip() + "\n" + ACCOUNT_DOC


def main() -> None:
    # Windows: у Claude Desktop stderr — це pipe у кодуванні cp1252, і перше ж повідомлення
    # кирилицею (попередження про алиас, лог) роняло сервер ще до старту.
    for stream in (sys.stderr, sys.stdout):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    version_mod.start_check()
    mcp.run()


if __name__ == "__main__":
    main()
