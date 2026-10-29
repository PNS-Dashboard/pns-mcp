"""Сторінка завдання Moodle: /mod/assign/view.php?id=… — умова й файли з #intro."""
from __future__ import annotations

from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup

from pns_mcp.moodle.rich_text import sanitize_html

_HOST = "https://pns.hneu.edu.ua/pluginfile.php/"


def _file_name(text: str, href: str) -> str:
    """Текст посилання, якщо є; інакше ім'я файлу з URL (текст = сам URL або порожній)."""
    if text and not text.startswith("http"):
        return text
    return unquote(urlsplit(href).path.rsplit("/", 1)[-1])


def parse_assign_intro(html: str) -> tuple[str, list[dict], str] | None:
    """(текст ≤ 600, [{"name","url"}], санітизований HTML умови) з блоку #intro. HTML — лише
    з .no-overflow: блок файлів (#assign_files_tree…) поруч, у нього не потрапляє. None — не та сторінка: без #intro
    (логін, редирект, повідомлення ПНС — вони теж 200 з h2). Завдання без опису все одно
    має порожній #intro → ("", [], "")."""
    soup = BeautifulSoup(html, "html.parser")
    intro = soup.select_one("#intro")
    if intro is None:
        return None

    node = intro.select_one(".no-overflow")
    text = node.get_text(" ", strip=True) if node else ""
    text = text[:600]
    rich = sanitize_html(node.decode_contents()) if node else ""

    files = []
    seen = set()
    for a in intro.select("a[href*='pluginfile.php']"):
        href = a.get("href") or ""
        if not href.startswith(_HOST):
            continue
        if href in seen:
            continue
        seen.add(href)
        files.append({"name": _file_name(a.get_text(strip=True), href), "url": href})
    return text, files, rich
