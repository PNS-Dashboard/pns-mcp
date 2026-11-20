"""Текст із файлів курсу (docx, pptx, pdf, txt, html) — щоб агент міг прочитати умову.

docx/pptx — це zip з XML, тож вистачає stdlib. pdf — через pypdf. Старі .doc/.ppt (бінарні)
без LibreOffice не прочитати: для них None, а sync_course позначає це в README.
"""
from __future__ import annotations

import io
import re
import zipfile
from html import unescape
from pathlib import Path

TEXT_TYPES = (".docx", ".pptx", ".xlsx", ".pdf", ".txt", ".md", ".html", ".htm", ".csv")
BINARY_OFFICE = (".doc", ".ppt", ".xls", ".rtf")

_TAG = re.compile(r"<[^>]+>")


def html_to_text(html: str) -> str:
    html = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</h\d>|</tr>", "\n", html or "")
    html = re.sub(r"(?i)<li[^>]*>", "• ", html)
    text = unescape(_TAG.sub("", html))
    text = re.sub(r"[ \t\xa0]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def _xml_text(xml: str, para: str) -> str:
    xml = re.sub(rf"</{para}>", "\n", xml)
    xml = re.sub(r"<w:tab/>|</w:tc>", "\t", xml)
    xml = re.sub(r"<w:br/>|<a:br/>", "\n", xml)
    return unescape(_TAG.sub("", xml))


def docx_text(data: bytes) -> str:
    z = zipfile.ZipFile(io.BytesIO(data))
    return _xml_text(z.read("word/document.xml").decode("utf-8", "replace"), "w:p").strip()


def pptx_text(data: bytes) -> str:
    z = zipfile.ZipFile(io.BytesIO(data))
    slides = sorted((n for n in z.namelist() if re.fullmatch(r"ppt/slides/slide\d+\.xml", n)),
                    key=lambda n: int(re.sub(r"\D", "", n)))
    parts = []
    for i, n in enumerate(slides, 1):
        body = _xml_text(z.read(n).decode("utf-8", "replace"), "a:p").strip()
        parts.append(f"## Слайд {i}\n\n{body}")
    return "\n\n".join(parts)


_CELL = re.compile(r"<c\b([^>]*?)(?:/>|>(.*?)</c>)", re.S)


def xlsx_text(data: bytes) -> str:
    """Аркуші як рядки з клітинками через « | » (тех. карти курсів здебільшого в xlsx)."""
    z = zipfile.ZipFile(io.BytesIO(data))
    names = z.namelist()
    shared = []
    if "xl/sharedStrings.xml" in names:
        for si in re.findall(r"<si>(.*?)</si>", z.read("xl/sharedStrings.xml").decode("utf-8", "replace"), re.S):
            shared.append(unescape("".join(re.findall(r"<t[^>]*>(.*?)</t>", si, re.S))))
    titles = re.findall(r'<sheet [^>]*name="([^"]*)"', z.read("xl/workbook.xml").decode("utf-8", "replace")) \
        if "xl/workbook.xml" in names else []
    sheets = sorted((n for n in names if re.fullmatch(r"xl/worksheets/sheet\d+\.xml", n)),
                    key=lambda n: int(re.sub(r"\D", "", n)))
    parts = []
    for i, n in enumerate(sheets):
        lines = []
        for row in re.findall(r"<row\b[^>]*>(.*?)</row>", z.read(n).decode("utf-8", "replace"), re.S):
            cells = []
            for attrs, body in _CELL.findall(row):
                t = re.search(r'\bt="(\w+)"', attrs)
                kind = t.group(1) if t else ""
                if kind == "inlineStr":
                    val = "".join(re.findall(r"<t[^>]*>(.*?)</t>", body or "", re.S))
                else:
                    v = re.search(r"<v>(.*?)</v>", body or "", re.S)
                    val = v.group(1) if v else ""
                    if kind == "s" and val.isdigit() and int(val) < len(shared):
                        val = shared[int(val)]
                val = unescape(val).strip()
                if val:
                    cells.append(re.sub(r"\s+", " ", val))
            if cells:
                lines.append(" | ".join(cells))
        if lines:
            title = titles[i] if i < len(titles) else f"Аркуш {i + 1}"
            parts.append(f"## {title}\n\n" + "\n".join(lines))
    return "\n\n".join(parts)


def pdf_text(data: bytes) -> str:
    import logging

    from pypdf import PdfReader
    logging.getLogger("pypdf").setLevel(logging.ERROR)   # «wrong pointing object» у кожному другому pdf ПНС
    pages = PdfReader(io.BytesIO(data)).pages
    return "\n\n".join(f"<!-- сторінка {i} -->\n{(p.extract_text() or '').strip()}"
                       for i, p in enumerate(pages, 1))


def pdf_table_text(data: bytes) -> str:
    """Таблиці pdf як рядки з клітинками через « | » — як у xlsx_text.

    Звичайний extract_text рве таблицю тех. карти на окремі числа; режим layout зберігає
    колонки пробілами, тож ріжемо рядок за 2+ пробілами. Потрібно для points (тех. карти ЗІ,
    РПО — у pdf)."""
    import logging

    from pypdf import PdfReader
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    out = []
    for page in PdfReader(io.BytesIO(data)).pages:
        for line in (page.extract_text(extraction_mode="layout") or "").splitlines():
            cells = [c for c in re.split(r"\s{2,}", line.strip()) if c]
            if cells:
                out.append(" | ".join(cells))
    return "\n".join(out)


def extract(path: Path) -> str | None:
    """Текст файлу або None, якщо формат не підтримується чи файл битий."""
    try:
        return extract_bytes(path.suffix, path.read_bytes())
    except OSError:
        return None


def extract_bytes(ext: str, data: bytes) -> str | None:
    ext = ext.lower()
    try:
        if ext == ".docx":
            return docx_text(data)
        if ext == ".pptx":
            return pptx_text(data)
        if ext == ".xlsx":
            return xlsx_text(data)
        if ext == ".pdf":
            return pdf_text(data)
        if ext in (".html", ".htm"):
            return html_to_text(data.decode("utf-8", "replace"))
        if ext in (".txt", ".md", ".csv"):
            return data.decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 — битий чи зашифрований файл: тексту просто немає
        return None
    return None
