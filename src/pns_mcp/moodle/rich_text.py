"""Безпечне оформлення тексту викладача (label, опис секції, умова завдання).

Фронт рендерить результат як HTML, тож це єдиний барʼєр від XSS. Принцип: вхід лише
розбираємо в дерево, а вихід будуємо САМІ з нуля — тільки теги з білого списку, без
атрибутів (крім a[href] з перевіреною схемою), увесь текст екранований. Жодного
регулярного виразу по вхідному HTML-рядку: що б не наплутав парсер, у вихід потрапляє
лише те, що ми самі згенерували. Сирих текстових елементів (script/style/textarea) і
чужих просторів імен (svg/math) у виході не буває, тому екранований текст не може
стати розміткою в браузері."""
from __future__ import annotations

import logging
import re
from html import escape

from bs4 import BeautifulSoup, NavigableString, Tag

_INLINE = {"b", "strong", "i", "em", "u", "s", "a", "br"}
_BLOCK = {"p", "ul", "ol", "li", "h3", "h4", "h5", "h6", "blockquote"}
_RENAME = {"h1": "h4", "h2": "h4"}
# видаляються разом із вмістом
_DROP = {"script", "style", "iframe", "object", "embed", "form", "input", "button", "select",
         "textarea", "svg", "math", "template", "noscript", "link", "meta", "img", "video",
         "audio", "title", "head"}
_CELL = {"td", "th"}                  # розгортаються з пробілом, щоб клітинки не злипались
_A_ATTRS = ' target="_blank" rel="noopener noreferrer nofollow"'
_PHRASING = _INLINE | {"p", "h3", "h4", "h5", "h6"}     # усередині — лише інлайн
_MAX_DEPTH = 64                    # глибше теги не пишемо (лише вміст): і браузеру легше
# невидимі bidi/zero-width: підміняють видимий напрям тексту («fdp.exe» замість «exe.pdf»)
_INVIS = re.compile("[\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")
_EDGE = "".join(map(chr, range(0x21)))                   # пробіл і C0 — браузер обрізає з країв
_SCHEME = re.compile(r"(?:https?|mailto):", re.I)
# керівні символи всередині (зокрема в схемі: «java\tscript:») і лапки/кутові/бектик —
# у справжніх URL їх немає (вони %-кодовані), тож посилання з ними не приймаємо
_BAD_URL = re.compile(r"[\x00-\x1f\x7f-\x9f\"'<>`]")
_LINK = re.compile(
    r"(?P<url>https?://[^\s<>\"'`]+[^\s<>\"'`.,;:!?)\]])"
    r"|(?P<email>[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,})"
    r"|(?<![\w@.])@(?P<nick>[A-Za-z0-9_]{5,32})(?![\w@])"
)
_EMPTY = re.compile(r"(?:\s|<br>)*")
_BR_RUN = re.compile(r"(?:<br>\s*){3,}")
_EDGE_BR = re.compile(r"^(?:\s|<br>)+|(?:\s|<br>)+$")
log = logging.getLogger("pns.sync")


def safe_href(raw: str) -> str | None:
    """href (сутності вже декодував парсер) без невидимих символів і з обрізаними краями;
    None — схема не з білого списку або всередині керівні символи/лапки. Сам URL не
    змінюємо, лише пробіли → %20."""
    href = _INVIS.sub("", raw or "").strip(_EDGE)
    if not _SCHEME.match(href) or _BAD_URL.search(href):
        return None
    return href.replace(" ", "%20")


def _a(href: str, text: str) -> str:
    return f'<a href="{escape(href)}"{_A_ATTRS}>{text}</a>'


def _linkify(text: str) -> str:
    out, pos = [], 0
    for m in _LINK.finditer(text):
        out.append(escape(text[pos:m.start()], quote=False))
        shown = escape(m.group(0), quote=False)
        if m.group("url"):
            out.append(_a(m.group("url"), shown))
        elif m.group("email"):
            out.append(_a("mailto:" + m.group("email"), shown))
        else:
            out.append(_a("https://t.me/" + m.group("nick"), shown))
        pos = m.end()
    out.append(escape(text[pos:], quote=False))
    return "".join(out)


def _has_text(html: str) -> bool:
    return not _EMPTY.fullmatch(re.sub(r"<[^>]*>", "", html.replace("<br>", "")))


def _wrap_tag(name: str):
    return lambda inner: f"<{name}>{inner}</{name}>" if _has_text(inner) else ""


def _wrap_a(href: str):
    return lambda inner: _a(href, inner) if _has_text(inner) else inner


def _wrap_cell(inner: str) -> str:
    return inner + " " if _has_text(inner) else inner


def _write(root: Tag, limit: int) -> str:
    """Обхід без рекурсії (явний стек): глибока вкладеність не дає RecursionError.
    Кадр: [ітератор дітей, готові частини, phrasing, in_a, обгортка(inner) | None, глибина тегів]."""
    left = limit
    stack = [[iter(root.children), [], False, False, None, 0]]
    while True:
        it, parts, phrasing, in_a, wrap, depth = stack[-1]
        child = next(it, None) if left > 0 else None
        if child is None:
            stack.pop()
            inner = "".join(parts)
            out = wrap(inner) if wrap else inner
            if not stack:
                return out
            stack[-1][1].append(out)
            continue
        # лише звичайний текст: коментарі, CDATA, DOCTYPE, PI — підкласи, їх відкидаємо
        if type(child) is NavigableString:
            text = _INVIS.sub("", str(child)).replace("\xa0", " ")[:left]
            left -= len(text.strip()) and len(text)
            parts.append(escape(text, quote=False) if in_a else _linkify(text))
            continue
        if not isinstance(child, Tag):
            continue
        name = (child.name or "").lower()
        if ":" in name or name in _DROP:            # svg:…, math:… та небезпечні — з вмістом
            continue
        name = _RENAME.get(name, name)
        if name == "br":
            parts.append("<br>")
            continue
        kids = iter(child.children)
        deep = depth >= _MAX_DEPTH
        if name == "a":
            href = None if in_a or deep else safe_href(child.get("href") or "")
            stack.append([kids, [], True, in_a or href is not None,
                          _wrap_a(href) if href else None, depth + bool(href)])
        # блок усередині абзацу/заголовка/інлайну браузер розірвав би по-своєму — розгортаємо
        elif not deep and (name in _INLINE or (name in _BLOCK and not phrasing)):
            stack.append([kids, [], phrasing or name in _PHRASING, in_a, _wrap_tag(name), depth + 1])
        else:                                          # невідомий тег (або задовго) — лише вміст
            stack.append([kids, [], phrasing, in_a, _wrap_cell if name in _CELL else None, depth])


def sanitize_html(fragment: str, limit_chars: int = 4000) -> str:
    """HTML викладача → безпечний HTML з білого списку; не більше limit_chars символів
    тексту (теги закриваються самі, бо вихід серіалізуємо з дерева). Порожньо → ""."""
    if not fragment:
        return ""
    try:
        out = _write(BeautifulSoup(fragment, "html.parser"), limit_chars)
    except Exception:  # noqa: BLE001 — один дивний фрагмент не валить синк курсу
        log.warning("rich_text: збій санітайзера, віддаємо плейн-текст (%d симв.)", len(fragment))
        # ponytail: грубе вирізання тегів, але вихід повністю екранований — розмітки в ньому немає
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]*>", " ", fragment)).strip()[:limit_chars]
        return escape(text, quote=False)
    out = _EDGE_BR.sub("", _BR_RUN.sub("<br>", out))
    return out if _has_text(out) else ""
