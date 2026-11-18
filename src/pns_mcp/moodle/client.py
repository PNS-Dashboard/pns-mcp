"""Клиент к внутреннему AJAX Moodle (/lib/ajax/service.php).

Работают только ajax-enabled методы (см. заметку pns-moodle-ajax-limitations):
  - core_course_get_enrolled_courses_by_timeline_classification — ВСІ зараховані курси
    (основне джерело; recent_courses віддає лише нещодавно відкриті → курс, який студент
    давно не заходив, не підтягувався зовсім)
  - core_course_get_recent_courses — фолбек, якщо метод вище не ajax-enabled
  - core_calendar_get_action_events_by_timesort — дедлайни (limitnum ≤ 50)
Оценки через AJAX недоступны → парсятся из HTML (см. grades.py).
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from pns_mcp.moodle.auth import MoodleSession


# Скільки днів уперед тягнемо з календаря. Дедлайни живуть у межах пари місяців;
# усе далі — майже завжди хвіст повторюваних онлайн-зустрічей, який лише з'їдає квоту.
CALENDAR_DAYS_AHEAD = max(7, min(180, int(os.environ.get("CALENDAR_DAYS_AHEAD", "60"))))


class AjaxError(RuntimeError):
    pass


def _call(sess: MoodleSession, methodname: str, args: dict[str, Any]) -> Any:
    payload = [{"index": 0, "methodname": methodname, "args": args}]
    resp = sess.client.post(
        "/lib/ajax/service.php",
        params={"sesskey": sess.sesskey, "info": methodname},
        json=payload,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data or not isinstance(data, list):
        raise AjaxError(f"{methodname}: несподівана відповідь {data!r}")
    item = data[0]
    if item.get("error"):
        raise AjaxError(f"{methodname}: {item.get('exception', {}).get('message', item)}")
    return item["data"]


@dataclass
class Course:
    id: int
    fullname: str
    shortname: str
    category: str          # "І семестр" / "ІІ семестр" / "Денна форма" ...
    startdate: datetime | None
    hidden: bool

    @property
    def is_archived(self) -> bool:
        return self.hidden


@dataclass
class Deadline:
    course_id: int
    name: str
    due: datetime          # кінець (timestart + timeduration) або момент події
    modulename: str        # "assign" / "quiz"
    eventtype: str         # "due" / "open" / "close"
    instance: int
    event_id: int = 0                 # стабільний id календарної події (ключ діфу)
    starts: datetime | None = None   # початок (timestart), якщо є інтервал
    url: str = ""                     # пряме посилання на подію в ПНС
    actionable: bool = True           # False = дію вже виконано (Moodle сама це знає —
                                       # напр. "Здати роботу" стає non-actionable після здачі)


_MODULE_SPLIT = re.compile(r'id="module-(\d+)"')
_GROUP_RESTRICTED = re.compile(r'availabilityinfo[^>]*>.{0,300}?(?:групи|групування)', re.S)


def group_restricted_modules(html: str) -> set[int]:
    """id модулів курсу, недоступних студенту через обмеження за групою.

    Календар Moodle віддає таку подію (тест для іншої спеціальності на спільному курсі) з
    actionable=False — так само, як і здану роботу; відрізнити можна лише за HTML курсу:
    там у модуля є «Обмежений · Доступно якщо: Ви належите до групи …». Обмеження за
    датою («Доступно з …») сюди не потрапляє — такий дедлайн студенту ще актуальний."""
    parts = _MODULE_SPLIT.split(html)   # [до, id1, тіло1, id2, тіло2, ...]
    return {int(parts[i]) for i in range(1, len(parts) - 1, 2)
            if _GROUP_RESTRICTED.search(parts[i + 1])}


def get_group_restricted_modules(sess: MoodleSession, course_id: int) -> set[int]:
    """Не вдалось отримати сторінку → порожня множина (нічого не ховаємо)."""
    try:
        r = sess.client.get("/course/view.php", params={"id": course_id})
        r.raise_for_status()
        return group_restricted_modules(r.text)
    except Exception:  # noqa: BLE001 — не вдалось → нічого не ховаємо (краще зайвий, ніж втрачений дедлайн)
        return set()


def get_recent_courses(sess: MoodleSession) -> list[Course]:
    raw = _call(sess, "core_course_get_recent_courses",
                {"userid": sess.userid, "limit": 0, "offset": 0})
    out: list[Course] = []
    for c in raw:
        sd = c.get("startdate")
        out.append(Course(
            id=c["id"],
            fullname=c.get("fullname", ""),
            shortname=c.get("shortname", ""),
            category=c.get("coursecategory", ""),
            startdate=datetime.fromtimestamp(sd, tz=timezone.utc) if sd else None,
            hidden=bool(c.get("hidden", False)),
        ))
    return out


def _map_course(c: dict[str, Any]) -> Course:
    sd = c.get("startdate")
    return Course(
        id=c["id"],
        fullname=c.get("fullname", ""),
        shortname=c.get("shortname", ""),
        category=c.get("coursecategory", ""),
        startdate=datetime.fromtimestamp(sd, tz=timezone.utc) if sd else None,
        hidden=bool(c.get("hidden", False)),
    )


def get_enrolled_courses(sess: MoodleSession) -> list[Course]:
    """УСІ зараховані курси через timeline-класифікацію (метод блоку «Мої курси» на
    дашборді Moodle). На відміну від recent_courses, повертає й ті курси, які студент
    ще жодного разу не відкривав — саме через них курс «зникав» із дашборду."""
    raw = _call(sess, "core_course_get_enrolled_courses_by_timeline_classification",
                {"classification": "all", "limit": 0, "offset": 0, "sort": "fullname"})
    courses = raw.get("courses", []) if isinstance(raw, dict) else (raw or [])
    return [_map_course(c) for c in courses]


def get_all_courses(sess: MoodleSession) -> list[Course]:
    """Надійний список курсів: обʼєднання enrolled (усі) + recent, за id.

    enrolled — авторитетне й повне джерело. recent лишається як фолбек: якщо
    timeline-метод на цьому ПНС не ajax-enabled (кине AjaxError), поведінка не
    гіршає — працюємо як раніше. Помилку прокидаємо лише коли ОБИДВА джерела впали.
    """
    enrolled: list[Course] = []
    recent: list[Course] = []
    err: Exception | None = None
    try:
        enrolled = get_enrolled_courses(sess)
    except Exception as e:  # noqa: BLE001 — метод може бути не ajax-enabled
        err = e
    try:
        recent = get_recent_courses(sess)
    except Exception as e:  # noqa: BLE001
        err = err or e
    if not enrolled and not recent and err is not None:
        raise err
    by_id: dict[int, Course] = {c.id: c for c in recent}
    for c in enrolled:      # enrolled повніше/авторитетніше — перезаписує recent
        by_id[c.id] = c
    return list(by_id.values())


def get_deadlines(sess: MoodleSession, limit: int = 50,
                  days_ahead: int = CALENDAR_DAYS_AHEAD, days_back: int = 0) -> list[Deadline]:
    """Події календаря у вікні [зараз - days_back; зараз + days_ahead].

    days_back > 0 — ще й прострочене: action-подія лишається в календарі, доки дію не
    виконано, тож незданий минулий дедлайн теж приходить. Moodle віддає ≤50 за раз,
    тому гортаємо сторінками через aftereventid, а не обрізаємо мовчки.

    ВЕРХНЯ МЕЖА обов'язкова. Без неї Moodle віддавав перші 50 подій «від сьогодні і
    далі» — а якщо викладач завів повторюваний Zoom (щотижня на рік уперед), уся
    квота йшла на нього: у відповіді було 50 zoom-подій аж до серпня наступного року
    і НУЛЬ справжніх дедлайнів. Заразом len(items) завжди дорівнював ліміту, тож
    ghost-purge (див. _sync_schedule) не вмикався ніколи й привиди накопичувались.
    """
    now_dt = datetime.now(tz=timezone.utc)
    frm = int((now_dt - timedelta(days=days_back)).timestamp())
    to = int((now_dt + timedelta(days=days_ahead)).timestamp())
    page = min(limit, 50)
    events: list[dict] = []
    after = 0
    for _ in range(20):   # запобіжник: 20 × 50 подій — більше, ніж буває за пів року
        args = {"timesortfrom": frm, "timesortto": to, "limitnum": page}
        if after:
            args["aftereventid"] = after
        raw = _call(sess, "core_calendar_get_action_events_by_timesort", args)
        batch = raw.get("events", []) if isinstance(raw, dict) else raw
        events += batch
        if len(batch) < page:
            break
        after = batch[-1]["id"]
    out: list[Deadline] = []
    for e in events:
        ts = e.get("timesort")
        if not ts:
            continue
        start_ts = e.get("timestart") or ts
        dur = e.get("timeduration") or 0
        end_ts = start_ts + dur if dur else ts
        starts = datetime.fromtimestamp(start_ts, tz=timezone.utc) if dur else None
        out.append(Deadline(
            course_id=e.get("course", {}).get("id", 0) if isinstance(e.get("course"), dict) else e.get("courseid", 0),
            name=e.get("name", ""),
            due=datetime.fromtimestamp(end_ts, tz=timezone.utc),
            modulename=e.get("modulename", ""),
            eventtype=e.get("eventtype", ""),
            instance=e.get("instance", 0),
            event_id=e.get("id", 0) or 0,
            starts=starts,
            url=(e.get("url") or "").replace("&amp;", "&"),
            actionable=bool((e.get("action") or {}).get("actionable", True)),
        ))
    return out
