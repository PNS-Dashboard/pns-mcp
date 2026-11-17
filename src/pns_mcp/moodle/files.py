"""Файли ПНС: що можна скачати з модуля курсу і як безпечно зберегти це на диск.

Ціль (target) — те, що Claude бачить у course_contents / assignment:
    * посилання на модуль: .../mod/resource|folder|assign|url/view.php?id=N
    * пряме посилання на файл: .../pluginfile.php/...
    * просто cmid ("522617") — тип модуля визначається перебором.

Качаємо лише з самого ПНС (pluginfile.php): сесійні cookie не мають іти на сторонні сайти,
а зовнішні посилання (Wireshark, YouTube…) повертаємо як є — їх відкриває користувач.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

import httpx

from pns_mcp.moodle.assign_page import parse_assign_intro
from pns_mcp.moodle.soup import main_soup

MODULE_TYPES = ("resource", "folder", "assign", "url")
_MODULE_RE = re.compile(r"/mod/(resource|folder|assign|url)/view\.php")
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL", *(f"COM{i}" for i in range(1, 10)),
                 *(f"LPT{i}" for i in range(1, 10))}


class FileError(RuntimeError):
    pass


@dataclass
class Found:
    """Що знайшлося за ціллю: файли ПНС і/або зовнішнє посилання."""
    target: str
    kind: str                      # resource | folder | assign | url | file
    name: str = ""
    files: list[dict] = field(default_factory=list)   # [{"name", "url"}]
    external: str | None = None


# ── пошук файлів ──────────────────────────────────────────────────────────────

def _host(base_url: str) -> str:
    return urlparse(base_url).netloc.lower()


def is_pns_file(url: str, base_url: str) -> bool:
    u = urlparse(url)
    return (u.scheme in ("http", "https") and u.netloc.lower() == _host(base_url)
            and "/pluginfile.php/" in u.path)


def _clean_url(url: str) -> str:
    """Без ?forcedownload=1 тощо — щоб не дублювати один файл."""
    return url.split("?", 1)[0].split("#", 1)[0]


def file_name_from_url(url: str) -> str:
    return unquote(urlparse(url).path.rsplit("/", 1)[-1]) or "file"


def _page_files(html: str, base_url: str) -> list[dict]:
    out, seen = [], set()
    for a in main_soup(html).select('a[href*="pluginfile.php"]'):
        href = _clean_url(a.get("href") or "")
        if not is_pns_file(href, base_url) or href in seen:
            continue
        seen.add(href)
        out.append({"name": file_name_from_url(href), "url": href})
    return out


def _page_title(html: str) -> str:
    soup = main_soup(html)
    h = soup.find(["h1", "h2"])
    return h.get_text(" ", strip=True) if h else ""


def _external_link(html: str, base_url: str) -> str | None:
    soup = main_soup(html)
    host = _host(base_url)
    for sel in (".urlworkaround a", "a"):
        for a in soup.select(sel):
            href = a.get("href") or ""
            if href.startswith("http") and urlparse(href).netloc.lower() != host:
                return href
    return None


def _parse_target(target: str, base_url: str) -> tuple[str, int | None, str | None]:
    """→ (kind, cmid, file_url). kind == "" — тип невідомий (голий cmid)."""
    t = target.strip()
    if t.isdigit():
        return "", int(t), None
    u = urlparse(t if "://" in t else base_url + "/" + t.lstrip("/"))
    if u.netloc.lower() != _host(base_url):
        raise FileError("Це не посилання на ПНС — сторонні сайти не качаю")
    if "/pluginfile.php/" in u.path:
        return "file", None, _clean_url(u.geturl())
    m = _MODULE_RE.search(u.path)
    ids = parse_qs(u.query).get("id")
    if not m or not ids or not ids[0].isdigit():
        raise FileError("Очікую посилання на модуль (resource/folder/assign/url) чи pluginfile.php, або cmid")
    return m.group(1), int(ids[0]), None


def _module(client: httpx.Client, kind: str, cmid: int, base_url: str, target: str) -> Found | None:
    """Файли одного модуля відомого типу. None — модуль не цього типу (для перебору)."""
    path = f"/mod/{kind}/view.php"
    if kind == "resource":
        # Ресурс із показом «завантажити» одразу редіректить на файл — не тягнемо його в пам'ять
        r = client.get(path, params={"id": cmid}, follow_redirects=False)
        loc = r.headers.get("location", "")
        if r.is_redirect and is_pns_file(loc, base_url):
            url = _clean_url(loc)
            return Found(target, kind, file_name_from_url(url), [{"name": file_name_from_url(url), "url": url}])
        if r.is_redirect:
            r = client.get(loc)
    elif kind == "url":
        # «Посилання» з автопереходом редіректить одразу на сторонній сайт — туди не йдемо
        r = client.get(path, params={"id": cmid}, follow_redirects=False)
        loc = r.headers.get("location", "")
        if r.is_redirect and urlparse(loc).netloc and urlparse(loc).netloc.lower() != _host(base_url):
            return Found(target, kind, "", [], loc)
    else:
        r = client.get(path, params={"id": cmid})
    html = r.text
    # Сторінка помилки Moodle («невірний id модуля») має інший body id — так відрізняємо
    # справжній модуль цього типу від промаху під час перебору
    if r.status_code >= 400 or f'id="page-mod-{kind}-view"' not in html:
        return None
    if kind == "assign":
        parsed = parse_assign_intro(html)
        if parsed is None:
            return None
        # лише файли умови від викладача (#intro), не власні здані роботи
        files = [{"name": f["name"], "url": _clean_url(f["url"])} for f in parsed[1]]
        return Found(target, kind, _page_title(html), files)
    if kind == "url":
        return Found(target, kind, _page_title(html), [], _external_link(html, base_url))
    return Found(target, kind, _page_title(html), _page_files(html, base_url))


def find_files(client: httpx.Client, target: str, base_url: str) -> Found:
    kind, cmid, file_url = _parse_target(target, base_url)
    if kind == "file":
        return Found(target, "file", file_name_from_url(file_url), [{"name": file_name_from_url(file_url), "url": file_url}])
    for k in ([kind] if kind else MODULE_TYPES):
        found = _module(client, k, cmid, base_url, target)
        if found is not None:
            return found
    raise FileError(f"Модуль {cmid} не знайдено або це не файл/тека/завдання/посилання")


# ── збереження ────────────────────────────────────────────────────────────────

def safe_name(name: str) -> str:
    """Ім'я файлу, безпечне для Windows/macOS/Linux: без шляхів і заборонених символів."""
    name = _BAD_CHARS.sub("_", name.replace("\\", "/").rsplit("/", 1)[-1]).strip(" .")
    stem = name.split(".", 1)[0].upper()
    if not name or stem in _WIN_RESERVED:
        name = f"_{name or 'file'}"
    return name[:200]


def safe_subdir(base: Path, subdir: str) -> Path:
    """base/subdir, але ніколи не поза base (без абсолютних шляхів і «..»)."""
    parts = [safe_name(p) for p in re.split(r"[\\/]+", subdir or "") if p and p not in (".", "..")]
    target = base.joinpath(*parts).resolve()
    if base.resolve() not in (target, *target.parents):
        raise FileError("subdir виходить за межі теки завантажень")
    return target


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    for i in range(1, 1000):
        p = path.with_name(f"{path.stem} ({i}){path.suffix}")
        if not p.exists():
            return p
    raise FileError(f"Забагато файлів з іменем {path.name}")


def save_file(client: httpx.Client, url: str, dest_dir: Path, base_url: str,
              name: str | None = None, overwrite: bool = False, max_bytes: int = 500 * 2**20) -> dict:
    """Скачати pluginfile.php у dest_dir потоково (через .part). → {"name","path","size"}."""
    if not is_pns_file(url, base_url):
        raise FileError("Качаю лише файли з ПНС (pluginfile.php)")
    dest_dir.mkdir(parents=True, exist_ok=True)
    final = dest_dir / safe_name(name or file_name_from_url(url))
    if not overwrite:
        final = _unique(final)
    part = final.with_name(final.name + ".part")
    size = 0
    try:
        with client.stream("GET", url) as r:
            r.raise_for_status()
            if not is_pns_file(str(r.url), base_url):
                raise FileError("ПНС переадресував не на файл (немає доступу чи сесія завершилась)")
            if r.headers.get("content-type", "").startswith("text/html") and final.suffix.lower() not in (".html", ".htm"):
                raise FileError("Замість файлу ПНС віддав сторінку (немає доступу?)")
            declared = int(r.headers.get("content-length") or 0)
            if declared > max_bytes:
                raise FileError(f"Файл завеликий: {declared // 2**20} МБ (ліміт {max_bytes // 2**20} МБ)")
            with open(part, "wb") as f:
                for chunk in r.iter_bytes(1 << 16):
                    size += len(chunk)
                    if size > max_bytes:
                        raise FileError(f"Файл завеликий (ліміт {max_bytes // 2**20} МБ)")
                    f.write(chunk)
        os.replace(part, final)
    finally:
        if part.exists():
            part.unlink()
    return {"name": final.name, "path": str(final), "size": size}
