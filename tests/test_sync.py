"""Логіка sync_course без мережі: розкладка по теках, імена, текст з docx/pptx.

uv run --with pytest pytest tests
"""
import io
import zipfile

from pns_mcp.moodle import sync, text
from pns_mcp.moodle.ws import flatten


def test_folder_for_works_and_sections():
    assert sync.folder_for("Лабораторна робота № 6", "Розділ", 2) == ("ЛР6", ["ЛР6"])
    assert sync.folder_for("Software for ЛР8-9", "Розділ", 2) == ("ЛР8", ["ЛР8", "ЛР9"])
    assert sync.folder_for("Силабус", "Що завгодно", 0) == ("Загальне", [])
    assert sync.folder_for("Лекція 3", 'Лекції з дисципліни "РПО"', 1)[0] == "Лекції"


def test_dir_names():
    assert sync.course_dir_name("Захист інформації, спец. 122, проф. Тютюник В.В.") == "Захист інформації"
    assert sync.section_dir_name(
        'Лабораторні роботи з навчальної дисципліни "Розподілені та паралельні обчислення"') == "Лабораторні роботи"
    assert sync.section_dir_name("Презентаційний матеріал з навчальної дисципліни - Модуль 2") == \
        "Презентаційний матеріал - Модуль 2"
    assert "/" not in sync.section_dir_name("ЛР 1/2: ../../etc")


def test_same_name_from_different_modules_does_not_overwrite():
    p = sync.Plan()
    a = p.add_file("ЛР1/пнс/Умова.pdf", "https://x/webservice/pluginfile.php/1/a/Умова.pdf", 1, 1, "a")
    b = p.add_file("ЛР1/пнс/Умова.pdf", "https://x/webservice/pluginfile.php/2/b/Умова.pdf", 1, 1, "b")
    again = p.add_file("ЛР1/пнс/Умова.pdf", "https://x/pluginfile.php/1/a/Умова.pdf?forcedownload=1", 1, 1, "a")
    assert (a, b, again) == ("ЛР1/пнс/Умова.pdf", "ЛР1/пнс/Умова (1).pdf", "ЛР1/пнс/Умова.pdf")


def test_session_url_drops_webservice_and_query():
    assert sync._session_url("https://p/webservice/pluginfile.php/5/x.pdf?token=t") == "https://p/pluginfile.php/5/x.pdf"


def _zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, body in files.items():
            z.writestr(name, body)
    return buf.getvalue()


def test_docx_and_pptx_text():
    docx = _zip({"word/document.xml":
                 "<w:document><w:p><w:r><w:t>Варіант</w:t></w:r><w:r><w:t xml:space='preserve'> 10</w:t></w:r></w:p>"
                 "<w:p><w:r><w:t>Мета &amp; завдання</w:t></w:r></w:p></w:document>"})
    assert text.docx_text(docx) == "Варіант 10\nМета & завдання"
    pptx = _zip({"ppt/slides/slide10.xml": "<p:sld><a:p><a:t>десятий</a:t></a:p></p:sld>",
                 "ppt/slides/slide2.xml": "<p:sld><a:p><a:t>другий</a:t></a:p></p:sld>"})
    assert text.pptx_text(pptx).index("другий") < text.pptx_text(pptx).index("десятий")


def test_html_to_text_and_flatten():
    assert text.html_to_text("<p>Рядок&nbsp;1</p><ul><li>a</li><li>b</li></ul>") == "Рядок 1\n• a\n• b"
    assert flatten({"courseids": [3, 4], "opt": True}) == {"courseids[0]": 3, "courseids[1]": 4, "opt": 1}


def test_due_state():
    now, day = 1_800_000_000, 86400
    a = {"due": now - day, "cutoff": 0, "status": "не здано"}
    assert sync.due_state(a, now - 60 * day, now) == "late"
    assert sync.due_state({**a, "cutoff": now - 1}, now - 60 * day, now) == "closed"
    assert sync.due_state({**a, "status": "здано"}, now - 60 * day, now) == ""
    assert sync.due_state(a, now, now) == "old"                                   # до старту курсу
    assert sync.due_state({**a, "due": now - 400 * day}, 0, now) == "old"         # 2022 у курсі 2026
    assert sync.due_state({**a, "due": now + day}, 0, now) == ""


def test_todo_groups_and_text():
    from datetime import datetime, timedelta
    from pns_mcp.moodle import todo
    now = datetime(2026, 11, 19, 12, 0, tzinfo=todo.KYIV)
    ev = lambda name, due, inst=1, act=True, mod="assign": {
        "course": "Веб", "name": name + " завершується", "due": due, "module": mod, "instance": inst,
        "url": "u", "actionable": act, "eventtype": "due"}
    events = [ev("ЛР4", now - timedelta(days=6), 4), ev("ЛР2", now - timedelta(days=9), 2),
              ev("ЛР5", now + timedelta(days=2)), ev("ЛР9", now + timedelta(days=30)),
              ev("ЛР1", now - timedelta(days=3), act=False),                 # здано
              ev("Вхідний", datetime(2022, 9, 17, tzinfo=todo.KYIV))]         # минулий потік
    plan = {"semesters": [{"semester": "7-й семестр (2026-27 н.р.)", "n": 7, "courses": [{"name": "Поточний", "grade": 10, "grade_raw": "10"}]},
                          {"semester": "6-й семестр (2025-26 н.р.)", "n": 6, "courses": [{"name": "Вишмат", "grade": 41, "grade_raw": "41", "kind": "exam"}]}]}
    r = todo.build(events, {2: int((now - timedelta(days=1)).timestamp())}, plan, now)
    assert [x["work"] for x in r["late_accepting"]] == ["ЛР4"]
    assert [x["work"] for x in r["late_closed"]] == ["ЛР2"]
    assert [x["work"] for x in r["urgent"]] == ["ЛР5"] and [x["work"] for x in r["later"]] == ["ЛР9"]
    assert [d["course"] for d in r["academic_debts"]] == ["Вишмат"]
    assert "сб 21.11 о 12:00, через 2 дні" in r["summary"]
    assert todo.human_due(datetime(2026, 11, 13, 1, 0, tzinfo=todo.KYIV), now).startswith("пт 13.11 о 01:00 (ніч з 12 на 13)")


def test_semester_match_card_and_summary():
    from datetime import datetime, timedelta
    from pns_mcp.moodle import semester, todo
    courses = {13288: "Технології розроблення програмного забезпечення", 9720: "Веб-програмування",
               7979: "Іноземна мова академічної та професійної комунікації"}
    assert semester.match_course("Технології розроблення програмного забезбечення", courses) == 13288
    assert semester.match_course("Веб-програмування", courses) == 9720
    assert semester.match_course("Фізичне виховання", courses) is None
    assert semester.is_card("Тех_карта_Веб.xlsx") and semester.is_card("тех-карта ТРПЗ.xlsx")
    assert semester.is_card("Технологічна карта") and not semester.is_card("Робоча програма.pdf")
    assert semester.find_card([{"modules": [{"name": "Силабус", "contents": [
        {"type": "file", "filename": "Тех_карта.xlsx", "fileurl": "u"}]}]}])["name"] == "Тех_карта.xlsx"
    now = datetime(2026, 11, 19, 12, tzinfo=todo.KYIV)
    plan = {"group": "G", "semesters": [{"semester": "7-й семестр (2026-27 н.р.)", "n": 7, "courses": [
        {"name": "Веб-програмування", "grade": 24.0, "date": "Станом на 01.11.2026", "kind": "exam", "teacher": "Б."},
        {"name": "Фізичне виховання", "grade": None, "kind": "zalik"}]}]}
    events = [{"course_id": 9720, "name": "ЛР4 завершується", "due": now - timedelta(days=6), "actionable": True},
              {"course_id": 9720, "name": "ЛР5 завершується", "due": now + timedelta(days=11), "actionable": True}]
    r = semester.build(plan, courses, events, {9720: "Тех_карта.xlsx"}, now)
    web = r["subjects"][0]
    assert (web["control"], web["to_submit"], web["overdue"], web["course_id"]) == ("екзамен", 2, 1, 9720)
    assert "найближче — ЛР5: пн 30.11" in r["summary"] and "teacher" not in web
    assert "24 бали (на 01.11.2026)" in r["summary"] and "курс у ПНС не знайдено" in r["summary"]
    assert semester.points(1) == "1 бал" and semester.points(11) == "11 балів" and semester.points(36.5) == "36.5 бала"


def test_study_weeks():
    from datetime import datetime
    from pns_mcp.moodle import semester, todo
    now = datetime(2026, 11, 19, 12, tzinfo=todo.KYIV)        # четвер 12-го тижня
    w = semester.study_weeks(now, 12)
    assert w["current_week"] == 12 and w["weeks"][12] == "16.11–22.11" and w["weeks"][1] == "31.08–06.09"
    assert semester.study_weeks(now, None)["current_week"] == 12   # без кабінету — від 1 вересня


def test_setup_merge_json_keeps_other_servers(tmp_path):
    import json
    from pns_mcp import setup
    cfg = tmp_path / "c.json"
    cfg.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}, "theme": "dark"}))
    setup.merge_json(cfg, "mcpServers", {"command": "uv", "args": ["run"]})
    d = json.loads(cfg.read_text())
    assert d["theme"] == "dark" and set(d["mcpServers"]) == {"other", "pns"}
    assert (tmp_path / "c.json.bak").exists()


def test_setup_write_creds(tmp_path, monkeypatch):
    from pns_mcp import setup
    monkeypatch.setattr(setup, "ENV", tmp_path / ".env")
    monkeypatch.setattr(setup, "PROJECT", tmp_path)
    (tmp_path / ".env.example").write_text("# коментар\nPNS_USERNAME=\nPNS_PASSWORD=\n# PNS_MAX_PARALLEL=5\n",
                                           encoding="utf-8")
    setup.write_creds("123", "p@ss")
    assert setup.read_env() == {"PNS_USERNAME": "123", "PNS_PASSWORD": "p@ss"}
    assert "# PNS_MAX_PARALLEL=5" in (tmp_path / ".env").read_text(encoding="utf-8")


def test_agent_files_written_and_user_edits_kept(tmp_path):
    rules = sync.agent_rules("Веб-програмування", 9720)
    assert "course_id = 9720" in rules and "pns-dashboard.com" in rules and "account=" not in rules
    assert 'account="katya"' in sync.agent_rules("Веб", 1, "katya")
    sync._write_agent_files(tmp_path, rules)
    read = lambda name: (tmp_path / name).read_text(encoding="utf-8")
    assert read("CLAUDE.md").startswith(sync.AGENT_MARK)
    (tmp_path / "AGENTS.md").write_text("мої правила", encoding="utf-8")
    sync._write_agent_files(tmp_path, rules + "нове")
    assert read("AGENTS.md") == "мої правила"                                # переписане людиною — не чіпаємо
    assert read("CLAUDE.md").endswith("нове")


def test_setup_set_env_keeps_other_keys(tmp_path, monkeypatch):
    from pns_mcp import setup
    monkeypatch.setattr(setup, "ENV", tmp_path / ".env")
    (tmp_path / ".env").write_text("PNS_USERNAME=1\nPNS_PASSWORD=a\n")
    setup.set_env({"PNS_USERNAME__KATYA": "2", "PNS_PASSWORD__KATYA": "b", "PNS_ALIASES__KATYA": "Катя"})
    assert setup.read_env() == {"PNS_USERNAME": "1", "PNS_PASSWORD": "a", "PNS_USERNAME__KATYA": "2",
                                "PNS_PASSWORD__KATYA": "b", "PNS_ALIASES__KATYA": "Катя"}


def test_desktop_configs_finds_store_version(tmp_path, monkeypatch):
    from pns_mcp import setup
    monkeypatch.setattr(setup, "SYSTEM", "Windows")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    store = tmp_path / "Local/Packages/Claude_pzs8sxrjxfjjc/LocalCache/Roaming/Claude"
    store.mkdir(parents=True)
    monkeypatch.setitem(setup.JSON_CLIENTS, "desktop", ("Claude Desktop", tmp_path / "Roaming/Claude/c.json", "mcpServers"))
    assert setup.desktop_configs() == [store / "claude_desktop_config.json"]   # стандартної теки немає
    (tmp_path / "Roaming/Claude").mkdir(parents=True)
    assert len(setup.desktop_configs()) == 2                                    # є обидві — пишемо в обидві


def test_course_check_diagnose_and_candidates():
    from pns_mcp.moodle import semester, text
    secs = [{"modules": [{"uservisible": True}, {"uservisible": False,
             "availabilityinfo": "Доступно якщо: Ви належите до групи <strong>6.04.122.010.23.2</strong>"}]}]
    d = semester.diagnose(secs, False, text.html_to_text)
    assert (d["items_total"], d["items_visible"]) == (2, 1) and "іншої групи" in " ".join(d["verdict"])
    assert "немає матеріалів" in " ".join(semester.diagnose([{"modules": []}], False, text.html_to_text)["verdict"])
    assert "прихований" in " ".join(semester.diagnose([], True, text.html_to_text)["verdict"])
    c = semester.candidates("штучний інтелект", {1: ("Системи штучного інтелекту", False), 2: ("Веб", True)})
    assert [x["course_id"] for x in c] == [1]


def test_current_semester_not_just_newest():
    from datetime import datetime
    from pns_mcp.moodle import semester, todo
    now = datetime(2026, 11, 19, 12, tzinfo=todo.KYIV)
    old = [{"semester": "6-й семестр (2025-26 н.р.)", "n": 6, "courses": [{"name": "Старий", "grade": 80}]}]
    assert todo.current_semester(old, now) is None                       # кабінет не виклав поточний
    spring = datetime(2027, 3, 1, tzinfo=todo.KYIV)
    both = [{"semester": "8-й семестр (2026-27 н.р.)", "n": 8}, {"semester": "7-й семестр (2026-27 н.р.)", "n": 7}]
    assert todo.current_semester(both, now)["n"] == 7 and todo.current_semester(both, spring)["n"] == 8
    r = semester.build({"semesters": old}, {9720: "Веб-програмування"}, [], {}, now)
    assert not r["plan_published"] and [x["name"] for x in r["subjects"]] == ["Веб-програмування"]
    assert "ще не опублікував" in r["summary"]
    assert semester.match_course("Математичні основи криптології", {8977: "Матем. основи криптології"}) == 8977


def test_update_note_only_when_behind():
    from pns_mcp import version
    version._state["behind"] = False
    assert version.update_note() == ""
    version._state["behind"] = True
    assert "--update" in version.update_note()
    version._state["behind"] = None


def test_doctor_masks_logins():
    from pns_mcp import doctor
    assert doctor.mask("407737") == "40•••7" and "407737" not in doctor.mask("407737")
    assert doctor.mask("ab") == "•••"


def test_no_due_candidates_skip_old_cohorts_and_other_courses():
    from datetime import datetime
    from pns_mcp.moodle import todo
    now = datetime(2026, 11, 19, 12, tzinfo=todo.KYIV)
    ts = lambda y, m, d: int(datetime(y, m, d, tzinfo=todo.KYIV).timestamp())
    a = [{"id": 1, "course": 10, "duedate": 0, "timemodified": ts(2026, 10, 7)},              # свіже — так
         {"id": 2, "course": 10, "duedate": 0, "timemodified": ts(2021, 8, 18)},              # 2021 — ні
         {"id": 3, "course": 10, "duedate": 0, "timemodified": ts(2021, 8, 18),
          "allowsubmissionsfromdate": ts(2026, 10, 1)},                                      # відкрили зараз — так
         {"id": 4, "course": 10, "duedate": ts(2026, 12, 1), "timemodified": ts(2026, 10, 1)},  # з терміном — ні
         {"id": 5, "course": 99, "duedate": 0, "timemodified": ts(2026, 10, 1)},              # не поточний курс
         {"id": 6, "course": 10, "duedate": 0, "timemodified": ts(2026, 10, 1), "nosubmissions": 1}]
    assert [x["id"] for x in todo.no_due_candidates(a, {10}, now)] == [1, 3]
    r = todo.build([], {}, None, now, [{"course": "ЗІ", "work": "ЛР 5", "url": "u"}])
    assert "викладач не вказав" in r["summary"] and "нічого здавати не треба" not in r["summary"]


def test_my_day_today_and_after_last_lesson():
    from datetime import datetime
    from pns_mcp.moodle import day, todo
    sched = {"days": [
        {"date": "2026-11-19", "lessons": [{"pair": 4, "time": "13:55–15:30", "subject": "Веб-програмування",
                                            "type": "лаб.зан.", "teacher": "Б."}]},
        {"date": "2026-11-20", "lessons": [{"pair": 1, "time": "08:30–10:05", "subject": "Захист інформації"}]}]}
    tr = {"late_accepting": [{"course": "Веб-програмування", "work": "ЛР 4", "due": "2026-11-13T01:00+02:00"}],
          "urgent": [], "no_due_date": [{"course": "Захист інформації", "work": "ЛР 5"}]}
    morning = day.build(sched, tr, datetime(2026, 11, 19, 9, tzinfo=todo.KYIV))["summary"]
    assert "Сьогодні: 1 пара" in morning and "ЛР 4" in morning and "Захист" not in morning
    evening = day.build(sched, tr, datetime(2026, 11, 19, 20, tzinfo=todo.KYIV))["summary"]
    assert "більше немає" in evening and "Завтра" in evening and "ЛР 5" in evening


def test_submit_off_by_default_and_journal(tmp_path, monkeypatch):
    from pns_mcp import server
    monkeypatch.delenv("PNS_ALLOW_SUBMIT", raising=False)
    assert not server.submit_allowed()
    for on in ("1", "true", "True", "так"):
        monkeypatch.setenv("PNS_ALLOW_SUBMIT", on)
        assert server.submit_allowed()
    monkeypatch.setenv("PNS_ALLOW_SUBMIT", "0")
    assert not server.submit_allowed()
    monkeypatch.setattr(server, "COURSES_DIR", tmp_path)
    server._journal({"assignment": "ЛР 5", "cmid": 7, "files": ["Малик_ЛР5.docx"], "result": "✅ здано"})
    server._journal({"assignment": "ЛР 6", "cmid": 8, "files": ["a.zip"], "result": "❌ помилка"})
    text = (tmp_path / "Журнал здач.md").read_text(encoding="utf-8")
    assert text.count("| Коли |") == 1 and "ЛР 5 (cmid 7) | Малик_ЛР5.docx | ✅ здано" in text and "ЛР 6" in text


CARD_XLSX = """## титул

2. НАКОПИЧУВАННЯ БАЛІВ З НАВЧАЛЬНОЇ ДИСЦИПЛІНИ
Контрольні заходи | Навчальні тижні | Сесія | S
1 | 2 | 3 | 4 | 5 | 6 | 7 | 8 | 9 | 10 | 11 | 12 | 13 | 14 | 15 | 16 | 17
Кількість балів
Поточний контроль | Експрес-опитування | 0
Лабораторні завдання | 5 | 5 | 10 | 10 | 10 | 10 | 50
Контрольна робота | 5 | 5 | 10
Підсумковий контроль | Екзамен | 40 | 40
ВСЬОГО балів на тиждень | 0 | 5 | 100
"""


def test_points_card_and_breakdown():
    from pns_mcp.moodle import points
    card = points.parse_card(CARD_XLSX)
    assert [(a["kind"], a["total"]) for a in card] == [("lab", 50), ("control", 10), ("exam", 40)]
    assert card[0]["items"] == [5, 5, 10, 10, 10, 10]
    assert points.parse_card("НАКОПИЧУВАННЯ БАЛІВ\nНЗ 9\nНЗ 10\n") == []          # pdf-текст — не розбираємо
    items = [{"name": "ЛР 1", "grade": 5.0, "range_raw": "0–5", "status": "graded"},
             {"name": "ЛР 2", "grade": None, "range_raw": "0–10", "status": "submitted"},
             {"name": "ЛР 3", "grade": None, "range_raw": "0–10", "status": "not_submitted", "url": "old"},
             {"name": "ЛР 4", "grade": None, "range_raw": "0–10", "status": "not_submitted"},
             {"name": "Папка для робіт перескладання", "grade": None, "range_raw": "0–40", "status": "not_submitted"},
             {"name": "Загальна", "grade": 5.0, "range_raw": "0–100", "is_agg": True}]
    r = points.build("Веб", items, 5.0, card, "екзамен", "01.11.2026", stale={"old"})
    assert (r["current"], r["earned"]) == (5.0, 5.0) and r["not_submitted"] == ["ЛР 4"]
    # не в журналі: лаби 50 − (5+10+10) = 25, контрольна 10, екзамен 40
    assert r["can_still_get"] == 10 + 10 + 25 + 10 + 40 and "Не рахую 2" in r["summary"]
    assert "74 (C) — бракує 69" in r["summary"]


def test_naming_rule_from_condition():
    from pns_mcp.moodle import naming
    text = ("Завантажте архів папки recipe-page_Прізвище_ЛР4 із файлами. Personal Information — ім'я та "
            "прізвище, місто.")
    assert naming.patterns(text) == ["recipe-page_Прізвище_ЛР4"]                 # «прізвище» в реченні — не зразок
    assert naming.check(["recipe-page_Malyk_ЛР4.zip"], text)["ok"]               # прізвище латиницею — ок
    assert naming.check(["recipe page Малик ЛР4.zip"], text)["ok"]
    assert naming.check(["lab4.zip"], text)["bad"] == ["lab4.zip"]
    assert naming.check(["x.zip"], "Звіт здайте у форматі pdf") is None          # правила немає — мовчимо


def test_points_parse_pdf_layout_rows():
    """pdf тех. карти після pdf_table_text: клітинки через « | », як у xlsx."""
    from pns_mcp.moodle import points
    rows = ("НАКОПИЧУВАННЯ БАЛІВ З НАВЧАЛЬНОЇ ДИСЦИПЛІНИ\n"
            "Контрольні заходи | Навчальні тижні | Сесія\n"
            "1 | 2 | 3 | 4 | 5\n"
            "Кількість балів\n"
            "Лабораторні заняття | 12 | 12 | 14 | 14 | 14 | 16 | 18 | 100\n"
            "ВСЬОГО балів на тиждень | 12 | 12 | 100\n")
    card = points.parse_card(rows)
    assert card == [{"name": "Лабораторні заняття", "kind": "lab", "total": 100.0,
                     "items": [12.0, 12.0, 14.0, 14.0, 14.0, 16.0, 18.0]}]


def test_points_parse_label_below_and_unlabeled_total():
    """«Підсумковий контроль | 40», а «Екзамен» рядком нижче; рядок тижневих сум без підпису — не робота."""
    from pns_mcp.moodle import points
    head = "НАКОПИЧУВАННЯ БАЛІВ\nКонтрольні заходи | Навчальні тижні | Сесія | S\nКількість балів\n"
    exam_below = head + ("Поточний контроль | Захист лабораторних робіт | 6 | 6 | 6 | 6 | 6 | 5 | 5 | 40\n"
                         "Письмова контрольна робота | 10 | 10 | 20\n0\n0\nПідсумковий контроль | 40\nЕкзамен\n"
                         "ВСЬОГО балів на тиждень | 0 | 6 | 100\n")
    assert [(a["kind"], a["total"]) for a in points.parse_card(exam_below)] == [
        ("lab", 40), ("control", 20), ("exam", 40)]
    zalik = head + ("Поточний контроль | Доповідь/презентація | 5 | 5 | 5 | 15\nЗавдання за темами | 5 | 5 | 35\n"
                    "Есе | 5 | 5\nКомпетентнісно-орієнтоване завдання | 10 | 10 | 10 | 30\nКР | 15 | 15\nЗалік\n"
                    "Підсумковий контроль | 0 | 5 | 15 | 5 | 5 | 5 | 5 | 5 | 10 | 5 | 100\n")
    assert sum(a["total"] for a in points.parse_card(zalik)) == 100
