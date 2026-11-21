"""Сторінка курсу ПНС (/course/view.php) → секції й модулі.

Лише структура: назви, типи, посилання, обмеження. Текст label і опис секції — плейн-текстом
(підрахунки, фолбек) і окремо HTML, що пройшов білий список sanitize_html (лише його фронт
рендерить як HTML)."""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from pns_mcp.moodle.rich_text import sanitize_html
from pns_mcp.moodle.soup import main_soup

KIND = {
    "resource": "material", "folder": "material", "page": "material", "book": "material",
    "url": "material", "assign": "work", "quiz": "work", "zoom": "lesson",
    "attendance": "lesson", "bigbluebuttonbn": "lesson", "forum": "social", "chat": "social",
    "glossary": "social", "label": "text",
}
_FILE = (("pdf", "pdf"), ("spreadsheet", "xls"), ("powerpoint", "ppt"), ("document", "doc"),
         ("archive", "zip"), ("video", "video"), ("image", "img"))
_OPTIONAL = re.compile(r"неформальн", re.I)
_SPACE = re.compile(r"\s+")


@dataclass
class PageModule:
    id: int
    type: str
    kind: str
    name: str
    url: str = ""
    file: str | None = None
    text: str = ""
    access: str = "ok"          # ok | group | date | hidden | other
    access_text: str = ""
    html: str = ""              # лише для kind == "text": санітизований вміст label


@dataclass
class PageSection:
    num: int
    name: str
    current: bool = False
    summary: str = ""
    summary_html: str = ""
    optional: bool = False
    modules: list[PageModule] = field(default_factory=list)


def _text(el, limit: int) -> str:
    return _SPACE.sub(" ", el.get_text(" ", strip=True))[:limit] if el else ""


def _rich(el) -> str:
    return sanitize_html(el.decode_contents()) if el else ""


def _access(li) -> tuple[str, str]:
    info = li.select_one(".availabilityinfo")
    if info is not None:
        t = _text(info, 300)
        low = t.lower()
        if "груп" in low:
            return "group", t
        if "доступно з" in low or "доступно після" in low:
            return "date", t
        return "other", t
    if li.select_one(".dimmed, .dimmed_text"):
        return "hidden", ""
    return "ok", ""


def _module(li) -> PageModule | None:
    m = re.match(r"module-(\d+)$", li.get("id") or "")
    if not m:
        return None
    mtype = next((c[8:] for c in li.get("class", []) if c.startswith("modtype_")), "")
    inst = li.select_one(".instancename")
    if inst is not None:
        for hide in inst.select(".accesshide"):
            hide.extract()
    name = _text(inst, 200)
    link = li.select_one("a[href*='/mod/']")
    icon = li.select_one("img.activityicon")
    src = (icon.get("src") or "") if icon else ""
    file = next((v for k, v in _FILE if f"/f/{k}" in src or src.endswith(k)), None)
    access, access_text = _access(li)
    kind = KIND.get(mtype, "material")
    body = (li.select_one(".contentwithoutlink, .no-overflow") or li) if kind == "text" else None
    text = _text(body, 600)
    html = _rich(body)
    if kind == "text" and not name:
        name = text[:80]
    url = (link.get("href") or "").replace("&amp;", "&") if link else ""
    if not url.startswith("https://pns.hneu.edu.ua/"):   # чужий домен у href — не довіряємо
        url = ""
    return PageModule(id=int(m.group(1)), type=mtype, kind=kind, name=name,
                      url=url, file=file, text=text, access=access, access_text=access_text,
                      html=html)


def parse_course_page(html: str) -> list[PageSection] | None:
    """None — секцій немає (не та сторінка / змінилась верстка): викликач нічого не чіпає."""
    soup = main_soup(html)
    lis = soup.select("li.section.main")
    if not lis:
        return None
    out: list[PageSection] = []
    for li in lis:
        m = re.match(r"section-(\d+)$", li.get("id") or "")
        num = int(m.group(1)) if m else len(out)
        title = li.select_one(".sectionname")
        name = _text(title, 200) or f"Секція {num}"
        mods = [x for x in (_module(a) for a in li.select("li.activity")) if x]
        summary = li.select_one(".summary")
        out.append(PageSection(num=num, name=name, current="current" in li.get("class", []),
                               summary=_text(summary, 400), summary_html=_rich(summary),
                               optional=bool(_OPTIONAL.search(name)), modules=mods))
    return out


def fill_tile_sections(client, course_id: int, sections: list[PageSection], html: str) -> None:
    """Формат «плитки» (format_tiles): на головній сторінці вміст секцій не вшитий, він
    підтягується лише при кліку на плитку — тож парсер бачить «Секція N» без модулів
    (курс ООП 12238: Лекції, Лабораторні, Контрольні, ІНДЗ). Порожні секції добираємо з
    /course/view.php?id=…&section=N. Лише в курсах-плитках (формат — у класі body), щоб
    у звичайних курсах не робити зайвих запитів на кожну порожню секцію."""
    if "format-tiles" not in html:
        return
    for s in sections:
        if s.modules:
            continue
        try:
            r = client.get("/course/view.php", params={"id": course_id, "section": s.num})
        except Exception:  # noqa: BLE001 — ПНС лежить: лишаємо як є
            return
        if r.status_code != 200 or "/enrol/" in str(r.url):
            continue
        got = parse_course_page(r.text) or []
        one = next((g for g in got if g.num == s.num), got[0] if len(got) == 1 else None)
        if one is None or not one.modules:
            continue
        s.modules = one.modules
        if s.name == f"Секція {s.num}" and one.name != s.name:
            s.name = one.name
        if not s.summary:
            s.summary, s.summary_html = one.summary, one.summary_html
