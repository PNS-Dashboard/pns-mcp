"""Архів тестів на диску: питання, відповіді, оцінки, висновки між спробами.

    <PNS_COURSES_DIR>/<курс>/Тести/<тест>/
        спроби/<attempt>.json   ← питання, відповіді (тексти варіантів), впевненість, джерело, оцінка
        банк.json               ← по кожному питанню: доведено правильні / неправильні, звідки відомо
        README.md               ← таблиця спроб і історія відповідей, для людини

Питання впізнається не за номером і не за літерою (Moodle тасує питання й варіанти між
спробами), а за ключем: хеш нормалізованого тексту питання + відсортованих варіантів.

Звідки відомо, що відповідь правильна (від найнадійнішого):
    1. огляд спроби: Moodle позначив питання correct / incorrect;
    2. різниця балів двох спроб з тим самим набором питань, де відрізняється рівно одна відповідь.
Решта — «найкраще з того, що було», без доказу.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from pns_mcp.moodle import files as files_mod
from pns_mcp.moodle.quiz import _norm

CONFIDENT = 0.8           # нижче — сумнів: показати людині й позначити в звіті
_LETTER = re.compile(r"^[a-zа-яіїєґ0-9]{1,2}\)\s+", re.I)


# ── ключ і запис питання ──────────────────────────────────────────────────────

def option_labels(view: dict) -> list[str]:
    """Варіанти з question_view без літер («c) два» → «два»)."""
    if "choices" in view:
        return list(view["choices"])
    return [_LETTER.sub("", o) for o in view.get("options", [])]


def qkey(text: str, options: list[str]) -> str:
    raw = _norm(text) + "|" + "|".join(sorted(_norm(o) for o in options))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]


def key_for(text: str, rows: list[str], options: list[str]) -> str:
    return qkey((text + " " + " ".join(r for r in rows if r)).strip(), options)


def view_key(view: dict) -> str:
    """Ключ питання з question_view (той самий, що й для огляду з quiz.parse_review)."""
    return key_for(view.get("text", ""), [r.get("row", "") for r in view.get("rows", [])], option_labels(view))


def record(view: dict) -> dict:
    rec = {"number": view.get("number"), "type": view.get("type", ""), "text": view.get("text", ""),
           "options": option_labels(view)}
    if view.get("rows"):
        rec["rows"] = [r.get("row", "") or (r.get("images") or [{}])[0].get("name", "") for r in view["rows"]]
    if view.get("images"):
        rec["images"] = [i.get("name", "") for i in view["images"]]
    return rec


def split_meta(value: Any) -> tuple[Any, dict]:
    """Відповідь агента: значення як є або {"answer", "confidence", "source", "alternatives", "why"}."""
    if isinstance(value, dict) and "answer" in value:
        meta = {k: value[k] for k in ("confidence", "source", "alternatives", "why") if k in value}
        if "confidence" in meta:
            try:
                meta["confidence"] = max(0.0, min(1.0, float(meta["confidence"])))
            except (TypeError, ValueError):
                meta.pop("confidence")
        return value["answer"], meta
    return value, {}


def is_doubt(q: dict) -> bool:
    return bool(q.get("answer")) and (q.get("confidence", 0.0) < CONFIDENT or not q.get("source"))


# ── сховище ───────────────────────────────────────────────────────────────────

class Store:
    def __init__(self, root: Path, course_dir: str, quiz_name: str):
        self.dir = root / course_dir / "Тести" / (files_mod.safe_name(quiz_name)[:80] or "Тест")

    def _path(self, attempt: int) -> Path:
        return self.dir / "спроби" / f"{attempt}.json"

    def load(self, attempt: int) -> dict:
        p = self._path(attempt)
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

    def save(self, attempt: int, **changes: Any) -> dict:
        """Злити зміни в json спроби (питання — по ключах, решта — поверх)."""
        data = self.load(attempt) or {"attempt": attempt, "created": _now(), "questions": {}}
        for k, v in changes.items():
            if k == "questions":
                for key, rec in v.items():
                    data["questions"][key] = {**data["questions"].get(key, {}), **rec}
            elif isinstance(v, dict) and isinstance(data.get(k), dict):
                data[k] = {**data[k], **v}
            else:
                data[k] = v
        data["updated"] = _now()
        p = self._path(attempt)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        return data

    def attempts(self) -> list[dict]:
        folder = self.dir / "спроби"
        out = [json.loads(p.read_text(encoding="utf-8")) for p in folder.glob("*.json")] if folder.exists() else []
        return sorted(out, key=lambda a: (a.get("started_at") or a.get("created") or "", a["attempt"]))

    def save_pending(self, data: dict) -> None:
        """Знімок до старту (журнал оцінок): спроби ще немає, тож окремий файл."""
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "до_старту.json").write_text(json.dumps({**data, "at": _now()}, ensure_ascii=False, indent=1),
                                                encoding="utf-8")

    def pending(self) -> dict:
        p = self.dir / "до_старту.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

    def rebuild(self) -> dict:
        """банк.json і README.md з усіх спроб."""
        atts = self.attempts()
        bank = build_bank(atts)
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "банк.json").write_text(json.dumps(bank, ensure_ascii=False, indent=1), encoding="utf-8")
        (self.dir / "README.md").write_text(readme(atts, bank), encoding="utf-8")
        return bank


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


# ── банк: що відомо про кожне питання ─────────────────────────────────────────

def _score(att: dict) -> float | None:
    r = att.get("result") or {}
    return r.get("sumgrades") if r.get("sumgrades") is not None else r.get("grade")


def build_bank(attempts: list[dict]) -> dict:
    bank: dict[str, dict] = {}
    for att in attempts:
        per_q = (att.get("result") or {}).get("per_question") or {}
        for key, q in att.get("questions", {}).items():
            b = bank.setdefault(key, {"text": q.get("text", ""), "options": q.get("options", []),
                                      "rows": q.get("rows"), "tried": [], "correct": None,
                                      "wrong": [], "evidence": ""})
            ans = q.get("answer") or []
            b["tried"].append({"attempt": att["attempt"], "answer": ans, "score": _score(att),
                               "state": (per_q.get(key) or {}).get("state", ""),
                               "confidence": q.get("confidence"), "source": q.get("source", "")})
            state = (per_q.get(key) or {}).get("state")
            if state == "correct" and ans:
                b["correct"], b["evidence"] = ans, f"огляд спроби {att['attempt']}: правильно"
            elif state == "incorrect" and ans and ans not in b["wrong"]:
                b["wrong"].append(ans)

    # різниця балів: дві завершені спроби з тим самим набором питань, відрізняється одна відповідь
    done = [a for a in attempts if _score(a) is not None and a.get("questions")]
    for i, a in enumerate(done):
        for b_att in done[i + 1:]:
            if set(a["questions"]) != set(b_att["questions"]):
                continue
            diff = [k for k in a["questions"]
                    if (a["questions"][k].get("answer") or []) != (b_att["questions"][k].get("answer") or [])]
            if len(diff) != 1:
                continue
            k = diff[0]
            delta = _score(b_att) - _score(a)
            entry = bank[k]
            if entry["correct"] and entry["evidence"].startswith("огляд"):
                continue                                 # огляд надійніший
            pair = f"спроби {a['attempt']} → {b_att['attempt']}: {_score(a):g} → {_score(b_att):g} балів"
            ans_a, ans_b = a["questions"][k].get("answer") or [], b_att["questions"][k].get("answer") or []
            if delta > 0:
                entry["correct"], entry["evidence"] = ans_b, pair
                if ans_a and ans_a not in entry["wrong"]:
                    entry["wrong"].append(ans_a)
            elif delta < 0:
                entry["correct"], entry["evidence"] = ans_a, pair
                if ans_b and ans_b not in entry["wrong"]:
                    entry["wrong"].append(ans_b)
            elif len(ans_a) == 1 and len(ans_b) == 1:   # одна відповідь, бал не змінився — обидві хибні
                for ans in (ans_a, ans_b):
                    if ans not in entry["wrong"]:
                        entry["wrong"].append(ans)
                entry["evidence"] = entry["evidence"] or pair + " (обидві без балів)"
    for entry in bank.values():                           # правильна не може бути серед хибних
        if entry["correct"]:
            entry["wrong"] = [w for w in entry["wrong"] if w != entry["correct"]]
    return bank


def best_known(entry: dict) -> tuple[list[str], bool, str]:
    """→ (відповідь, доведено, пояснення)."""
    if entry.get("correct"):
        return entry["correct"], True, entry["evidence"]
    candidates = [t for t in entry.get("tried", []) if t["answer"] and t["answer"] not in entry.get("wrong", [])]
    if not candidates:
        return [], False, "немає відповіді, що не виявилась хибною"
    top = max(candidates, key=lambda t: ((t.get("confidence") or 0), t.get("score") or 0))
    return top["answer"], False, f"найкраща без доказу (спроба {top['attempt']})"


def plan_answers(bank: dict, views: list[dict], grademethod: int | None, explore: bool = True,
                 max_explore: int = 2) -> dict:
    """Підказки на нову спробу: що вже відомо з минулих спроб і які 1–2 сумнівні варто перевірити.
    Перевірка (свідомо інша відповідь) — лише коли зараховується найвища оцінка: інакше вона
    може знизити підсумок."""
    out: dict[str, dict] = {}
    can_explore = explore and grademethod == 1
    explored = 0
    for v in views:
        entry = bank.get(view_key(v))
        if not entry:
            continue
        ans, proven, why = best_known(entry)
        tip = {"known_answer": ans, "proven": proven, "why": why}
        if entry.get("wrong"):
            tip["known_wrong"] = entry["wrong"]
        if not proven and can_explore and explored < max_explore and len(ans) <= 1:
            tried = {tuple(t["answer"]) for t in entry["tried"]} | {tuple(w) for w in entry["wrong"]}
            fresh = [o for o in entry.get("options", []) if (o,) not in tried]
            if fresh:
                tip["explore"] = [fresh[0]]
                tip["why"] += "; перевірити іншу відповідь, щоб за різницею балів дізнатись правильну"
                explored += 1
        out[v["number"]] = tip
    if explore and not can_explore:
        out["_note"] = {"why": "Перевірку сумнівних не пропоную: зараховується не найвища оцінка, "
                               "інша відповідь може знизити підсумок. Спитай людину."}
    return out


# ── журнал оцінок ─────────────────────────────────────────────────────────────

def grade_row(items: list[Any], quiz_name: str) -> dict | None:
    """Рядок журналу оцінок цього тесту (items — grades.GradeItem)."""
    n = _norm(quiz_name)
    for it in items:
        name = _norm(getattr(it, "name", ""))
        if name and (name == n or n in name or name in n):
            return {"name": it.name, "raw": it.grade_raw, "grade": it.grade, "range": it.range_raw}
    return None


def course_total_row(items: list[Any]) -> dict | None:
    """Підсумок курсу з журналу (те, що ПНС показує як «Загальна»). None — журнал його не має.
    Рядка самого тесту в журналі часто немає (тести приховані), а підсумок є майже завжди."""
    from pns_mcp.moodle.grades import course_total
    grade, raw = course_total(items)
    return None if grade is None else {"grade": grade, "raw": raw}


def total_change(before: dict | None, after: dict | None) -> dict | None:
    """Зміна підсумку курсу до/після тесту → {before, after, change}."""
    if not after:
        return None
    out = {"before": (before or {}).get("raw", "—"), "after": after["raw"]}
    if before and before.get("grade") is not None and after.get("grade") is not None:
        out["change"] = round(after["grade"] - before["grade"], 2)
    return out


def grade_diff(before: dict | None, after: dict | None) -> dict | None:
    """Оцінка з різниці журналу до/після. None — журнал нічого нового не показав."""
    if not after or after.get("grade") is None:
        return None
    if before and before.get("raw") == after.get("raw"):
        return None
    return {"grade": after["grade"], "raw": after["raw"], "range": after.get("range", ""),
            "before": (before or {}).get("raw", "—")}


# ── README для людини ─────────────────────────────────────────────────────────

def readme(attempts: list[dict], bank: dict) -> str:
    name = next((a.get("quiz") for a in attempts if a.get("quiz")), "Тест")
    lines = [f"# {name}", "", "Архів pns-mcp: питання, відповіді й оцінки. Оновлюється автоматично.", "",
             "## Спроби", "",
             "| Спроба | Почато | Режим | Оцінка | Звідки оцінка | Підсумок курсу | Сумнівних |",
             "|---|---|---|---|---|---|---|"]
    for a in attempts:
        r = a.get("result") or {}
        grade = r.get("display") or "ПНС поки не показує"
        ct = r.get("course_total") or {}
        total = f"{ct['before']} → {ct['after']}" if ct else "—"
        if ct.get("change") is not None:
            total += f" ({ct['change']:+g})"
        doubts = sum(1 for q in a.get("questions", {}).values() if is_doubt(q))
        lines.append(f"| {a['attempt']} | {(a.get('started_at') or a.get('created') or '')[:16].replace('T', ' ')} | "
                     f"{a.get('mode', '')} | {grade} | {r.get('source', '—')} | {total} | {doubts} |")
    lines += ["", "## Питання", ""]
    for key, b in bank.items():
        ans, proven, why = best_known(b)
        mark = "✅" if proven else "❔"
        lines.append(f"### {mark} {b['text'][:200]}")
        if b.get("options"):
            lines.append("Варіанти: " + "; ".join(b["options"]))
        lines.append(f"**Найкраща відома відповідь:** {' | '.join(ans) or '—'} ({why})")
        if b.get("wrong"):
            lines.append("**Хибні:** " + "; ".join(" | ".join(w) for w in b["wrong"]))
        for t in b["tried"]:
            conf = f", впевненість {t['confidence']:.0%}" if t.get("confidence") is not None else ""
            src = f", {t['source']}" if t.get("source") else ""
            lines.append(f"- спроба {t['attempt']}: {' | '.join(t['answer']) or '—'}{conf}{src}"
                         + (f" — {t['state']}" if t.get("state") else ""))
        lines.append("")
    return "\n".join(lines)
