"""Вивантаження курсу в робочу теку: по теці на кожну роботу, щоб агент робив лаби на місці.

    <корінь>/<Курс>/
      README.md            ← згенерований зміст: роботи, терміни, статуси, посилання, тести
      Загальне/пнс/        ← розділ без номера роботи (силабус, РП, спільний софт)
      ЛР3/пнс/             ← дзеркало ПНС: умова (.md), файли умови, шаблони, софт
      ЛР3/пнс/здано/…      ← що студент уже здав (зразок оформлення, база для наступної ЛР)
      ЛР3/пнс/відгук/…     ← файли відгуку викладача
      ЛР3/моє/             ← робота студента. Синк сюди НІКОЛИ не пише

Правило одне: синк пише лише в */пнс/ і README.md. Повторний запуск докачує нове й
змінене (за timemodified/розміром з .pns-sync.json), решту не чіпає. Файли, які викладач
прибрав із ПНС, лишаються на диску — видаляти щось у студента без нього не будемо.

Структура береться з веб-сервісу (WS), файли качає веб-сесія (save_file).
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from pns_mcp.moodle import files as files_mod
from pns_mcp.moodle import text as text_mod
from pns_mcp.moodle.overview import work_keys
from pns_mcp.moodle.ws import WS

KYIV = ZoneInfo("Europe/Kyiv")
MANIFEST = ".pns-sync.json"
KIND_DIR = {"lab": "ЛР", "practical": "ПР", "test": "КР"}
_KIND_ORDER = {"ЛР": 0, "ПР": 1, "КР": 2}
_SUB_STATUS = {"new": "не здано", "draft": "чернетка", "submitted": "здано", "reopened": "повернуто на доопрацювання"}


_OLD = 183 * 86400   # курс живе семестр; старше пів року — це робота минулого потоку


def due_state(a: dict, course_start: int, now: int) -> str:
    """"" — не прострочено/здано; old — минулий потік (курси переюзаються); late — минув,
    але ПНС ще приймає (немає жорсткого терміну); closed — після cutoff уже не приймуть."""
    if not a["due"] or a["due"] >= now or a["status"].startswith("здано"):
        return ""
    if a["due"] < course_start or now - a["due"] > _OLD:
        return "old"
    return "closed" if a["cutoff"] and a["cutoff"] < now else "late"


_DUE_MARK = {"": "", "old": " (робота минулих потоків)", "late": " ⚠ минув, ще приймають",
             "closed": " ⚠ минув, уже не приймуть"}


def when(ts: int | None) -> str:
    return datetime.fromtimestamp(ts, KYIV).strftime("%d.%m.%Y %H:%M") if ts else ""


def course_dir_name(fullname: str) -> str:
    """«Захист інформації, спец. 122, проф. Тютюник В.В.» → «Захист інформації»."""
    short = re.split(r"\s*[(,]", fullname, maxsplit=1)[0].strip()
    return files_mod.safe_name(short or fullname)[:80] or "Курс"


def folder_for(module_name: str, section_name: str, section_no: int) -> tuple[str, list[str]]:
    """Тека модуля і всі роботи, до яких він стосується («Software для ЛР8-9» → ЛР8, ЛР9)."""
    keys = work_keys(module_name)
    if keys:
        works = [f"{KIND_DIR[k]}{n}" for k, n in keys]
        return works[0], works
    if section_no == 0:
        return "Загальне", []
    return section_dir_name(section_name) or f"Розділ {section_no}", []


def section_dir_name(name: str) -> str:
    """«Лабораторні роботи з навчальної дисципліни "РПО" (122)» → «Лабораторні роботи (122)»."""
    name = re.sub(r"\s*з\s+(?:навчальної\s+)?дисципліни", "", name, flags=re.I)
    name = re.sub(r"\s*[\"«“][^\"»”]*[\"»”]?", "", name)
    name = re.sub(r"\s+", " ", files_mod.safe_name(name)).strip(" -_.")
    if len(name) > 60:
        name = name[:60].rsplit(" ", 1)[0]
    return name


def _session_url(url: str) -> str:
    """WS віддає /webservice/pluginfile.php (для токена); веб-сесії потрібен звичайний шлях."""
    return url.split("?", 1)[0].replace("/webservice/pluginfile.php/", "/pluginfile.php/")


def _sort_key(name: str) -> tuple:
    m = re.fullmatch(r"(ЛР|ПР|КР)(\d+)(?:\.(\d+))?", name)
    if m:
        return (0, _KIND_ORDER[m.group(1)], int(m.group(2)), int(m.group(3) or 0))
    return (1 if name == "Загальне" else 2, 0, 0, 0)


class Plan:
    """Що синк збирається записати: файли для скачування й тексти для README/.md."""

    def __init__(self) -> None:
        self.files: dict[str, dict] = {}            # rel path → {url, size, time, label}
        self.notes: dict[str, str] = {}             # rel path → markdown, який генеруємо
        self.works: dict[str, dict] = {}            # тека роботи → {assigns, quizzes, materials}
        self.external: list[dict] = []
        self.labels: list[str] = []

    def work(self, folder: str) -> dict:
        return self.works.setdefault(folder, {"assigns": [], "quizzes": [], "materials": []})

    def add_file(self, rel: str, url: str, size: int, tm: int, label: str) -> str:
        base, n = rel, 1
        while rel in self.files and _session_url(self.files[rel]["url"]) != _session_url(url):
            # PurePosixPath, а не Path: на Windows str(Path) дає «ЛР1\пнс\Умова (1).pdf», і далі
            # rel.split("/пнс/") падав — знайшов CI на windows-latest
            p = PurePosixPath(base)
            rel, n = str(p.with_name(f"{p.stem} ({n}){p.suffix}")), n + 1
        self.files[rel] = {"url": url, "size": size or 0, "time": tm or 0, "label": label}
        return rel


def build_plan(ws: WS, course_id: int, base_url: str, with_submissions: bool) -> tuple[dict, Plan]:
    course = ws.call("core_course_get_courses_by_field", field="id", value=course_id)["courses"]
    if not course:
        raise RuntimeError(f"Курс {course_id} не знайдено або немає доступу")
    course = course[0]
    sections = ws.call("core_course_get_contents", courseid=course_id)
    assigns = {a["cmid"]: a for c in ws.call("mod_assign_get_assignments", courseids=[course_id])["courses"]
               for a in c["assignments"]}
    quizzes = {q["coursemodule"]: q for q in
               ws.call("mod_quiz_get_quizzes_by_courses", courseids=[course_id]).get("quizzes", [])}
    plan = Plan()

    for sec in sections:
        for m in sec.get("modules", []):
            if not m.get("uservisible", True):
                continue
            folder, works = folder_for(m["name"], sec.get("name", ""), sec.get("section", 0))
            kind = m["modname"]
            for w in works[1:]:
                plan.work(w)["materials"].append(f"{m['name']} → у теці {folder}")

            if kind in ("resource", "folder"):
                sub = f"/{files_mod.safe_name(m['name'])[:60]}" if kind == "folder" else ""
                for f in m.get("contents", []):
                    if f.get("type") != "file":
                        continue
                    inner = "/".join(files_mod.safe_name(p) for p in (f.get("filepath") or "/").split("/") if p)
                    rel = f"{folder}/пнс{sub}" + (f"/{inner}" if inner else "") + f"/{files_mod.safe_name(f['filename'])}"
                    rel = plan.add_file(rel, f["fileurl"], f.get("filesize"), f.get("timemodified"), m["name"])
                    if works:
                        plan.work(folder)["materials"].append(rel.split("/пнс/", 1)[1])
            elif kind == "url":
                link = next((f.get("fileurl") for f in m.get("contents", []) if f.get("fileurl")), m.get("url"))
                plan.external.append({"folder": folder, "name": m["name"], "link": link})
                if works:
                    plan.work(folder)["materials"].append(f"посилання: {m['name']} — {link}")
            elif kind == "label":
                t = text_mod.html_to_text(m.get("description", ""))
                if t:
                    plan.labels.append(f"**{sec.get('name') or 'Загальне'}:** {t[:800]}")
            elif kind == "assign" and m["id"] in assigns:
                _plan_assign(ws, plan, folder, m, assigns[m["id"]], base_url, with_submissions)
            elif kind == "quiz" and m["id"] in quizzes:
                q = quizzes[m["id"]]
                row = {"name": m["name"], "open": when(q.get("timeopen")), "close": when(q.get("timeclose")),
                       "attempts_allowed": q.get("attempts") or "без обмежень",
                       "time_limit_min": (q.get("timelimit") or 0) // 60 or None,
                       "url": f"{base_url}/mod/quiz/view.php?id={m['id']}"}
                try:
                    att = ws.call("mod_quiz_get_user_attempts", quizid=q["id"], status="all").get("attempts", [])
                    row["attempts_used"] = len(att)
                    row["unfinished"] = any(a["state"] == "inprogress" for a in att)
                    best = ws.call("mod_quiz_get_user_best_grade", quizid=q["id"])
                    row["best_grade"] = best.get("grade") if best.get("hasgrade") else None
                except Exception:  # noqa: BLE001 — тест закритий для перегляду: дати все одно корисні
                    pass
                plan.work(folder)["quizzes"].append(row)
    return course, plan


def _plan_assign(ws: WS, plan: Plan, folder: str, m: dict, a: dict, base_url: str, with_submissions: bool) -> None:
    name = m["name"]
    stem = files_mod.safe_name(name)[:90]
    row: dict[str, Any] = {"name": name, "cmid": m["id"], "due": a.get("duedate") or 0,
                           "cutoff": a.get("cutoffdate") or 0, "status": "", "grade": None,
                           "url": f"{base_url}/mod/assign/view.php?id={m['id']}"}
    lines = [f"# {name}", "",
             f"- Термін: {when(a.get('duedate')) or 'не вказано'}"]
    if a.get("cutoffdate"):
        lines.append(f"- Після {when(a['cutoffdate'])} роботу вже не приймуть")
    elif a.get("duedate"):
        lines.append("- Жорсткого терміну немає: після терміну ще можна здати, із запізненням")
    lines.append(f"- У ПНС: {row['url']}")

    attach = []
    for f in a.get("introattachments", []):
        rel = plan.add_file(f"{folder}/пнс/{files_mod.safe_name(f['filename'])}", f["fileurl"],
                            f.get("filesize"), f.get("timemodified"), name)
        attach.append(rel.split("/пнс/", 1)[1])
    if attach:
        lines.append("- Файли умови: " + ", ".join(attach))

    if with_submissions:
        try:
            st = ws.call("mod_assign_get_submission_status", assignid=a["id"])
        except Exception as e:  # noqa: BLE001
            st = {}
            lines.append(f"- Статус здачі не отримано: {e}")
        sub = ((st.get("lastattempt") or {}).get("submission") or {})
        row["status"] = _SUB_STATUS.get(sub.get("status", ""), sub.get("status", ""))
        if (st.get("lastattempt") or {}).get("gradingstatus") == "graded":
            row["status"] += ", оцінено"
        fb = st.get("feedback") or {}
        row["grade"] = fb.get("gradefordisplay")
        lines += [f"- Статус: {row['status'] or 'невідомо'}", f"- Оцінка: {row['grade'] or '—'}"]

        mine, online = _plugin_files(plan, sub.get("plugins", []), f"{folder}/пнс/здано/{stem}", name)
        lines += ["", "## Моя здача", ""]
        lines += [f"- {p}" for p in mine] or ["Файлів немає."]
        if online:
            lines += ["", online]

        fb_files, fb_text = _plugin_files(plan, fb.get("plugins", []), f"{folder}/пнс/відгук/{stem}", name)
        if fb_files or fb_text or row["grade"]:
            lines += ["", "## Відгук викладача", "", f"Оцінка: {row['grade'] or '—'}"]
            if fb.get("gradeddate"):
                lines.append(f"Оцінено: {when(fb['gradeddate'])}")
            if fb_text:
                lines += ["", fb_text]
            lines += [f"- {p}" for p in fb_files]

    intro = text_mod.html_to_text(a.get("intro", ""))
    lines += ["", "## Умова (текст зі сторінки завдання)", "",
              intro or "Тексту на сторінці немає. Умову шукай у файлах цієї теки, а потім у розділі "
                        "«Матеріали курсу» README в корені курсу (методичка, варіанти, шаблон звіту)."]
    plan.notes[f"{folder}/пнс/{stem}.md"] = "\n".join(lines) + "\n"
    plan.work(folder)["assigns"].append(row)


def _plugin_files(plan: Plan, plugins: list[dict], dest: str, label: str) -> tuple[list[str], str]:
    """Файли й текст із плагінів здачі/відгуку (file, onlinetext, comments, editpdf)."""
    paths, texts = [], []
    for p in plugins:
        for area in p.get("fileareas", []):
            for f in area.get("files", []):
                rel = plan.add_file(f"{dest}/{files_mod.safe_name(f['filename'])}", f["fileurl"],
                                    f.get("filesize"), f.get("timemodified"), label)
                paths.append(rel.split("/пнс/", 1)[1])
        for e in p.get("editorfields", []):
            t = text_mod.html_to_text(e.get("text", ""))
            if t:
                texts.append(t)
    return paths, "\n\n".join(texts)


def _readme(course: dict, plan: Plan, root: Path, skipped: list[dict], no_text: list[str]) -> str:
    now = int(time.time())
    out = [f"# {course['fullname']}", "",
           f"Згенеровано `sync_course` {when(now)}. Файл перезаписується при кожному синку — "
           "свої нотатки тримай у `моє/`.", "",
           "Синк пише лише в `*/пнс/` і цей README. Твоя робота — у `<робота>/моє/`.", ""]
    works = sorted(plan.works, key=_sort_key)
    if works:
        out += ["## Роботи", "", "| Тека | Завдання | Термін | Статус | Оцінка |", "|---|---|---|---|---|"]
        for w in works:
            d = plan.works[w]
            for a in d["assigns"]:
                due = (when(a["due"]) or "—") + _DUE_MARK[due_state(a, course.get("startdate") or 0, now)]
                out.append(f"| {w} | {a['name']} | {due} | {a['status'] or '—'} | {a['grade'] or '—'} |")
            for q in d["quizzes"]:
                st = "⚠ незавершена спроба" if q.get("unfinished") else f"спроб {q.get('attempts_used', '?')}/{q['attempts_allowed']}"
                out.append(f"| {w} | тест: {q['name']} | {q['close'] or '—'} | {st} | {q.get('best_grade') or '—'} |")
            if not d["assigns"] and not d["quizzes"]:
                out.append(f"| {w} | (лише матеріали) | — | — | — |")
        out.append("")
        for w in works:
            mats = plan.works[w]["materials"]
            if mats:
                out += [f"### {w}: матеріали", ""] + [f"- {m}" for m in mats] + [""]
    shared: dict[str, list[str]] = {}
    for rel in sorted(plan.files):
        top, rest = rel.split("/", 1)
        if top not in plan.works:
            shared.setdefault(top, []).append(rest)
    if shared:
        out += ["## Матеріали курсу", "",
                "Спільне для всіх робіт: методички, варіанти, шаблони, лекції. Поруч із кожним "
                "docx/pptx/pdf лежить `<файл>.md` з текстом.", ""]
        for top, files in sorted(shared.items(), key=lambda kv: _sort_key(kv[0])):
            out += [f"### {top}/", ""] + [f"- {f}" for f in files] + [""]
    if plan.external:
        out += ["## Посилання (не качаються)", ""]
        out += [f"- [{e['folder']}] {e['name']} — {e['link']}" for e in plan.external] + [""]
    if plan.labels:
        out += ["## Нотатки викладача з курсу", ""] + [f"- {t}" for t in plan.labels] + [""]
    if skipped:
        out += ["## Не скачано: завеликі", "",
                "Скачати окремо: `sync_course(..., max_mb=…)` або `download_files`.", ""]
        out += [f"- {s['path']} ({s['mb']} МБ)" for s in skipped] + [""]
    if no_text:
        out += ["## Без текстової копії", "",
                "Старі бінарні формати (.doc/.ppt/.xls/.rtf) без LibreOffice не прочитати — відкрий сам "
                "або збережи як .docx/.pdf.", ""] + [f"- {p}" for p in no_text] + [""]
    return "\n".join(out)


def _text_sidecar(dest: Path, only_missing: bool = False) -> None:
    side = dest.with_name(dest.name + ".md")
    if dest.suffix.lower() not in text_mod.TEXT_TYPES or dest.suffix.lower() in (".txt", ".md"):
        return
    if only_missing and side.exists():
        return
    t = text_mod.extract(dest)
    if t and t.strip():
        side.write_text(t, encoding="utf-8")


AGENT_MARK = "<!-- pns-mcp: файл оновлює sync_course. Свої правила — прибери цей рядок, і синк його не чіпатиме. -->"


def agent_rules(course_name: str, course_id: int, account: str = "") -> str:
    """Правила для агента в теці курсу (CLAUDE.md / AGENTS.md) — і для інструкцій проєкту.

    Головне — звідки брати дані: агент у проєкті охоче бере терміни з пам'яті чи минулих
    чатів (там бувають давні відповіді, навіть про дашборд), а не з ПНС."""
    acc = (f" Акаунт ПНС — `{account}`: передавай `account=\"{account}\"` в усі інструменти pns."
           if account else "")
    return f"""# {course_name}

Предмет у ПНС ХНЕУ, `course_id = {course_id}`.{acc}

## На початку сесії
1. `sync_course({course_id})` — докачати нове (секунди), потім прочитай `README.md`: роботи,
   терміни, статуси, матеріали курсу.
2. Що горить по предмету — `todo`; бали за роботи й план по тижнях — `tech_card({course_id})`.

## Робота з лабами
- Умова — `<робота>/пнс/<завдання>.md`, текст docx/pptx/pdf/xlsx — у `<файл>.md` поруч,
  мої минулі здачі й відгуки — `<робота>/пнс/здано/` і `відгук/`: зразок оформлення.
- Свої файли клади лише в `<робота>/моє/`: `пнс/` перезаписує кожен синк.
- Здача — `submit_assignment` спершу без `confirm`, покажи, що піде; здаємо лише після мого «так».

## Звідки дані
Лише з інструментів pns і цієї теки. Терміни, оцінки й умови не бери з пам'яті чи минулих
чатів і не відкривай pns-dashboard.com чи браузер: там буває застаріле.
"""


def _write_agent_files(cdir: Path, text: str) -> None:
    for name in ("CLAUDE.md", "AGENTS.md"):        # Claude Code / Codex, Cursor та інші
        p = cdir / name
        if p.exists() and not p.read_text(encoding="utf-8").startswith(AGENT_MARK):
            continue                                # людина переписала файл під себе
        p.write_text(f"{AGENT_MARK}\n{text}", encoding="utf-8")


def sync(ws: WS, client: httpx.Client, base_url: str, course_id: int, root: Path,
         folder: str = "", max_bytes: int = 50 * 2**20, with_submissions: bool = True,
         dry_run: bool = False, account: str = "") -> dict:
    course, plan = build_plan(ws, course_id, base_url, with_submissions)
    cdir = files_mod.safe_subdir(root, folder or course_dir_name(course["fullname"]))
    manifest_path = cdir / MANIFEST
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = {}

    new, updated, unchanged, skipped, no_text, errors = [], [], [], [], [], []
    for rel, f in sorted(plan.files.items()):
        dest = cdir / rel
        prev = manifest.get(rel)
        if prev and dest.exists() and prev.get("time") == f["time"] and prev.get("size") == f["size"]:
            unchanged.append(rel)
            if not dry_run:
                _text_sidecar(dest, only_missing=True)   # новий формат (xlsx) — текст і для старих файлів
            continue
        if f["size"] > max_bytes:
            skipped.append({"path": rel, "mb": round(f["size"] / 2**20, 1), "url": _session_url(f["url"])})
            continue
        if dry_run:
            (updated if dest.exists() else new).append(rel)
            continue
        try:
            files_mod.save_file(client, _session_url(f["url"]), dest.parent, base_url, dest.name,
                                overwrite=True, max_bytes=max_bytes)
        except Exception as e:  # noqa: BLE001 — один файл не валить увесь курс
            errors.append({"path": rel, "error": f"{type(e).__name__}: {e}"})
            continue
        (updated if prev else new).append(rel)
        manifest[rel] = {"time": f["time"], "size": f["size"]}
        _text_sidecar(dest)

    for rel in plan.files:
        if Path(rel).suffix.lower() in text_mod.BINARY_OFFICE:
            no_text.append(rel)

    if not dry_run:
        for rel, md in plan.notes.items():
            p = cdir / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(md, encoding="utf-8")
        for w in plan.works:
            if re.fullmatch(r"(ЛР|ПР|КР)\d+(\.\d+)?", w):
                (cdir / w / "моє").mkdir(parents=True, exist_ok=True)
        (cdir / "README.md").write_text(_readme(course, plan, cdir, skipped, no_text), encoding="utf-8")
        _write_agent_files(cdir, agent_rules(course_dir_name(course["fullname"]), course_id, account))
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")

    now = int(time.time())
    works = []
    for w in sorted(plan.works, key=_sort_key):
        for a in plan.works[w]["assigns"]:
            works.append({"folder": w, "name": a["name"], "due": when(a["due"]), "status": a["status"],
                          "grade": a["grade"],
                          "overdue": due_state(a, course.get("startdate") or 0, now) or None})
        for q in plan.works[w]["quizzes"]:
            works.append({"folder": w, "quiz": q["name"], "close": q["close"],
                          "unfinished_attempt": q.get("unfinished", False), "best_grade": q.get("best_grade")})
    return {"course": course["fullname"], "dir": str(cdir), "dry_run": dry_run,
            "new": new, "updated": updated, "unchanged": len(unchanged),
            "skipped_too_big": skipped, "no_text": no_text, "errors": errors,
            "works": works, "external_links": len(plan.external),
            "readme": str(cdir / "README.md")}
