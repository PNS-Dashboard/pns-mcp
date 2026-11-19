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

TEXT_TYPES = (".docx", ".pptx", ".pdf", ".txt", ".md", ".html", ".htm", ".csv")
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


def pdf_text(data: bytes) -> str:
    import logging

    from pypdf import PdfReader
    logging.getLogger("pypdf").setLevel(logging.ERROR)   # «wrong pointing object» у кожному другому pdf ПНС
    pages = PdfReader(io.BytesIO(data)).pages
    return "\n\n".join(f"<!-- сторінка {i} -->\n{(p.extract_text() or '').strip()}"
                       for i, p in enumerate(pages, 1))


def extract(path: Path) -> str | None:
    """Текст файлу або None, якщо формат не підтримується чи файл битий."""
    ext = path.suffix.lower()
    try:
        data = path.read_bytes()
        if ext == ".docx":
            return docx_text(data)
        if ext == ".pptx":
            return pptx_text(data)
        if ext == ".pdf":
            return pdf_text(data)
        if ext in (".html", ".htm"):
            return html_to_text(data.decode("utf-8", "replace"))
        if ext in (".txt", ".md", ".csv"):
            return data.decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 — битий чи зашифрований файл: тексту просто немає
        return None
    return None
