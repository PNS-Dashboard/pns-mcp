"""«Що мені здати? Чи є борги?» — одна відповідь, яку можна показати людині як є.

Джерела:
- календар ПНС (action-події): Moodle сам знає, що робота ще чекає дії, і прибирає
  подію після здачі. Вікно — від початку семестру, тож роботи минулих потоків у
  переюзаних курсах сюди не потрапляють;
- mod_assign_get_assignments: cutoffdate, тобто чи ще приймають прострочене;
- індивідуальний план кабінету: академборги минулих семестрів (менше 60 балів).

Роботи без терміну в календарі немає — про це чесно пише summary.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

KYIV = ZoneInfo("Europe/Kyiv")
URGENT_DAYS = 7
PASS = 60

_WEEKDAY = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]
_SUFFIX = re.compile(r"\s+(завершується|закривається|термін здачі|is due|closes|due)\s*$", re.I)


def semester_start(now: datetime) -> datetime:
    """Осінній семестр — з 1 вересня, весняний — з 1 лютого (за Києвом)."""
    now = now.astimezone(KYIV)
    if now.month >= 9:
        return datetime(now.year, 9, 1, tzinfo=KYIV)
    if now.month == 1:
        return datetime(now.year - 1, 9, 1, tzinfo=KYIV)
    return datetime(now.year, 2, 1, tzinfo=KYIV)


def current_semester(semesters: list[dict], now: datetime) -> dict | None:
    """Семестр плану, що йде зараз: підпис із поточним н.р. («(2026-27 н.р.)») і парність
    (осінь — непарний, весна — парний). None — кабінет його ще не опублікував.

    Брати просто найновіший не можна: перевірка 128 акаунтів (19.11.2026) знайшла 18, у яких
    кабінет ще не виклав поточний семестр, — тоді «поточними» ставали предмети минулого, а
    нові (вибіркові тощо) зникали, і агент казав «з цього предмета нічого немає»."""
    now = now.astimezone(KYIV)
    ay = now.year if now.month >= 9 else now.year - 1
    label = f"{ay}-{str(ay + 1)[2:]}"
    spring = 2 <= now.month <= 8
    for sem in semesters:
        n = sem.get("n")
        if label in (sem.get("semester") or "") and (not isinstance(n, int) or (n % 2 == 0) == spring):
            return sem
    return None


def _days(n: int) -> str:
    n = abs(n)
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} день"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return f"{n} дні"
    return f"{n} днів"


def human_due(due: datetime, now: datetime) -> str:
    """«пт 21.11 о 23:59, через 2 дні». Ніч до 6 ранку — ще й «(ніч з 20-го на 21-ше)»,
    щоб термін «21.11, 01:00» не здавався цілим днем 21-го."""
    d, n = due.astimezone(KYIV), now.astimezone(KYIV)
    text = f"{_WEEKDAY[d.weekday()]} {d:%d.%m} о {d:%H:%M}"
    if d.hour < 6:
        prev = d - timedelta(days=1)
        text += f" (ніч з {prev.day} на {d.day})"
    delta = (d.date() - n.date()).days
    if delta == 0:
        rel = "сьогодні" if d > n else "сьогодні, вже минуло"
    elif delta == 1:
        rel = "завтра"
    elif delta > 1:
        rel = f"через {_days(delta)}"
    else:
        rel = f"{_days(delta)} тому"
    return f"{text}, {rel}"


def clean_name(name: str) -> str:
    return re.sub(r"\s+", " ", _SUFFIX.sub("", name)).strip()


_YEAR = 365 * 86400


def no_due_candidates(assignments: list[dict], current_courses: set[int], now: datetime) -> list[dict]:
    """Завдання без терміну з предметів поточного семестру — ті, що «губляться».

    Календар ПНС їх не знає, тож todo їх не бачив. Курси переюзаються, і в них лежать
    завдання давніх потоків без терміну (Writing 1 з 2021-го), тому відкидаємо ті, що не
    чіпали понад рік до початку семестру і не відкривались для здачі в ньому.
    ponytail: евристика за датами; точніше — лише за умовою кожного завдання."""
    start = semester_start(now).timestamp()
    out = []
    for a in assignments:
        if a.get("duedate") or a.get("nosubmissions") or a.get("course") not in current_courses:
            continue
        stale = (a.get("timemodified") or 0) < start - _YEAR and (a.get("allowsubmissionsfromdate") or 0) < start
        if not stale:
            out.append(a)
    return out


def build(events: list[dict], cutoffs: dict[int, int], plan: dict | None, now: datetime,
          no_due: list[dict] | None = None) -> dict:
    """events: {course, name, due: datetime, module, instance, url, actionable, eventtype}.
    cutoffs: assign instance → cutoffdate (unix, 0 — немає). plan — з personal_plan або None.
    no_due: незданi завдання без терміну {course, work, url}."""
    start = semester_start(now)
    urgent, later, late, closed = [], [], [], []
    for e in sorted(events, key=lambda e: e["due"]):
        if not e["actionable"] or e["due"] < start or e.get("eventtype") == "open":
            continue
        row = {"course": e["course"], "work": clean_name(e["name"]), "kind": e["module"],
               "due": e["due"].astimezone(KYIV).isoformat(timespec="minutes"),
               "when": human_due(e["due"], now), "url": e["url"]}
        if e["due"] >= now:
            (urgent if e["due"] - now <= timedelta(days=URGENT_DAYS) else later).append(row)
            continue
        cutoff = cutoffs.get(e["instance"], 0) if e["module"] == "assign" else 0
        if cutoff and cutoff < now.timestamp():
            closed.append(row)
        else:
            if cutoff:
                row["accepted_until"] = human_due(datetime.fromtimestamp(cutoff, KYIV), now)
            late.append(row)

    debts = []
    sems = (plan or {}).get("semesters", [])
    cur = current_semester(sems, now)
    for sem in (x for x in sems if x is not cur):          # у поточному бали ще набираються
        for c in sem.get("courses", []):
            if c.get("grade") is not None and c["grade"] < PASS:
                debts.append({"semester": sem["semester"], "course": c["name"], "grade": c["grade_raw"],
                              "kind": {"exam": "екзамен", "zalik": "залік"}.get(c.get("kind"), "")})

    no_due = no_due or []
    text = summary(urgent, later, late, closed, debts, plan is not None, no_due)
    # «коли» словами вже є в summary — у списках лишаємо лише те, що треба для наступних дій
    for r in urgent + later + late + closed:
        r.pop("when"), r.pop("accepted_until", None)
    return {"summary": text, "urgent": urgent, "later": later, "late_accepting": late,
            "late_closed": closed, "no_due_date": no_due, "academic_debts": debts,
            "plan_checked": plan is not None}


def _line(r: dict) -> str:
    kind = " (тест)" if r["kind"] == "quiz" else ""
    return f"- **{r['course']}** — {r['work']}{kind}: {r['when']}"


def summary(urgent, later, late, closed, debts, plan_checked: bool, no_due: list[dict] | None = None) -> str:
    out = []
    if late:
        out += ["### ⚠️ Борги цього семестру (ще приймають)"]
        out += [_line(r) + (f"; приймають до {r['accepted_until']}" if r.get("accepted_until") else
                            "; жорсткого терміну немає, здай якнайшвидше") for r in late]
        out.append("")
    if urgent:
        out += [f"### 🔥 Здати найближчими {URGENT_DAYS} днями"] + [_line(r) for r in urgent] + [""]
    if later:
        out += ["### 📅 Далі в семестрі"] + [_line(r) for r in later] + [""]
    if closed:
        out += ["### ⛔ Термін вийшов, ПНС уже не приймає",
                *[_line(r) for r in closed],
                "Спитай викладача про перездачу або пошукай у курсі завдання для прострочених.", ""]
    if no_due:
        out += ["### ❓ Не здано, а термін викладач не вказав",
                *[f"- **{r['course']}** — {r['work']}" for r in no_due],
                "Орієнтир — тиждень за тех. картою (tech_card) або спитай викладача, до коли.", ""]
    if debts:
        out += ["### 🎓 Академборги минулих семестрів",
                *[f"- **{d['course']}** ({d['kind']}, {d['semester']}): {d['grade']}" for d in debts], ""]
    elif plan_checked:
        out += ["🎓 Академборгів з минулих семестрів немає.", ""]
    if not (late or urgent or later or closed or no_due):
        out.insert(0, "✅ Зараз нічого здавати не треба: усе здано.\n")
    return "\n".join(out).strip()
