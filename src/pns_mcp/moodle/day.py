"""«Мій день»: сьогоднішні пари і що до кожної з них горить.

Розклад — з кабінету, роботи — з того самого, що й todo (терміни, борги, без терміну).
Пару з роботою зіставляємо за назвою предмета (semester.similarity), бо розклад і ПНС
пишуть назви по-різному.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from pns_mcp.moodle import semester, todo

_WEEKDAY = ["понеділок", "вівторок", "середу", "четвер", "п'ятницю", "суботу", "неділю"]


def _end(day: str, time: str) -> datetime:
    """'2026-11-19', '13:55–15:30' → кінець пари за Києвом."""
    end = time.replace("—", "–").split("–")[-1].strip()
    return datetime.fromisoformat(f"{day}T{end}").replace(tzinfo=todo.KYIV)


def _works_for(subject: str, rows: list[tuple[str, dict]], now: datetime) -> list[str]:
    out = []
    for mark, r in rows:
        if semester.similarity(subject, r["course"]) < 0.6:
            continue
        when = todo.human_due(datetime.fromisoformat(r["due"]), now) if r.get("due") else ""
        out.append(f"  - {mark} {r['work']}" + (f": {when}" if when else ""))
    return out


def build(schedule: dict, todo_result: dict, now: datetime) -> dict:
    now = now.astimezone(todo.KYIV)
    today = now.date().isoformat()
    days = [d for d in schedule.get("days", []) if d.get("lessons")]
    rows = ([("⚠️ прострочено, ще приймають —", r) for r in todo_result.get("late_accepting", [])]
            + [("🔥", r) for r in todo_result.get("urgent", [])]
            + [("❓ без терміну —", r) for r in todo_result.get("no_due_date", [])])

    target, note = None, ""
    for d in days:
        if d["date"] == today and any(_end(d["date"], ls["time"]) > now for ls in d["lessons"]):
            target = d
            break
    if target is None:
        later = [d for d in days if d["date"] > today]
        note = "Сьогодні пар більше немає." if any(d["date"] == today for d in days) else "Сьогодні пар немає."
        target = later[0] if later else None

    out = []
    if target is None:
        out.append(f"### 📅 {note} До кінця тижня — теж.")
    else:
        d = datetime.fromisoformat(target["date"]).date()
        title = "Сьогодні" if target["date"] == today else (
            "Завтра" if d == now.date() + timedelta(days=1) else f"У {_WEEKDAY[d.weekday()]} {d:%d.%m}")
        if note:
            out.append(note)
        n = len(target["lessons"])
        word = "пара" if n % 10 == 1 and n % 100 != 11 else "пари" if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14) else "пар"
        out.append(f"### 📅 {title}: {n} {word}")
        shown: set[str] = set()
        for ls in target["lessons"]:
            done = target["date"] == today and _end(target["date"], ls["time"]) <= now
            bits = ", ".join(x for x in (ls.get("type"), ls.get("teacher")) if x)
            out.append(f"- {'~~' if done else ''}**{ls['pair']} пара, {ls['time']}** — {ls['subject']}"
                       f"{'~~' if done else ''}" + (f" ({bits})" if bits else ""))
            if ls["subject"] not in shown:            # дві пари поспіль — роботи лише під першою
                shown.add(ls["subject"])
                out += _works_for(ls["subject"], rows, now)

    due_today = [r for r in todo_result.get("urgent", []) if r.get("due", "")[:10] == today]
    if due_today:
        out += ["", "### ⏰ Сьогодні термін"] + [f"- **{r['course']}** — {r['work']}" for r in due_today]
    total = sum(len(todo_result.get(k, [])) for k in ("late_accepting", "urgent", "no_due_date"))
    if total:
        out += ["", f"_Усього чекає здачі: {total}. Повний список — «Що здати й борги» (todo)._"]
    return {"summary": "\n".join(out).strip(), "day": target["date"] if target else None}
