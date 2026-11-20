"""«Чому в мене стільки балів»: журнал оцінок ПНС + тех. карта.

Журнал знає кожну роботу з максимумом («0–10») і статусом. Тех. карта знає, що буде ще:
контрольні, екзамен — у журналі їх часто ще немає. Разом: що вже враховано, що здано й
чекає оцінки, що не здано і скільки дає, чого ще немає в журналі і скільки можна набрати.
"""
from __future__ import annotations

import re

_NUM = re.compile(r"^\d+(?:[.,]\d+)?$")
# вид роботи за назвою — щоб зіставити рядок тех. карти з роботами журналу
_KINDS = [("lab", re.compile(r"лаб|lab|(?<![а-яіїєґa-z])лр(?![а-яіїєґa-z])", re.I)), ("control", re.compile(r"контрольн|модульн", re.I)),
          ("exam", re.compile(r"екзамен|іспит|залік|exam", re.I)), ("test", re.compile(r"тест|quiz", re.I)),
          ("practice", re.compile(r"практ|семінар|самостійн|д\.?з\.|домашн", re.I)),
          ("attendance", re.compile(r"відвідув|присутн", re.I)), ("poll", re.compile(r"опитув", re.I))]
_SKIP_ROW = re.compile(r"^(всього|накопичення|разом|кількість|контрольні заходи|\d)", re.I)
_CATEGORY = re.compile(r"^(поточний контроль|підсумковий контроль)$", re.I)


def kind_of(name: str) -> str:
    return next((k for k, rx in _KINDS if rx.search(name)), "other")


def max_of(range_raw: str) -> float | None:
    nums = re.findall(r"\d+(?:[.,]\d+)?", range_raw or "")
    return float(nums[-1].replace(",", ".")) if nums else None


def parse_card(text: str) -> list[dict]:
    """Розділ «НАКОПИЧУВАННЯ БАЛІВ» тех. карти (xlsx-текст: клітинки через « | »).

    Рядок «Лабораторні завдання | 5 | 5 | 10 | 10 | 50» → {name, total: 50, items: [5,5,10,10]}.
    Порожні клітинки xlsx_text пропускає, тож тижні губляться, але порядок робіт лишається.
    Не знайшли розділ (pdf, інша верстка) — порожньо, і про це скаже summary."""
    lines = text.splitlines()
    start = next((i for i, ln in enumerate(lines) if "НАКОПИЧУВАННЯ БАЛ" in ln.upper()), None)
    # лише таблиця xlsx (клітинки через « | »): текст pdf рве рядки, і розбір дає сміття
    if start is None or not any(" | " in ln for ln in lines[start + 1:start + 6]):
        return []
    acts, pending_name, pending_nums = [], "", []

    def add(name: str, nums: list[float]) -> None:
        acts.append({"name": name, "kind": kind_of(name), "total": nums[-1],
                     "items": nums[:-1] if len(nums) > 1 else [nums[-1]]})

    for ln in lines[start + 1:]:
        if (re.match(r"^\s*(всього|накопичення)", ln, re.I) and acts) or ln.startswith("## "):
            break
        if sum(a["total"] for a in acts) >= 100:    # далі лише підсумкові рядки, часто без підпису
            break
        if " | " not in ln and not acts and not pending_name:
            pending_name = ln.strip()
            continue
        cells = [c.strip() for c in ln.split("|") if c.strip()]
        names = [c for c in cells if not _NUM.match(c) and not _CATEGORY.match(c)]
        nums = [float(c.replace(",", ".")) for c in cells if _NUM.match(c)]
        if not nums:
            if names and pending_nums:              # «Підсумковий контроль | 40», а «Екзамен» рядком нижче
                add(" ".join(names), pending_nums)
                pending_nums = []
            else:
                pending_name = " ".join(names) or pending_name   # «Екзамен» буває рядком вище за бали
            continue
        name = " ".join(names) or pending_name
        if nums[-1] <= 0 or nums[-1] > 100:
            continue
        if not name:
            pending_nums = nums if _CATEGORY.match(cells[0]) else []
            continue
        if _SKIP_ROW.match(name):
            continue
        add(name, nums)
        pending_name = ""
    return acts


def _fmt(n: float) -> str:
    return f"{n:g}"


_NOT_WORK = re.compile(r"перескладан|відпрацюван|вхідне тестуванн", re.I)


def build(course: str, items: list[dict], total_raw: float | None, card: list[dict],
          control: str = "", points_as_of: str = "", stale: set[str] | None = None) -> dict:
    """items — рядки журналу (name, grade, range_raw, status, is_agg, url). stale — url робіт
    минулих потоків (курси переюзаються): їх не рахуємо в «можна ще взяти»."""
    stale = stale or set()
    rows = [i for i in items if not i.get("is_agg") and not i.get("is_header")]
    skipped = [i for i in rows if i.get("grade") is None and (
        (i.get("url") or "") in stale or _NOT_WORK.search(i["name"]) or not max_of(i.get("range_raw", "")))]
    rows = [i for i in rows if i not in skipped]
    graded, waiting, missing, empty = [], [], [], []
    for i in rows:
        mx = max_of(i.get("range_raw", ""))
        r = {"name": i["name"].strip(), "grade": i.get("grade"), "max": mx, "kind": kind_of(i["name"])}
        if i.get("grade") is not None:
            graded.append(r)
        elif i.get("status") == "submitted":
            waiting.append(r)
        elif i.get("status") == "not_submitted":
            missing.append(r)
        else:
            empty.append(r)                    # контрольна, екзамен, відвідування — ще не виставлено
    earned = sum(r["grade"] for r in graded)
    current = total_raw if total_raw is not None else earned
    every = graded + waiting + missing + empty
    in_journal = {k: sum(r["max"] or 0 for r in every if r["kind"] == k) for k in {a["kind"] for a in card}}
    not_in_journal = [{"name": a["name"], "max": a["total"] - in_journal.get(a["kind"], 0)}
                      for a in card if a["total"] - in_journal.get(a["kind"], 0) > 0.5]
    can_more = sum((r["max"] or 0) for r in waiting + missing + empty) + sum(a["max"] for a in not_in_journal)
    ceiling = min(100.0, current + can_more)

    out = [f"### 🧮 {course}: {_fmt(current)} з 100" + (f" ({control})" if control else "")]
    if points_as_of:
        out.append(f"_У кабінеті ХНЕУ — станом на {points_as_of}; тут — журнал ПНС зараз._")
    sec = lambda title, rs, f: [title, *[f(r) for r in rs], ""] if rs else []
    out.append("")
    out += sec(f"**✅ Оцінено — {_fmt(earned)}**", graded,
               lambda r: f"- {r['name']}: {_fmt(r['grade'])}" + (f" з {_fmt(r['max'])}" if r["max"] else ""))
    out += sec("**⏳ Здано, чекає оцінки**", waiting, lambda r: f"- {r['name']}: до {_fmt(r['max'] or 0)}")
    out += sec(f"**❌ Не здано — можна ще взяти {_fmt(sum(r['max'] or 0 for r in missing))}**", missing,
               lambda r: f"- {r['name']}: до {_fmt(r['max'] or 0)}")
    out += sec("**📝 Ще не виставлено**", empty, lambda r: f"- {r['name']}: до {_fmt(r['max'] or 0)}")
    out += sec("**📋 Ще немає в журналі, але є в тех. карті**", not_in_journal,
               lambda a: f"- {a['name']}: до {_fmt(a['max'])}")
    out.append(f"**Максимум, який ще можна мати: {_fmt(ceiling)}.**")
    need = [(t, lbl) for t, lbl in ((60, "мінімум"), (74, "C"), (82, "B"), (90, "A")) if current < t <= ceiling]
    if need:
        out.append("До " + ", ".join(f"{t} ({lbl}) — бракує {_fmt(t - current)}" for t, lbl in need) + ".")
    elif ceiling < 60:
        out.append("⚠️ Навіть з усім, що лишилось, до 60 не дотягнути — варто говорити з викладачем.")
    if skipped:
        out.append(f"_Не рахую {len(skipped)} рядків журналу: завдання минулих потоків, перескладання й "
                   "вхідне тестування._")
    if not card:
        out.append("_Тех. карту не вдалось розібрати автоматично — що ще буде (контрольні, екзамен), "
                   "дивись у tech_card._")
    else:
        out.append("_Те, що «за тех. картою», — план; викладач міг змінити бали._")
    return {"summary": "\n".join(out).strip(), "current": current, "earned": earned,
            "can_still_get": can_more, "ceiling": ceiling,
            "not_submitted": [r["name"] for r in missing], "card_parsed": bool(card)}
