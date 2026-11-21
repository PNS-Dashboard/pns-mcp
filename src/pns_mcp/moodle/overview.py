"""Огляд курсу одним викликом: усі роботи з матеріалами, термінами й статусом здачі.

Те, що в Claude Code робить агент pns-scout, тут робить сам сервер — без LLM, тож працює в
будь-якому клієнті (Claude Desktop, claude.ai), безкоштовно й однаково щоразу.

Як матеріали прив'язуються до робіт: з назв модулів витягується «вид + номер» роботи
(«Лабораторна робота № 6», «Результати … лабораторної роботи № 6», «Software для ЛР № 5»,
«Software for ЛР8-9» → лаб. 8 і 9). Модулі з однаковим ключем — одна робота. Те, що не
прив'язалось, лишається на рівні курсу (спільний софт, шаблони, література).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

import httpx

from pns_mcp.moodle import files as files_mod
from pns_mcp.moodle import submission as sub
from pns_mcp.moodle.course_page import PageSection, fill_tile_sections, parse_course_page

# вид роботи → шаблон його назви (родовий/називний відмінки, скорочення)
_KINDS = [
    ("lab", r"лабораторн\w*(?:\s+робот\w*)?|лаб\.?(?:\s*робот\w*)?|ЛР|ЛБ"),
    ("practical", r"практичн\w*(?:\s+робот\w*|\s+занят\w*)?|ПР|ПЗ"),
    ("test", r"контрольн\w*(?:\s+робот\w*)?|КР"),
]
_NUM = r"\s*№?\s*(\d+(?:\.\d+)?)(?:\s*[-–]\s*(\d+))?"
_KIND_RE = [(k, re.compile(rf"(?<![\w])(?:{p}){_NUM}", re.IGNORECASE)) for k, p in _KINDS]
_KIND_NAME = {"lab": "Лабораторна", "practical": "Практична", "test": "Контрольна"}
# поля таблиці «Статус відповіді», які варто віддати
_STATUS_KEYS = {
    "Статус роботи": "status",
    "Статус оцінення": "grading",
    "Кінцевий термін здачі": "deadline",
    "Залишилося часу": "time_left",
    "Оцінка": "grade",
}


def work_keys(name: str) -> list[tuple[str, str]]:
    """«Software for ЛР8-9» → [("lab","8"), ("lab","9")]; немає номера → []."""
    for kind, rx in _KIND_RE:
        m = rx.search(name)
        if not m:
            continue
        first, last = m.group(1), m.group(2)
        if last and first.isdigit() and int(last) > int(first) and int(last) - int(first) < 20:
            return [(kind, str(n)) for n in range(int(first), int(last) + 1)]
        return [(kind, first)]
    return []


@dataclass
class Work:
    key: tuple[str, str]
    title: str
    section: str
    submissions: list[dict] = field(default_factory=list)   # завдання на здачу (assign)
    quizzes: list[dict] = field(default_factory=list)       # тести (quiz)
    materials: list[dict] = field(default_factory=list)     # умова, приклад, софт, відео…


def _material(client: httpx.Client, m, base_url: str, with_files: bool, errors: list) -> dict:
    row = {"cmid": m.id, "type": m.type, "name": m.name}
    if not with_files or m.type not in ("resource", "folder", "url"):
        return row
    try:
        # url модуля вже містить тип — без перебору resource/folder/assign
        found = files_mod.find_files(client, m.url or str(m.id), base_url)
        if found.files:
            row["files"] = [f["name"] for f in found.files]
        if found.external:
            row["link"] = found.external
    except Exception as e:  # noqa: BLE001 — один модуль не валить увесь огляд
        errors.append({"cmid": m.id, "name": m.name, "error": f"{type(e).__name__}: {e}"})
    return row


def _submission(client: httpx.Client, m, errors: list) -> dict:
    row = {"cmid": m.id, "name": m.name}
    try:
        st = sub.status(client, m.id)
    except Exception as e:  # noqa: BLE001
        errors.append({"cmid": m.id, "name": m.name, "error": f"{type(e).__name__}: {e}"})
        return row
    for k, v in st["status"].items():
        if k in _STATUS_KEYS:
            row[_STATUS_KEYS[k]] = v
    row["submitted_files"] = st["submitted_files"]
    row["can_edit"] = st["can_edit"]
    if st["rules"]:
        row["rules"] = st["rules"][:300]
    if st["task_files"]:
        row["task_files"] = st["task_files"]
    return row


def overview(client: httpx.Client, course_id: int, base_url: str, with_files: bool = True) -> dict:
    r = client.get("/course/view.php", params={"id": course_id})
    r.raise_for_status()
    sections: list[PageSection] | None = parse_course_page(r.text)
    if sections is None:
        raise RuntimeError("Не вдалось розібрати сторінку курсу (немає доступу чи змінилась верстка)")
    fill_tile_sections(client, course_id, sections, r.text)
    title = re.search(r"<title>([^<]*)</title>", r.text)

    works: dict[tuple[str, str], Work] = {}
    course_materials, notes, errors = [], [], []
    other_works: list[Work] = []

    def work_for(key, section) -> Work:
        if key not in works:
            works[key] = Work(key, f"{_KIND_NAME[key[0]]} робота № {key[1]}", section)
        return works[key]

    for sec in sections:
        for m in sec.modules:
            if m.access == "hidden":
                continue
            keys = work_keys(m.name)
            if m.type == "assign":
                row = _submission(client, m, errors)
                if keys:
                    for k in keys:
                        work_for(k, sec.name).submissions.append(row)
                else:
                    w = Work(("other", str(m.id)), m.name, sec.name)
                    w.submissions.append(row)
                    other_works.append(w)
            elif m.type == "quiz":
                row = {"cmid": m.id, "name": m.name}
                if keys:
                    for k in keys:
                        work_for(k, sec.name).quizzes.append(row)
                else:
                    w = Work(("other", str(m.id)), m.name, sec.name)
                    w.quizzes.append(row)
                    other_works.append(w)
            elif m.type in ("resource", "folder", "url"):
                if m.name.lower().startswith(("лекці", "лек.", "лек ")) and not keys:
                    continue  # лекції — не матеріали робіт, їх видно в course_contents
                row = _material(client, m, base_url, with_files, errors)
                if keys:
                    for k in keys:
                        work_for(k, sec.name).materials.append(row)
                else:
                    course_materials.append({**row, "section": sec.name})
            elif m.type == "label" and m.text and re.search(r"\d{1,2}\.\d{1,2}|дедлайн|deadline|термін", m.text, re.I):
                notes.append(m.text[:600])

    def dump(w: Work) -> dict:
        out = {"work": w.title, "section": w.section}
        if w.submissions:
            out["submissions"] = w.submissions
        if w.quizzes:
            out["quizzes"] = w.quizzes
        if w.materials:
            out["materials"] = w.materials
        return out

    order = {"lab": 0, "practical": 1, "test": 2}
    numbered = sorted(works.values(), key=lambda w: (order[w.key[0]], [int(x) for x in w.key[1].split(".")]))
    return {
        "course_id": course_id,
        "course": title.group(1).split(":", 1)[-1].strip() if title else "",
        "works": [dump(w) for w in numbered] + [dump(w) for w in other_works],
        "course_materials": course_materials,
        "notes": notes,
        "errors": errors,
    }
