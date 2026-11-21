"""Парсинг оценок из HTML (AJAX grade-методы на ПНС недоступны).

Две страницы:
  - /grade/report/overview/index.php — сводка: курс → підсумковий бал (для головного екрану)
  - /grade/report/user/index.php?id=COURSE&userid=UID — детализация по предмету
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from bs4 import BeautifulSoup

from pns_mcp.moodle.auth import MoodleSession
from pns_mcp.moodle.soup import main_soup

log = logging.getLogger("pns.parse")

_NUM_RE = re.compile(r"-?\d+[.,]?\d*")
_ECTS_RE = re.compile(r"\((A|B|C|D|E|FX|F)\)")


def _to_float(text: str) -> float | None:
    if not text:
        return None
    m = _NUM_RE.search(text.replace("\xa0", " "))
    return float(m.group().replace(",", ".")) if m else None


def _ects(text: str) -> str | None:
    """Буквенна оцінка ECTS з рядка типу '88,81 (F)'."""
    m = _ECTS_RE.search(text)
    return m.group(1) if m else None


@dataclass
class CourseGrade:
    course_id: int | None
    course_name: str
    grade: float | None        # підсумковий бал
    raw: str                    # как показано на сайте ("82,5", "-", "95 %")
    ects: str | None = None     # буквенна оцінка ECTS (A..F, FX)


@dataclass
class GradeItem:
    name: str
    grade: float | None
    grade_raw: str
    range_raw: str
    status: str | None = None   # "graded" | "submitted" | "not_submitted" | None
    url: str | None = None      # пряме посилання на завдання/елемент у ПНС
    feedback: str = ""          # відгук викладача (column-feedback)
    level: int = 0              # рівень вкладеності категорії (level2=семестр, level3=підкат)
    is_agg: bool = False        # рядок-агрегат категорії (Moodle клас baggt: «… загалом»)
    is_header: bool = False     # рядок-заголовок категорії (не завдання, без оцінки)
    category: str = ""          # назва категорії верхнього рівня (семестр), до якої належить


# тексти статусу подання на /mod/assign/index.php
_SUBMITTED_TEXTS = {"здано на оцінення", "здано для оцінювання", "здано"}


def _norm(name: str) -> str:
    return " ".join(name.split()).strip().lower()


def _assign_status(submission_text: str, grade: float | None) -> str:
    """Класифікація: є оцінка → оцінено; здано без оцінки → здано-не-оцінено; інакше не здано."""
    if grade is not None:
        return "graded"
    if _norm(submission_text) in _SUBMITTED_TEXTS:
        return "submitted"
    return "not_submitted"


def assignment_status_map(sess: MoodleSession, course_id: int) -> dict[str, str]:
    """{нормалізована назва завдання: статус} зі сторінки завдань курсу."""
    resp = sess.client.get("/mod/assign/index.php", params={"id": course_id})
    if resp.status_code != 200:
        return {}
    soup = BeautifulSoup(resp.text, "lxml")
    out: dict[str, str] = {}
    for row in soup.select("table tbody tr"):
        cells = row.select("td")
        if len(cells) < 5:
            continue
        name = cells[1].get_text(" ", strip=True)
        submission = cells[3].get_text(" ", strip=True)
        grade = _to_float(cells[4].get_text(" ", strip=True))
        if name:
            out[_norm(name)] = _assign_status(submission, grade)
    return out


def get_overview(sess: MoodleSession) -> list[CourseGrade]:
    """Сводка по всем курсам — то, что показываем на головному екрані."""
    resp = sess.client.get("/grade/report/overview/index.php")
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "lxml")

    out: list[CourseGrade] = []
    for row in soup.select("table tbody tr"):
        link = row.select_one("td.c0 a, th.c0 a, td a[href*='/course/view.php']")
        name_cell = row.select_one("td.c0, th.c0")
        grade_cell = row.select_one("td.c1")
        if not name_cell or grade_cell is None:
            continue
        name = (link.get_text(strip=True) if link else name_cell.get_text(strip=True))
        if not name:
            continue
        course_id = None
        if link and link.has_attr("href"):
            m = re.search(r"id=(\d+)", link["href"])
            course_id = int(m.group(1)) if m else None
        raw = grade_cell.get_text(strip=True)
        out.append(CourseGrade(course_id=course_id, course_name=name,
                               grade=_to_float(raw), raw=raw, ects=_ects(raw)))
    if not out and not soup.select_one("td.c1"):
        log.warning("PARSE-EMPTY: grade overview has no rows — Moodle markup changed?")
    return out


def get_course_grades(sess: MoodleSession, course_id: int,
                      with_status: bool = True) -> list[GradeItem]:
    """Детальные оценки по одному предмету + статус сдачи (сдано/не сдано/не оцінено)."""
    resp = sess.client.get(
        "/grade/report/user/index.php",
        params={"id": course_id, "userid": sess.userid},
    )
    resp.raise_for_status()
    soup = main_soup(resp.text)

    items: list[GradeItem] = []
    current_cat = ""   # назва поточної категорії верхнього рівня (семестр, level2)
    for row in soup.select("tr"):
        name_cell = row.select_one("td.column-itemname, th.column-itemname")
        if not name_cell:
            continue
        # назва — у .gradeitemheader; поруч буває .gradeitemdescription («Врахувати порожні оцінки.»)
        header = name_cell.select_one(".gradeitemheader")
        name = (header or name_cell).get_text(strip=True)
        if not name:
            continue
        classes = name_cell.get("class", []) or []
        level = next((int(c[5:]) for c in classes if c.startswith("level") and c[5:].isdigit()), 0)
        is_agg = "baggt" in classes        # baggt = aggregated/category-total рядок Moodle
        is_item = "item" in classes
        is_header = not is_agg and not is_item   # заголовок категорії (без оцінки)
        # заголовок категорії: оновлюємо поточний семестр (level2) і НЕ додаємо як завдання
        if is_header:
            if level == 2:
                current_cat = name
            continue
        grade_cell = row.select_one("td.column-grade")
        range_cell = row.select_one("td.column-range")
        if grade_cell is None:
            continue
        link = name_cell.select_one("a[href]")
        url = link["href"] if link else None
        grade_raw = grade_cell.get_text(strip=True)
        fb_cell = row.select_one("td.column-feedback")
        feedback = fb_cell.get_text(" ", strip=True) if fb_cell else ""
        items.append(GradeItem(
            name=name,
            grade=_to_float(grade_raw),
            grade_raw=grade_raw,
            range_raw=range_cell.get_text(strip=True) if range_cell else "",
            url=url,
            feedback=feedback,
            level=level,
            is_agg=is_agg,
            is_header=is_header,
            category=current_cat,
        ))

    if not soup.select_one("td.column-itemname, th.column-itemname"):
        log.warning("PARSE-EMPTY: course %s grade report has no items table — markup changed?", course_id)

    if with_status and items:
        status = assignment_status_map(sess, course_id)
        if status:
            for it in items:
                it.status = status.get(_norm(it.name))
    return items


# рядки-підсумки (для course_total) — справжній бал курсу
_TOTAL_MARKERS = ("загальн", "total", "підсум", "усього", "всього")
# службові рядки, що НЕ є завданнями і не показуються у списку (пороги/допуски)
_SERVICE_MARKERS = _TOTAL_MARKERS + (
    "мінімальн", "минимальн", "до іспита", "до экзамена", "допуск", "до заліку",
)


def is_total_row(name: str) -> bool:
    """Рядок-підсумок або службовий — не завдання, не показувати у списку."""
    return any(m in (name or "").lower() for m in _SERVICE_MARKERS)


_EXAM_RE = re.compile(r"іспит|екзамен|экзамен", re.IGNORECASE)


def has_exam(items: list[GradeItem]) -> bool:
    """Курс має видимий екзаменаційний елемент (категорія «Іспит/Екзамен»).

    Надійний позитивний сигнал, що це екзаменаційний курс. Відсутність — НЕ гарантія
    заліку (екзамен може бути прихований), тому передбачено ручне перевизначення.
    """
    return any(_EXAM_RE.search(it.name or "") for it in items)


def _is_grade_total(name: str) -> bool:
    """Саме рядок підсумкового балу курсу (для course_total)."""
    return any(m in (name or "").lower() for m in _TOTAL_MARKERS)


def _agg(it: GradeItem) -> tuple[float, str]:
    return it.grade, _strip_ects(it.grade_raw.strip())


def course_total(items: list[GradeItem]) -> tuple[float | None, str]:
    """Підсумок курсу. Використовуємо агрегати, які РАХУЄ САМ Moodle (рядки baggt),
    а не суму балів вручну — інакше для курсів з вагами/кількома семестрами виходить
    дурня (напр. 224 із 100).

    Порядок:
      1) загальний підсумок курсу (агрегат верхнього рівня або «Загальна оцінка за курс»);
      2) курс на 2 семестри → підсумок ПОТОЧНОГО семестру (останній «… семестр … загалом»);
      3) будь-який агрегат категорії верхнього рівня;
      4) прочерк і агрегатів немає (плоский курс) → сума балів завдань.
    Повертає (число, raw для показу) або (None, "").
    """
    items = items or []

    # 1) явний загальний підсумок курсу
    for it in items:
        nm = (it.name or "").lower()
        if it.grade is None:
            continue
        if "course total" in nm or "загальна оцінка за курс" in nm or (it.is_agg and it.level <= 1):
            return _agg(it)

    # 2) кілька семестрів — беремо агрегат поточного (останнього) семестру
    sem = [it for it in items
           if it.is_agg and it.grade is not None and "семестр" in (it.name or "").lower()]
    if sem:
        return _agg(sem[-1])

    # 3) будь-який агрегат категорії з числом (найвищий рівень = найзагальніший)
    aggs = [it for it in items if it.is_agg and it.grade is not None]
    if aggs:
        return _agg(min(aggs, key=lambda x: x.level or 99))

    # 4) плоский курс без агрегатів і без підсумку — сумуємо бали завдань
    total, counted = 0.0, 0
    for it in items:
        if it.is_agg or is_total_row(it.name):
            continue
        if it.grade is not None:
            total += it.grade
            counted += 1
    if counted == 0:
        return None, ""
    val = round(total, 2)
    return val, f"{val:g}".replace(".", ",")


_ECTS_TAIL = re.compile(r"\s*\((?:A|B|C|D|E|FX|F)\)\s*$")
def _strip_ects(raw: str) -> str:
    return _ECTS_TAIL.sub("", raw or "").strip()
