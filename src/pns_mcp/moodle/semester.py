"""«Паспорт студента» на семестр і тех. карти курсів.

Предмети, форма контролю (екзамен/залік), поточні бали й викладач — з індивідуального
плану кабінету ХНЕУ. Курси й роботи — з ПНС. Назви в двох системах пишуть по-різному
(у кабінеті буває «забезбечення» з помилкою), тож зіставляємо за схожістю слів.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from pns_mcp.moodle import todo as todo_mod

_CARD = re.compile(r"тех\w*\s*карт|технологічн\w*\s+карт")
_CONTROL = {"exam": "екзамен", "zalik": "залік"}


def _stems(name: str) -> set[str]:
    words = re.findall(r"[a-zа-яіїєґ']+", name.lower().replace("`", "'"))
    return {w[:5] for w in words if len(w) >= 3 and w not in ("для", "спец", "and", "the")}


def similarity(a: str, b: str) -> float:
    sa, sb = _stems(a), _stems(b)
    return len(sa & sb) / min(len(sa), len(sb)) if sa and sb else 0.0


def match_course(plan_name: str, courses: dict[int, str]) -> int | None:
    """id курсу ПНС для предмета з плану, або None (нема впевненого збігу)."""
    best = max(courses.items(), key=lambda kv: similarity(plan_name, kv[1]), default=None)
    return best[0] if best and similarity(plan_name, best[1]) >= 0.6 else None


def is_card(name: str) -> bool:
    return bool(_CARD.search(re.sub(r"[_\-.]+", " ", name.lower())))


def find_card(sections: list[dict]) -> dict | None:
    """Файл тех. карти у вмісті курсу (core_course_get_contents) → {name, url, module}."""
    for sec in sections:
        for m in sec.get("modules", []):
            files = [c for c in m.get("contents", []) or [] if c.get("type") == "file"]
            for f in files:
                if is_card(f.get("filename", "")) or (is_card(m.get("name", "")) and len(files) == 1):
                    return {"name": f["filename"], "url": f["fileurl"], "module": m.get("name", "")}
    return None


GUIDE = ("Тех. карта — путівник по предмету: які роботи, скільки балів за кожну і в який "
         "навчальний тиждень. Викладачі нерідко зсувають терміни, тож дата в ПНС (todo, deadlines) "
         "важливіша за тиждень у карті. Карту використовуй для прогнозу і закономірностей: що "
         "наступне, скільки ще можна набрати, коли приблизно контрольна. Кажи прямо: «за тех. "
         "картою — тиждень N (дати), у ПНС термін — …».")


def study_weeks(now: datetime, current_week: int | None, count: int = 18) -> dict:
    """Поточний навчальний тиждень і дати кожного тижня (пн–нд).

    current_week — з розкладу кабінету (найточніше); без нього рахуємо від понеділка
    тижня, де почався семестр."""
    today = now.astimezone(todo_mod.KYIV).date()
    monday = today - timedelta(days=today.weekday())
    if current_week:
        week1 = monday - timedelta(weeks=current_week - 1)
    else:
        start = todo_mod.semester_start(now).date()
        week1 = start - timedelta(days=start.weekday())
        current_week = (monday - week1).days // 7 + 1
    span = lambda n: (week1 + timedelta(weeks=n - 1), week1 + timedelta(weeks=n - 1, days=6))
    fmt = lambda d: f"{d:%d.%m}"
    return {"current_week": current_week,
            "weeks": {n: f"{fmt(span(n)[0])}–{fmt(span(n)[1])}" for n in range(1, count + 1)}}


def build(plan: dict, courses: dict[int, str], events: list[dict], cards: dict[int, str | None],
          now: datetime) -> dict:
    """plan — personal_plan; courses — id → назва в ПНС; events — як для todo.build;
    cards — course_id → ім'я файлу тех. карти чи None."""
    sem = todo_mod.current_semester(plan.get("semesters") or [], now)
    start = todo_mod.semester_start(now)
    open_ev = [e for e in events if e["actionable"] and e["due"] >= start and e.get("eventtype") != "open"]
    subjects = []
    # кабінет ще не виклав поточний семестр — предмети беремо з курсів ПНС (без балів і контролю)
    rows = sem["courses"] if sem else [{"name": name, "_cid": cid} for cid, name in courses.items()]
    for c in rows:
        cid = c["_cid"] if "_cid" in c else match_course(c["name"], courses)
        mine = sorted((e for e in open_ev if e["course_id"] == cid), key=lambda e: e["due"]) if cid else []
        future = [e for e in mine if e["due"] >= now]
        subjects.append({
            "name": c["name"], "control": _CONTROL.get(c.get("kind"), c.get("kind") or ""),
            "points": c.get("grade"), "points_as_of": re.sub(r"^Станом на\s*", "", c.get("date") or ""),
            "teacher": c.get("teacher") or "", "credits": c.get("credits") or "",
            "course_id": cid, "to_submit": len(mine), "overdue": len(mine) - len(future),
            "next_due": f"{todo_mod.clean_name(future[0]['name'])}: {todo_mod.human_due(future[0]['due'], now)}"
                        if future else "",
            "tech_card": cards.get(cid) if cid else None,
        })
    label = sem.get("semester", "") if sem else ""
    text = summary(plan.get("group", ""), label, subjects)
    if not sem:
        text = ("⚠️ Кабінет ХНЕУ ще не опублікував поточний семестр, тож предмети взято з курсів ПНС: "
                "форми контролю й балів поки немає. Курси минулих семестрів тут теж можуть бути.\n\n" + text)
    return {"group": plan.get("group", ""), "semester": label, "plan_published": bool(sem),
            "subjects": subjects, "summary": text}


def points(n: float) -> str:
    if n != int(n):
        return f"{n:g} бала"
    n = int(n)
    if n % 10 == 1 and n % 100 != 11:
        return f"{n} бал"
    if n % 10 in (2, 3, 4) and n % 100 not in (12, 13, 14):
        return f"{n} бали"
    return f"{n} балів"


def summary(group: str, semester: str, subjects: list[dict]) -> str:
    out = [f"### 📚 {semester or 'Поточний семестр'}" + (f", група {group}" if group else ""), ""]
    exams = sum(s["control"] == "екзамен" for s in subjects)
    out.append(f"{len(subjects)} предметів: {exams} з екзаменом, {len(subjects) - exams} із заліком.")
    out.append("")
    for s in subjects:
        bits = [s["control"] or "контроль не вказано"]
        if s["points"] is not None:
            bits.append(points(s["points"]) + (f" (на {s['points_as_of']})" if s["points_as_of"] else ""))
        if s["teacher"]:
            bits.append(s["teacher"])
        out.append(f"- **{s['name']}** — " + " · ".join(bits))
        if s["course_id"] is None:
            out.append("  - курс у ПНС не знайдено")
            continue
        if s["to_submit"]:
            work = f"  - здати: {s['to_submit']}"
            if s["overdue"]:
                work += f" (⚠️ прострочено {s['overdue']})"
            if s["next_due"]:
                work += f"; найближче — {s['next_due']}"
            out.append(work)
        else:
            out.append("  - усе з термінами здано ✅")
        out.append("  - тех. карта: " + (f"є ({s['tech_card']})" if s["tech_card"] else "у курсі не знайдено"))
    out += ["", "_Бали — з кабінету ХНЕУ, оновлюються не щодня. Детально: що здати — todo, "
            "бали за роботи й правила — tech_card, розклад — schedule._"]
    return "\n".join(out)


# ── «на курсі нічого немає» ───────────────────────────────────────────────────

def candidates(subject: str, courses: dict[int, tuple[str, bool]], limit: int = 5) -> list[dict]:
    """Курси, схожі на назву предмета, — разом із прихованими (саме там часто «зник» курс)."""
    scored = sorted(((similarity(subject, name), cid, name, hidden) for cid, (name, hidden) in courses.items()),
                    reverse=True)
    return [{"course_id": cid, "name": name, "hidden": hidden, "match": round(sc, 2)}
            for sc, cid, name, hidden in scored[:limit] if sc >= 0.4]


def diagnose(sections: list[dict], hidden: bool, html_to_text) -> dict:
    """Чому курс виглядає порожнім: що в ньому є, що закрито і чим саме."""
    total = visible = 0
    reasons: dict[str, int] = {}
    for sec in sections:
        for m in sec.get("modules", []):
            total += 1
            if m.get("uservisible", True):
                visible += 1
            elif m.get("availabilityinfo"):
                why = html_to_text(m["availabilityinfo"])[:160]
                reasons[why] = reasons.get(why, 0) + 1
    sec_closed = [html_to_text(s.get("availabilityinfo", ""))[:160] for s in sections
                  if not s.get("uservisible", True) and s.get("availabilityinfo")]
    verdict = []
    if hidden:
        verdict.append("Курс у ПНС позначений як прихований для тебе — викладач закрив його або курс архівний.")
    if total == 0:
        verdict.append("У курсі взагалі немає матеріалів — викладач ще нічого не виклав.")
    elif visible == 0:
        verdict.append("Матеріали є, але всі закриті для тебе умовами доступу (див. restricted).")
    elif visible < total:
        verdict.append(f"Тобі доступно {visible} з {total} елементів; решта закрита умовами "
                       "(часто — для іншої групи чи до дати).")
    else:
        verdict.append(f"Усі {total} елементів курсу доступні — якщо агент «нічого не бачить», "
                       "це його помилка: попроси course_overview з цим course_id.")
    if any("групи" in r or "групування" in r for r in reasons):
        verdict.append("Частина закрита за групою: це матеріали іншої групи, тобі вони й не мають бути видні.")
    return {"sections": len(sections), "items_total": total, "items_visible": visible,
            "restricted": [{"why": w, "items": n} for w, n in sorted(reasons.items(), key=lambda x: -x[1])][:8],
            "closed_sections": sec_closed[:5], "verdict": verdict}
