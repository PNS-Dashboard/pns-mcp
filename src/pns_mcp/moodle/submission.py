"""Здача робіт у завдання ПНС (mod/assign, плагін «Відповідь у вигляді файлу»).

Як це робить сам браузер, крок за кроком:
    1. GET  view.php?id=N&action=editsubmission — форма з чернеткою файлів (draft itemid),
       ліміти (maxbytes, maxfiles, accepted_types) і id репозиторію «Завантажити файл».
    2. POST repository/draftfiles_ajax.php?action=delete — прибрати старі файли з чернетки
       (у режимі replace; чернетка спочатку містить уже здані файли).
    3. POST repository/repository_ajax.php?action=upload — покласти нові файли в чернетку.
       До кроку 4 викладач нічого не бачить.
    4. POST view.php (action=savesubmission) — «Зберегти»: чернетка стає відповіддю.
    5. Якщо в завданні ввімкнено «Надіслати на оцінювання» — окремий крок підтвердження
       (action=submit → confirmsubmit). Робиться лише з finalize=True.

ВАЖЛИВО: «прикріпити файл без здачі» в ПНС неможливо. Є два типи завдань:
    • з чернетками (submissiondrafts=1): після кроку 4 статус «Чернетка (не надіслано)»,
      викладач роботу не оцінює, поки не виконано крок 5;
    • без чернеток (як навчальні проєкти АСД): після кроку 4 статус одразу «Здано на оцінення»,
      кроку 5 немає, finalize нічого не змінює.
До першого збереження відрізнити їх за сторінкою не можна — тому confirm=True треба вважати
справжньою здачею, а тип завдання читати з submission_state() після збереження.
"""
from __future__ import annotations

import json
import mimetypes
import re
from dataclasses import dataclass, field
from pathlib import Path

import httpx
from bs4 import BeautifulSoup

from pns_mcp.moodle.assign_page import parse_assign_intro
from pns_mcp.moodle.soup import main_soup


class SubmitError(RuntimeError):
    pass


@dataclass
class EditForm:
    fields: dict[str, str]           # приховані поля форми (sesskey, id, userid, action, itemid…)
    itemid: int
    client_id: str
    ctx_id: int
    upload_repo: int
    maxbytes: int                    # 0 — без обмеження
    maxfiles: int                    # -1 — без обмеження
    accepted_types: list[str]
    draft_files: list[str]           # що вже лежить у чернетці (= здані файли)
    author: str
    unsupported: list[str] = field(default_factory=list)   # інші типи відповіді (онлайн-текст…)


# ── читання ───────────────────────────────────────────────────────────────────

def status(client: httpx.Client, cmid: int) -> dict:
    """Таблиця «Статус відповіді» + здані файли + чи можна зараз здавати/редагувати."""
    r = client.get("/mod/assign/view.php", params={"id": cmid})
    r.raise_for_status()
    if 'id="page-mod-assign-view"' not in r.text:
        raise SubmitError(f"{cmid} — не сторінка завдання або немає доступу")
    soup = main_soup(r.text)
    title = soup.find(["h1", "h2"])
    rows: dict[str, str] = {}
    files: list[str] = []
    # «Статус відповіді» і окремо «Відгук» (оцінка, хто й коли оцінив) — різні блоки
    for tr in soup.select(".submissionstatustable tr, .feedback tr"):
        th, td = tr.find("th"), tr.find("td")
        if not th or not td:
            continue
        key = th.get_text(" ", strip=True)
        if key.startswith("Коментарі"):
            continue
        rows[key] = td.get_text(" ", strip=True)
        for a in td.select('a[href*="assignsubmission_file"]'):
            files.append(a.get_text(strip=True))
    actions = []
    for form in soup.select("form"):
        act = form.select_one('input[name="action"]')
        btn = form.select_one('button, input[type="submit"]')
        if act and act.get("value") in ("editsubmission", "submit"):
            actions.append({"action": act["value"], "label": btn.get_text(" ", strip=True) if btn else ""})
    rules, task_files = parse_assign_intro(r.text) or ("", [])
    return {
        "cmid": cmid,
        "name": title.get_text(" ", strip=True) if title else "",
        "rules": rules if len(rules) <= 600 else rules[:600] + "… (повністю — assignment)",
        "task_files": [f["name"] for f in task_files],
        "status": rows,
        "submitted_files": files,
        "can_edit": any(a["action"] == "editsubmission" for a in actions),
        "needs_finalize": any(a["action"] == "submit" for a in actions),
        "actions": actions,
    }


def submission_state(rows: dict[str, str]) -> str:
    """Стан відповіді за рядком «Статус роботи»: 'none' (спроб немає), 'draft' (чернетка,
    викладач ще не бачить як здане) або 'submitted' (здано на оцінення)."""
    text = rows.get("Статус роботи", "").lower()
    if "чернетк" in text:
        return "draft"
    if "здано" in text or "надісл" in text:
        return "submitted"
    return "none"


def _filemanager_options(html: str) -> dict:
    marker = "M.form_filemanager.init(Y, "
    i = html.find(marker)
    if i < 0:
        raise SubmitError("У формі немає поля для файлів — завдання не приймає файли?")
    obj, _ = json.JSONDecoder().raw_decode(html[i + len(marker):])
    return obj


def edit_form(client: httpx.Client, cmid: int) -> EditForm:
    r = client.get("/mod/assign/view.php", params={"id": cmid, "action": "editsubmission"})
    if r.status_code == 404 or 'name="_qf__mod_assign_submission_form"' not in r.text:
        raise SubmitError("Здавати зараз не можна: термін минув, роботу заблоковано або вже оцінено")
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "lxml")
    form = soup.find("input", attrs={"name": "_qf__mod_assign_submission_form"}).find_parent("form")
    fields = {i["name"]: i.get("value", "") for i in form.select('input[type="hidden"][name]')}
    opts = _filemanager_options(r.text)
    m = re.search(r'"(\d+)":\{"id":"\d+","name":"[^"]*","type":"upload"', r.text)
    if not m:
        raise SubmitError("Не знайшов репозиторій «Завантажити файл» у формі")
    unsupported = sorted({n.split("[")[0] for n in (t.get("name", "") for t in form.select("textarea, select"))
                          if n and not n.startswith(("files_", "message_"))})
    return EditForm(
        fields=fields,
        itemid=int(opts["itemid"]),
        client_id=str(opts["client_id"]),
        ctx_id=int(opts["context"]["id"]),
        upload_repo=int(m.group(1)),
        maxbytes=int(opts.get("maxbytes") or 0),
        maxfiles=int(opts.get("maxfiles") or -1),
        accepted_types=[t for t in opts.get("accepted_types") or [] if t and t != "*"],
        draft_files=[f.get("filename", "") for f in opts.get("list") or [] if f.get("type") != "folder"],
        author=str(opts.get("author") or ""),
        unsupported=unsupported,
    )


# ── перевірка локальних файлів ────────────────────────────────────────────────

def check_files(paths: list[str], form: EditForm, mode: str) -> tuple[list[dict], list[str]]:
    """→ ([{name, path, size}], [проблеми]). Порожній список проблем — можна здавати."""
    problems, local = [], []
    for raw in paths:
        p = Path(raw).expanduser()
        if not p.is_file():
            problems.append(f"Файл не знайдено: {raw}")
            continue
        size = p.stat().st_size
        local.append({"name": p.name, "path": str(p.resolve()), "size": size})
        if form.maxbytes and size > form.maxbytes:
            problems.append(f"{p.name}: {size / 2**20:.1f} МБ, а ліміт {form.maxbytes / 2**20:.0f} МБ")
        if form.accepted_types and not any(p.name.lower().endswith(t.lower()) for t in form.accepted_types
                                           if t.startswith(".")):
            problems.append(f"{p.name}: тип не дозволений (можна: {', '.join(form.accepted_types)})")
    names = [f["name"] for f in local]
    if len(set(n.lower() for n in names)) != len(names):
        problems.append("Два файли з однаковим іменем")
    total = len(local) + (len(form.draft_files) if mode == "add" else 0)
    if form.maxfiles > 0 and total > form.maxfiles:
        problems.append(f"Буде {total} файл(и), а завдання приймає максимум {form.maxfiles}"
                        + (" — спробуй mode=\"replace\"" if mode == "add" else ""))
    if mode == "add":
        clash = {n.lower() for n in names} & {n.lower() for n in form.draft_files}
        if clash:
            problems.append(f"Вже здано файл з таким іменем: {', '.join(sorted(clash))} — використай mode=\"replace\"")
    if not local and not problems:
        problems.append("Немає жодного файлу для здачі")
    return local, problems


# ── запис ─────────────────────────────────────────────────────────────────────

def _json(r: httpx.Response, what: str) -> dict:
    r.raise_for_status()
    try:
        data = r.json()
    except ValueError as e:
        raise SubmitError(f"{what}: ПНС відповів не JSON (сесія завершилась?)") from e
    if isinstance(data, dict) and data.get("error"):
        raise SubmitError(f"{what}: {data['error']}")
    return data


def _clear_draft(client: httpx.Client, form: EditForm) -> None:
    for name in form.draft_files:
        _json(client.post("/repository/draftfiles_ajax.php", params={"action": "delete"}, data={
            "sesskey": form.fields["sesskey"], "client_id": form.client_id, "itemid": form.itemid,
            "filepath": "/", "filename": name,
        }), f"Видалення {name} з чернетки")


def _upload(client: httpx.Client, form: EditForm, path: str, name: str) -> None:
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    with open(path, "rb") as fh:
        _json(client.post("/repository/repository_ajax.php", params={"action": "upload"}, data={
            "sesskey": form.fields["sesskey"], "repo_id": form.upload_repo, "itemid": form.itemid,
            "ctx_id": form.ctx_id, "client_id": form.client_id, "savepath": "/", "title": name,
            "author": form.author, "license": "allrightsreserved", "overwrite": 1,
            "maxbytes": form.maxbytes or -1, "areamaxbytes": -1,
        }, files={"repo_upload_file": (name, fh, mime)}, timeout=300), f"Завантаження {name}")


def _save(client: httpx.Client, form: EditForm) -> None:
    data = dict(form.fields)
    data["submitbutton"] = "Зберегти"
    r = client.post("/mod/assign/view.php", data=data)
    r.raise_for_status()
    if 'name="_qf__mod_assign_submission_form"' in r.text:
        err = main_soup(r.text).select_one(".error, .invalid-feedback, .alert-danger")
        raise SubmitError("ПНС не прийняв форму" + (f": {err.get_text(' ', strip=True)}" if err else ""))


def _finalize(client: httpx.Client, cmid: int, accept_statement: bool) -> None:
    r = client.get("/mod/assign/view.php", params={"id": cmid, "action": "submit"})
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "lxml")
    act = soup.find("input", attrs={"name": "action", "value": "confirmsubmit"})
    if act is None:
        raise SubmitError("Не знайшов форму підтвердження «Надіслати на оцінювання»")
    form = act.find_parent("form")
    data = {i["name"]: i.get("value", "") for i in form.select('input[type="hidden"][name]')}
    if form.select_one('input[name="submissionstatement"]'):
        if not accept_statement:
            stmt = form.find(string=re.compile(r"\w")) or ""
            raise SubmitError("Завдання вимагає погодитись із заявою про авторство — "
                              f"потрібен accept_statement=True. Текст: {str(stmt).strip()[:300]}")
        data["submissionstatement"] = "1"
    btn = form.select_one('input[type="submit"][name]')
    if btn:
        data[btn["name"]] = btn.get("value", "")
    client.post("/mod/assign/view.php", data=data).raise_for_status()


def submit(client: httpx.Client, cmid: int, form: EditForm, local: list[dict], mode: str,
           finalize: bool, accept_statement: bool) -> None:
    if mode == "replace":
        _clear_draft(client, form)
    for f in local:
        _upload(client, form, f["path"], f["name"])
    _save(client, form)
    if finalize:
        _finalize(client, cmid, accept_statement)
