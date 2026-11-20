"""Тести ПНС (mod/quiz): відкрити, прочитати питання, зберегти відповіді, завершити.

Як це робить браузер, крок за кроком:
    1. GET  view.php?id=CMID — спроби, обмеження в часі, кнопка «Почати тестування» (форма
       startattempt.php). Якщо є обмеження в часі чи пароль — ще й форма
       mod_quiz_preflight_form (у браузері це модальне вікно «Почати спробу»).
    2. POST startattempt.php (cmid, sesskey [+ поля preflight-форми]) → редирект на
       attempt.php?attempt=A&cmid=CMID. З цієї миті йде таймер, і спробу не скасувати.
       Незавершена спроба — та сама кнопка («Продовжити останню спробу») веде в неї.
    3. GET  attempt.php?attempt=A&cmid=CMID&page=N — сторінка питань, форма #responseform
       (processattempt.php): attempt, thispage, nextpage, timeup, sesskey, slots + поля
       питань q<usage>:<slot>_… (sequencecheck, answer, choiceN, subN, pN).
    4. POST processattempt.php з полями сторінки й nextpage — зберегти відповіді сторінки.
    5. GET  summary.php?attempt=A — стан кожного питання; POST processattempt.php з
       finishattempt=1 — «Відправити все та завершити». Після цього нічого не змінити.

Питання розбираються не за типом Moodle, а за елементами форми: радіокнопки (одна відповідь,
так/ні), галочки (кілька відповідей), випадні списки (відповідність, пропуски), текстові
поля (коротка відповідь, число, есе). Так працює і з типами, яких тут ніхто не бачив.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import unquote

import httpx
from bs4 import BeautifulSoup, Tag

from pns_mcp.moodle.soup import main_soup


class QuizError(RuntimeError):
    pass


# ── моделі ────────────────────────────────────────────────────────────────────

@dataclass
class Option:
    key: str          # «a», «b»… — як на екрані; для списків — порядковий номер «1», «2»…
    label: str        # текст варіанта
    value: str        # що піде у форму
    name: str = ""    # для галочок у кожного варіанта своє поле


@dataclass
class Control:
    kind: str                     # radio / checkbox / select / text
    name: str                     # поле форми (для checkbox — порожнє, див. Option.name)
    label: str = ""               # підпитання (рядок відповідності) або підпис поля
    options: list[Option] = field(default_factory=list)
    images: list[dict] = field(default_factory=list)
    current: Any = None           # що вже збережено: key / [keys] / текст варіанта / текст


@dataclass
class Question:
    number: str                   # як на екрані: «1», «2»… (інформаційні блоки — «i»)
    slot: int
    page: int
    qtype: str                    # клас Moodle: multichoice, truefalse, match, shortanswer…
    state: str                    # «Відповіді ще не було», «Відповідь збережено»…
    text: str
    images: list[dict] = field(default_factory=list)
    controls: list[Control] = field(default_factory=list)
    hidden: dict[str, str] = field(default_factory=dict)   # sequencecheck, нулі галочок…
    prefix: str = ""              # усі поля питання починаються з q<usage>:<slot>_


@dataclass
class AttemptPage:
    attempt: int
    cmid: int
    page: int
    pages: int
    time_left: int | None         # секунд до кінця; None — без обмеження в часі
    action: str
    form: dict[str, str]          # службові поля #responseform (attempt, thispage, sesskey…)
    questions: list[Question]
    nav: list[dict]               # навігація тесту: {number, page, state}
    current: dict[str, str] = field(default_factory=dict)   # уся форма, як її надіслав би браузер


# ── дрібниці ──────────────────────────────────────────────────────────────────

def _text(el: Tag | None) -> str:
    if el is None:
        return ""
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()


def _norm(s: str) -> str:
    """Для порівняння варіантів: регістр, лапки, тире, пробіли й крапка в кінці не важать."""
    s = unicodedata.normalize("NFKC", s).casefold()
    s = re.sub(r"[\"'“”„«»‘’`]", "", s)
    s = re.sub(r"[‐-―−]", "-", s)
    return re.sub(r"\s+", " ", s).strip(" .;:")


def _images(el: Tag | None) -> list[dict]:
    out = []
    for img in (el.select("img") if el else []):
        src = img.get("src") or ""
        if not src or "/theme/image.php" in src or src.startswith("data:"):
            continue                                   # іконки теми, не вміст питання
        name = unquote(src.split("?")[0].rsplit("/", 1)[-1])
        out.append({"url": src, "name": name, "alt": (img.get("alt") or "").strip()})
    return out


_ANSWERNUMBER = re.compile(r"^\s*([a-zа-яіїєґ0-9]{1,2})[.)]\s+", re.I)


def _choice_label(soup: Tag, inp: Tag) -> tuple[str, str]:
    """→ (key, label). Moodle 4: підпис у елементі aria-labelledby; старіші — <label for>."""
    lab: Tag | None = None
    ref = inp.get("aria-labelledby")
    if ref:
        lab = soup.find(id=ref.split()[0])
    if lab is None and inp.get("id"):
        lab = soup.find("label", attrs={"for": inp["id"]})
    if lab is None:
        lab = inp.parent
    num = lab.select_one(".answernumber") if lab else None
    key = _text(num).rstrip(".)") if num else ""
    label = _text(lab)
    if num:
        label = label[len(_text(num)):].strip() if label.startswith(_text(num)) else label
    elif (m := _ANSWERNUMBER.match(label)):
        key, label = m.group(1), label[m.end():]
    return key.lower(), label


# ── розбір сторінки спроби ────────────────────────────────────────────────────

_Q_ID = re.compile(r"question-(\d+)-(\d+)")
_TIMER = re.compile(r"M\.mod_quiz\.timer\.init\(\s*Y\s*,\s*(-?\d+)")
_PAGE_OF = re.compile(r"(?:сторінка|страница|page)\s+(\d+)\s+(?:з|из|of)\s+(\d+)", re.I)


def _parse_question(que: Tag, page: int) -> Question:
    m = _Q_ID.search(que.get("id", ""))
    slot = int(m.group(2)) if m else 0
    classes = que.get("class") or []
    qtype = classes[1] if len(classes) > 1 else ""
    number = _text(que.select_one(".info .qno")) or ("i" if qtype == "description" else str(slot))
    formulation = que.select_one(".formulation") or que
    qtext = formulation.select_one(".qtext")
    hidden = {i["name"]: i.get("value", "") for i in que.select('input[type="hidden"][name]')
              if i["name"].startswith("q")}
    controls: list[Control] = []

    # випадні списки: відповідність (рядок таблиці — підпитання) і пропуски в тексті
    for sel in formulation.select("select[name]"):
        row = sel.find_parent("tr")
        cell = row.select_one("td.text") if row else None
        label = _text(cell) if cell else _text(formulation.find("label", attrs={"for": sel.get("id")}))
        opts, current = [], None
        for o in sel.select("option"):
            v = o.get("value", "")
            if v in ("", "0"):                         # «Обрати...» / порожній пропуск
                continue
            opts.append(Option(key=str(len(opts) + 1), label=_text(o), value=v))
            if o.has_attr("selected"):
                current = _text(o)
        controls.append(Control("select", sel["name"], label, opts, _images(cell), current))

    # радіокнопки: група за name; «Очистити мій вибір» (value=-1) — не варіант
    radios: dict[str, Control] = {}
    for inp in formulation.select('input[type="radio"][name]'):
        if inp.get("value") == "-1":
            continue
        c = radios.get(inp["name"])
        if c is None:
            c = radios[inp["name"]] = Control("radio", inp["name"])
            controls.append(c)
        key, label = _choice_label(formulation, inp)
        c.options.append(Option(key or "abcdefghijklmnopqrstuvwxyz"[len(c.options)], label, inp.get("value", "")))
        if inp.has_attr("checked"):
            c.current = c.options[-1].key

    # галочки: кожен варіант — окреме поле choiceN=1 (а приховане choiceN=0 — «не обрано»)
    boxes = [i for i in formulation.select('input[type="checkbox"][name]')]
    if boxes:
        c = Control("checkbox", "")
        for inp in boxes:
            key, label = _choice_label(formulation, inp)
            c.options.append(Option(key or "abcdefghijklmnopqrstuvwxyz"[len(c.options)], label,
                                    inp.get("value", "1"), inp["name"]))
        c.current = [o.key for o, i in zip(c.options, boxes) if i.has_attr("checked")]
        controls.append(c)

    # текстові поля й есе
    for inp in formulation.select('input[type="text"][name], input:not([type])[name], textarea[name]'):
        if not inp["name"].startswith("q"):
            continue
        lab = formulation.find("label", attrs={"for": inp.get("id")}) if inp.get("id") else None
        cur = inp.get_text() if inp.name == "textarea" else inp.get("value", "")
        controls.append(Control("text", inp["name"], _text(lab), current=cur or None))

    seq = next((n for n in hidden if n.endswith(":sequencecheck")), "")
    return Question(number=number, slot=slot, page=page, qtype=qtype,
                    state=_text(que.select_one(".info .state")), text=_text(qtext),
                    images=_images(qtext), controls=controls, hidden=hidden,
                    prefix=seq[:-len(":sequencecheck")] if seq else "")


def _serialize(form: Tag) -> dict[str, str]:
    """Форма так, як її надіслав би браузер: приховані поля, обрані радіо й галочки,
    обрані пункти списків, текст. Потрібно, щоб збереження однієї відповіді не стерло
    інші: питання, полів якого немає в запиті, Moodle вважає «відповідь прибрано»."""
    data: dict[str, str] = {}
    for el in form.select("input[name], select[name], textarea[name]"):
        name, kind = el["name"], (el.get("type") or "text").lower()
        if el.has_attr("disabled") or kind in ("submit", "button", "image", "file", "reset"):
            continue
        if el.name == "select":
            opt = el.select_one("option[selected]")
            data[name] = opt.get("value", "") if opt else ""
        elif el.name == "textarea":
            data[name] = el.get_text()
        elif kind in ("radio", "checkbox"):
            if el.has_attr("checked"):
                data[name] = el.get("value", "on")
        else:
            data[name] = el.get("value", "")
    return data


def parse_attempt_page(html: str) -> AttemptPage:
    soup = BeautifulSoup(html, "lxml")
    form = soup.find("form", id="responseform")
    if form is None:
        notice = main_soup(html).select_one(".alert, .errorbox, .box.generalbox, [role=alert]")
        raise QuizError("Це не сторінка спроби тесту"
                        + (f": {_text(notice)[:300]}" if notice else " (спробу завершено чи немає доступу)"))
    fields = {i["name"]: i.get("value", "") for i in form.select('input[type="hidden"][name]')
              if not i["name"].startswith("q")}
    page = int(fields.get("thispage") or 0)
    action = form.get("action") or "/mod/quiz/processattempt.php"
    cmid = int(m.group(1)) if (m := re.search(r"cmid=(\d+)", action + " " + html)) else 0

    nav, pages = [], 0
    for a in soup.select(".qn_buttons .qnbutton, #mod_quiz_navblock .qnbutton"):
        p = a.get("data-quiz-page")
        if p is None or not p.lstrip("-").isdigit():
            continue
        pages = max(pages, int(p) + 1)
        # «<span class=accesshide>Питання </span>1<span class=accesshide>…</span>» — номер без підказок
        num = "".join(t for t in a.find_all(string=True, recursive=False)).strip() or _text(a)
        nav.append({"number": num, "page": int(p), "state": (a.get("title") or "").strip()})
    if not pages and (m := _PAGE_OF.search(_text(soup.find("title")))):
        pages = int(m.group(2))
    t = _TIMER.search(html)
    return AttemptPage(
        attempt=int(fields.get("attempt") or 0), cmid=cmid, page=page, pages=pages or page + 1,
        time_left=int(t.group(1)) if t else None, action=action, form=fields,
        questions=[_parse_question(q, page) for q in form.select(".que")],
        nav=nav, current=_serialize(form),
    )


# ── відповідь → поля форми ────────────────────────────────────────────────────

def _pick(options: list[Option], want: Any, allow_key: bool = True) -> Option:
    w = str(want).strip()
    if allow_key:
        k = w.lower().rstrip(".)")
        hit = [o for o in options if o.key == k]
        if len(hit) == 1:
            return hit[0]
    n = _norm(w)
    for test in (lambda o: _norm(o.label) == n,
                 lambda o: _norm(o.label).startswith(n),
                 lambda o: n in _norm(o.label)):
        hit = [o for o in options if test(o)]
        if len(hit) == 1:
            return hit[0]
        if len(hit) > 1:
            raise QuizError(f"«{w}» підходить до кількох варіантів: " + "; ".join(o.label for o in hit))
    raise QuizError(f"Немає варіанта «{w}». Є: " + "; ".join(f"{o.key}) {o.label}" for o in options))


def _split_many(answer: Any, options: list[Option]) -> list[str]:
    if isinstance(answer, (list, tuple)):
        return [str(a) for a in answer]
    s = str(answer).strip()
    keys = {o.key for o in options}
    if s and all(ch in keys for ch in s.lower()):        # «acd»
        return list(s.lower())
    return [p for p in re.split(r"\s*[,;\n]\s*", s) if p]


def fields_for(q: Question, answer: Any) -> dict[str, str]:
    """Поля форми для однієї відповіді. answer:
      - одна відповідь / так-ні — літера («c») або текст варіанта;
      - кілька відповідей — «acd», «a, c, d» або список літер чи текстів;
      - відповідність, пропуски — список текстів варіантів, по одному на рядок, у порядку рядків;
      - текстова чи числова відповідь — рядок.
    Кілька різних полів в одному питанні (рідко) — список, по елементу на поле."""
    if not q.controls:
        raise QuizError(f"Питання {q.number}: немає полів для відповіді")
    data = dict(q.hidden)
    selects = [c for c in q.controls if c.kind == "select"]
    if selects and len(selects) == len(q.controls):
        items = answer if isinstance(answer, (list, tuple)) else [p for p in re.split(r"\s*[;\n|]\s*", str(answer)) if p]
        if len(items) != len(selects):
            raise QuizError(f"Питання {q.number}: треба {len(selects)} відповідей (по одній на рядок), а дано {len(items)}")
        for c, want in zip(selects, items):
            data[c.name] = _pick(c.options, want, allow_key=False).value
        return data
    if len(q.controls) > 1:
        if not isinstance(answer, (list, tuple)) or len(answer) != len(q.controls):
            raise QuizError(f"Питання {q.number}: {len(q.controls)} поля — дай список з {len(q.controls)} відповідей")
        parts = list(zip(q.controls, answer))
    else:
        parts = [(q.controls[0], answer)]
    for c, want in parts:
        if c.kind == "radio":
            if isinstance(want, (list, tuple)):
                if len(want) != 1:
                    raise QuizError(f"Питання {q.number}: тут одна відповідь, а дано {len(want)}")
                want = want[0]
            data[c.name] = _pick(c.options, want).value
        elif c.kind == "checkbox":
            chosen = {_pick(c.options, w).name for w in _split_many(want, c.options)}
            if not chosen:
                raise QuizError(f"Питання {q.number}: не обрано жодного варіанта")
            for o in c.options:
                if o.name in chosen:
                    data[o.name] = o.value
        elif c.kind == "select":
            data[c.name] = _pick(c.options, want, allow_key=False).value
        else:
            data[c.name] = str(want)
            fmt = c.name + "format"
            if fmt in q.hidden:                         # есе: текст без редактора
                data[fmt] = q.hidden[fmt]
    return data


# ── для агента ────────────────────────────────────────────────────────────────

def question_view(q: Question) -> dict:
    """Питання так, як його треба показати агенту: текст, варіанти з літерами, формат відповіді."""
    out: dict[str, Any] = {"number": q.number, "page": q.page, "type": q.qtype, "state": q.state, "text": q.text}
    if q.images:
        out["images"] = q.images
    kinds = {c.kind for c in q.controls}
    if not q.controls:
        out["answer_format"] = "без відповіді (інформаційний блок)"
    elif kinds == {"select"}:
        out["rows"] = [{"row": c.label, **({"images": c.images} if c.images else {})} for c in q.controls]
        out["choices"] = [o.label for o in q.controls[0].options]
        out["answer_format"] = f"список із {len(q.controls)} текстів із choices — по одному на рядок, у порядку rows"
        cur = [c.current for c in q.controls]
        if any(cur):
            out["saved"] = cur
    else:
        for c in q.controls:
            if c.options:
                out["options"] = [f"{o.key}) {o.label}" for o in c.options]
        if kinds == {"radio"}:
            out["answer_format"] = "одна літера (напр. «c»)"
        elif kinds == {"checkbox"}:
            out["answer_format"] = "одна або кілька літер (напр. «acd»)"
        elif kinds == {"text"}:
            out["answer_format"] = "текст або число"
        else:
            out["answer_format"] = f"список із {len(q.controls)} відповідей, по одній на поле"
        cur = [c.current for c in q.controls if c.current not in (None, "", [])]
        if cur:
            out["saved"] = cur[0] if len(cur) == 1 else cur
    return out


# ── інформація про тест ───────────────────────────────────────────────────────

def parse_view(html: str) -> dict:
    soup = main_soup(html)
    title = soup.find(["h2", "h1"])
    info = [_text(p) for p in soup.select(".quizinfo p")]
    attempts: list[dict] = []
    table = soup.select_one("table.quizattemptsummary")
    if table:
        heads = [_text(th) for th in table.select("thead th")]
        for tr in table.select("tbody tr"):
            cells = tr.select("td")
            row = {heads[i] if i < len(heads) else str(i): _text(td) for i, td in enumerate(cells)}
            if (a := tr.select_one('a[href*="attempt="]')):
                row["attempt"] = int(re.search(r"attempt=(\d+)", a["href"]).group(1))
            attempts.append(row)
    box = soup.select_one(".quizattempt")
    messages = [_text(p) for p in box.select("p")] if box else []
    start = None
    for f in soup.select('form[action*="startattempt.php"]'):
        if f.get("id") == "mod_quiz_preflight_form":
            continue
        btn = f.select_one("button, input[type=submit]")
        start = {"label": _text(btn) or (btn.get("value", "") if btn else ""),
                 "fields": {i["name"]: i.get("value", "") for i in f.select('input[type="hidden"][name]')}}
    pre = soup.find("form", id="mod_quiz_preflight_form")
    preflight = None
    if pre is not None:
        btn = pre.select_one('input[type=submit][name="submitbutton"]')
        preflight = {
            "fields": {i["name"]: i.get("value", "") for i in pre.select('input[type="hidden"][name]')},
            "submit": btn.get("value", "") if btn else "",
            "needs_password": pre.select_one('input[name="quizpassword"]') is not None,
            "text": _text(pre.select_one(".form-control-static, .fcontainer")),
        }
    limit = next((p.split(":", 1)[1].strip() for p in info if p.lower().startswith(("обмеження в часі", "time limit"))), "")
    allowed = next((p.split(":", 1)[1].strip() for p in info if p.lower().startswith(("кількість дозволених спроб", "attempts allowed"))), "")
    grade = next((_text(e) for e in soup.select("#feedback h3, .quizgradefeedback, h3")
                  if "оцінка" in _text(e).lower() or "grade" in _text(e).lower()), "")
    return {
        "name": _text(title),
        "info": info,
        "time_limit": limit,
        "attempts_allowed": allowed,
        "attempts": attempts,
        "messages": messages,
        "final_grade": grade,
        "can_start": bool(start) and "продовжити" not in (start or {}).get("label", "").lower(),
        "can_continue": bool(start) and "продовжити" in (start or {}).get("label", "").lower(),
        "start": start,
        "preflight": preflight,
    }


def view(client: httpx.Client, cmid: int) -> dict:
    r = client.get("/mod/quiz/view.php", params={"id": cmid})
    r.raise_for_status()
    if "page-mod-quiz-view" not in r.text and "quizinfo" not in r.text:
        raise QuizError(f"{cmid} — не сторінка тесту або немає доступу")
    return {"cmid": cmid, **parse_view(r.text)}


# ── дії ───────────────────────────────────────────────────────────────────────

def start(client: httpx.Client, cmid: int, password: str = "") -> int:
    """Почати (або продовжити незавершену) спробу → id спроби. Таймер іде з цієї миті."""
    v = view(client, cmid)
    if not v["start"]:
        raise QuizError("Почати тест зараз не можна: " + ("; ".join(v["messages"]) or "немає кнопки старту"))
    data = dict(v["start"]["fields"])
    pre = v["preflight"]
    if pre and not v["can_continue"]:
        data = {**pre["fields"], "submitbutton": pre["submit"] or "1"}
        if pre["needs_password"]:
            if not password:
                raise QuizError("Тест захищений паролем — передай password")
            data["quizpassword"] = password
    r = client.post("/mod/quiz/startattempt.php", data=data)
    r.raise_for_status()
    m = re.search(r"attempt=(\d+)", str(r.url))
    if not m:
        err = main_soup(r.text).select_one(".invalid-feedback:not(:empty), .alert-danger, .errorbox")
        raise QuizError("ПНС не почав спробу" + (f": {_text(err)}" if err and _text(err) else ""))
    return int(m.group(1))


def get_page(client: httpx.Client, attempt: int, cmid: int, page: int) -> AttemptPage:
    params: dict[str, Any] = {"attempt": attempt, "page": page}
    if cmid:
        params["cmid"] = cmid
    r = client.get("/mod/quiz/attempt.php", params=params)
    r.raise_for_status()
    return parse_attempt_page(r.text)


def all_pages(client: httpx.Client, attempt: int, cmid: int = 0) -> list[AttemptPage]:
    """Усі сторінки спроби. «Послідовна» навігація пускає лише на поточну сторінку
    (ПНС переадресовує назад на неї) — тоді повертається лише вона."""
    first = get_page(client, attempt, cmid, 0)
    pages = [first]
    seen = {first.page}
    for p in range(first.pages):
        if p in seen:
            continue
        pg = get_page(client, attempt, first.cmid or cmid, p)
        if pg.page in seen:                       # ПНС повернув на іншу сторінку — далі не пустить
            break
        seen.add(pg.page)
        pages.append(pg)
    return sorted(pages, key=lambda x: x.page)


def save_page(client: httpx.Client, page: AttemptPage, answers: dict[int, dict[str, str]],
              nextpage: int | None = None) -> None:
    """Зберегти відповіді однієї сторінки (answers: slot → поля з fields_for)."""
    data = dict(page.current)
    for q in page.questions:
        new = answers.get(q.slot)
        if new is None:
            continue
        if q.prefix:
            data = {k: v for k, v in data.items() if not k.startswith(q.prefix)}
        data.update(new)
    data["nextpage"] = str(page.page if nextpage is None else nextpage)
    data["timeup"] = "0"
    r = client.post(page.action, data=data)
    r.raise_for_status()
    if 'id="responseform"' in r.text and (err := main_soup(r.text).select_one(".alert-danger, .errorbox")):
        raise QuizError(f"ПНС не зберіг сторінку {page.page + 1}: {_text(err)[:300]}")


def parse_summary(html: str) -> dict:
    soup = main_soup(html)
    rows = []
    for tr in soup.select("table.quizsummaryofattempt tbody tr"):
        cells = [_text(td) for td in tr.select("td")]
        if len(cells) >= 2 and cells[0]:
            rows.append({"number": cells[0], "status": cells[1]})
    form = None
    for f in soup.select("form"):
        if f.select_one('input[name="finishattempt"]'):
            form = {"action": f.get("action") or "/mod/quiz/processattempt.php",
                    "fields": {i["name"]: i.get("value", "") for i in f.select('input[type="hidden"][name]')}}
    t = _TIMER.search(html)
    return {"questions": rows, "finish": form, "time_left": int(t.group(1)) if t else None,
            "messages": [_text(e) for e in soup.select(".submitbtns ~ div, .quizattemptcounts, .alert") if _text(e)]}


def summary(client: httpx.Client, attempt: int, cmid: int = 0) -> dict:
    params: dict[str, Any] = {"attempt": attempt}
    if cmid:
        params["cmid"] = cmid
    r = client.get("/mod/quiz/summary.php", params=params)
    r.raise_for_status()
    if "quizsummaryofattempt" not in r.text:
        raise QuizError("Немає підсумку спроби: її вже завершено або немає доступу")
    return parse_summary(r.text)


def finish(client: httpx.Client, attempt: int, cmid: int = 0) -> str:
    """«Відправити все та завершити». → URL, куди переадресував ПНС (огляд чи сторінка тесту)."""
    s = summary(client, attempt, cmid)
    if not s["finish"]:
        raise QuizError("Не знайшов кнопку «Відправити все та завершити»")
    data = {**s["finish"]["fields"], "finishattempt": "1", "timeup": "0"}
    r = client.post(s["finish"]["action"], data=data)
    r.raise_for_status()
    if "summary.php" in str(r.url) or 'name="finishattempt"' in r.text:
        raise QuizError("ПНС не прийняв завершення спроби")
    return str(r.url)


def describe_answer(q: Question, answer: Any) -> list[str]:
    """Відповідь текстами варіантів, а не літерами: Moodle тасує варіанти між спробами,
    тож в архіві «c» нічого не означає. Текстові відповіді — як є."""
    selects = [c for c in q.controls if c.kind == "select"]
    if selects and len(selects) == len(q.controls):
        items = answer if isinstance(answer, (list, tuple)) else [p for p in re.split(r"\s*[;\n|]\s*", str(answer)) if p]
        return [_pick(c.options, w, allow_key=False).label for c, w in zip(selects, items)]
    parts = list(zip(q.controls, answer)) if len(q.controls) > 1 else [(q.controls[0], answer)]
    out: list[str] = []
    for c, want in parts:
        if c.kind == "radio":
            out.append(_pick(c.options, want[0] if isinstance(want, (list, tuple)) else want).label)
        elif c.kind == "checkbox":
            out += sorted(_pick(c.options, w).label for w in _split_many(want, c.options))
        elif c.kind == "select":
            out.append(_pick(c.options, want, allow_key=False).label)
        else:
            out.append(str(want))
    return out


def saved_labels(q: Question) -> list[str]:
    """Що вже збережено в питанні — текстами варіантів (для архіву й огляду)."""
    out: list[str] = []
    for c in q.controls:
        if c.kind == "select":
            out.append(c.current or "")
        elif c.kind == "radio" and c.current:
            out += [o.label for o in c.options if o.key == c.current]
        elif c.kind == "checkbox" and c.current:
            out += sorted(o.label for o in c.options if o.key in c.current)
        elif c.kind == "text" and c.current:
            out.append(str(c.current))
    return out if any(out) else []


# ── налаштування тесту (мобільний API: без запису «перегляду» в журнал курсу) ─────

GRADEMETHOD = {1: "найвища оцінка", 2: "середня оцінка", 3: "перша спроба", 4: "остання спроба"}
OVERDUE = {
    "autosubmit": "ПНС сам відправить збережені відповіді",
    "graceperiod": "після кінця часу є пільговий період, щоб натиснути «Відправити»",
    "autoabandon": "невідправлена вчасно спроба НЕ зараховується",
}


def settings(ws: Any, cmid: int) -> dict:
    """Налаштування тесту, спроби й обмеження доступу через WS. ПНС не змінює."""
    cm = ws.call("core_course_get_course_module", cmid=cmid)["cm"]
    q = next((x for x in ws.call("mod_quiz_get_quizzes_by_courses", courseids=[cm["course"]]).get("quizzes", [])
              if x.get("coursemodule") == cmid), None)
    if q is None:
        raise QuizError(f"{cmid} — не тест або немає доступу")
    access = ws.call("mod_quiz_get_quiz_access_information", quizid=q["id"])
    attempts = ws.call("mod_quiz_get_user_attempts", quizid=q["id"], status="all").get("attempts", [])
    best = ws.call("mod_quiz_get_user_best_grade", quizid=q["id"])
    course = ws.call("core_course_get_courses_by_field", field="id", value=cm["course"]).get("courses") or [{}]
    return {
        "cmid": cmid, "quiz_id": q["id"], "course_id": cm["course"],
        "course_name": course[0].get("fullname", ""), "name": q.get("name", cm.get("name", "")),
        "timelimit": q.get("timelimit") or 0, "attempts_allowed": q.get("attempts") or 0,
        "grademethod": q.get("grademethod"), "navmethod": q.get("navmethod") or "free",
        "browsersecurity": q.get("browsersecurity") or "-", "overduehandling": q.get("overduehandling") or "",
        "graceperiod": q.get("graceperiod") or 0, "questionsperpage": q.get("questionsperpage"),
        "sumgrades": q.get("sumgrades"), "grade": q.get("grade"),
        "rules": access.get("activerulenames") or [], "prevent": access.get("preventaccessreasons") or [],
        "attempts": [{"attempt": a["id"], "number": a.get("attempt"), "state": a.get("state"),
                      "sumgrades": a.get("sumgrades"), "timestart": a.get("timestart"),
                      "timefinish": a.get("timefinish")} for a in attempts],
        "best_grade": best.get("grade") if best.get("hasgrade") else None,
    }


def blocked(s: dict) -> str:
    """Чому агентові НЕ можна починати цей тест (порожньо — можна)."""
    if s.get("browsersecurity") == "safebrowser" or "quizaccess_seb" in s.get("rules", []):
        return "Тест лише в Safe Exam Browser — агент його не пройде; проходь сам у SEB."
    return ""


def warnings(s: dict) -> list[str]:
    """Що людині знати ДО старту — людською мовою."""
    out = []
    if s.get("timelimit"):
        out.append(f"Обмеження в часі: {s['timelimit'] // 60} хв, таймер не зупиняється.")
    if s.get("navmethod") == "sequential":
        out.append("Навігація послідовна: на попередні питання повернутись НЕ можна — "
                   "кожну сторінку перевіряй до «Наступна».")
    if s.get("browsersecurity") == "securewindow":
        out.append("Тест відкривається в захищеному вікні з JavaScript: у режимі браузера можливі "
                   "обмеження, надійніше — інструментами.")
    if "quizaccess_onesession" in s.get("rules", []):
        out.append("Тест блокує паралельні з'єднання: спробу можна вести лише з одного браузера чи сесії.")
    if s.get("overduehandling") in OVERDUE:
        msg = OVERDUE[s["overduehandling"]]
        if s["overduehandling"] == "graceperiod" and s.get("graceperiod"):
            msg += f" ({s['graceperiod'] // 60} хв)"
        out.append(f"Коли час вийде: {msg}.")
    if s.get("attempts_allowed"):
        left = max(0, s["attempts_allowed"] - len(s.get("attempts", [])))
        out.append(f"Спроб лишилось: {left} з {s['attempts_allowed']}.")
    if s.get("grademethod") in GRADEMETHOD and s.get("attempts_allowed") != 1:
        out.append(f"Зараховується: {GRADEMETHOD[s['grademethod']]}.")
    out.append("Із тесту не виходити: після виходу повернутись у спробу може не вийти.")
    return out


# ── огляд спроби й перевірка «назад» ──────────────────────────────────────────

_NUM = re.compile(r"\d+(?:[.,]\d+)?")
_STATES = ("partiallycorrect", "incorrect", "correct", "notanswered")


def parse_review(html: str) -> list[dict]:
    """Огляд завершеної спроби: що обрано, правильно чи ні, бали за питання."""
    out = []
    for que in BeautifulSoup(html, "lxml").select(".que"):
        q = _parse_question(que, 0)
        classes = que.get("class") or []
        nums = [float(n.replace(",", ".")) for n in _NUM.findall(_text(que.select_one(".info .grade")))]
        selects = [c for c in q.controls if c.kind == "select"]
        out.append({
            "number": q.number, "text": q.text, "chosen": saved_labels(q),
            # як у question_view: для відповідності — спільні варіанти й підписи рядків
            "options": [o.label for o in selects[0].options] if selects and len(selects) == len(q.controls)
            else [o.label for c in q.controls for o in c.options],
            "rows": [c.label for c in selects] if selects and len(selects) == len(q.controls) else [],
            "state": next((s for s in _STATES if s in classes), ""),
            "mark": nums[0] if len(nums) >= 2 else None, "max": nums[-1] if nums else None,
        })
    return out


def review(client: httpx.Client, attempt: int, cmid: int = 0) -> list[dict] | None:
    """None — огляд закритий налаштуваннями тесту («Немає допуску»)."""
    params: dict[str, Any] = {"attempt": attempt, "showall": 1}
    if cmid:
        params["cmid"] = cmid
    r = client.get("/mod/quiz/review.php", params=params)
    r.raise_for_status()
    if "review.php" not in str(r.url) or 'class="que' not in r.text:
        return None
    return parse_review(r.text)


def probe_back(client: httpx.Client, attempt: int, cmid: int, page: int) -> bool:
    """Чи пускає тест на попередню сторінку. Лише GET усередині спроби, зі спроби не виходить:
    послідовна навігація повертає на поточну сторінку замість попередньої."""
    if page < 1:
        raise QuizError("Перевірка «назад» можлива лише з другої сторінки (page ≥ 1)")
    get_page(client, attempt, cmid, page)
    return get_page(client, attempt, cmid, page - 1).page == page - 1
