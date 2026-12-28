"""Тести ПНС (mod/quiz) без мережі: розбір сторінок, відповідь → поля форми, запити.

Сторінки тесту (view.php) — справжня верстка ПНС (листопад 2026, sesskey замінено);
сторінка спроби — tests/fixtures/quiz_attempt.html, скорочена за верстку Moodle 4.x.
"""
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest

from pns_mcp import server
from pns_mcp.moodle import quiz

ATTEMPT = (Path(__file__).parent / "fixtures" / "quiz_attempt.html").read_text(encoding="utf-8")

VIEW_NEW = """<div id="region-main"><div role="main"><h2>Тест 9. Тактична підготовка</h2><div class="box py-3 quizinfo"><p>Кількість дозволених спроб: 1</p> <p>Тест відкритий з п'ятниця, 13 листопада 2026, 08:30</p> <p>Тест закривається: п'ятниця, 25 грудня 2026, 23:59</p> <p>Обмеження в часі: 30 хв</p> </div><div class="box py-3 quizattempt"><div class="singlebutton quizstartbuttondiv"> <form method="post" action="https://pns.hneu.edu.ua/mod/quiz/startattempt.php"> <input type="hidden" name="cmid" value="789165"> <input type="hidden" name="sesskey" value="SESS"> <button type="submit" class="btn btn-secondary" id="single_button1" title="">Почати тестування</button> </form> </div> <form autocomplete="off" action="https://pns.hneu.edu.ua/mod/quiz/startattempt.php" method="post" accept-charset="utf-8" id="mod_quiz_preflight_form" class="mform"> <div style="display: none;"><input name="cmid" type="hidden" value="789165"> <input name="sesskey" type="hidden" value="SESS"> <input name="_qf__mod_quiz_preflight_check_form" type="hidden" value="1"> </div> <fieldset class="clearfix" id="id_honestycheckheader"> <legend class="ftoggler">Обмеження в часі</legend> <div class="fcontainer clearfix"> <div class="col-md-9 form-inline felement" data-fieldtype="static"> <div class="form-control-static"> Ваша спроба матиме обмежений час у 30 хв. Ви впевнені, що хочете почати зараз? </div> </div> </div></fieldset> <input type="submit" class="btn btn-primary " name="submitbutton" id="id_submitbutton" value="Почати спробу"> <input type="submit" class="btn btn-secondary " name="cancel" id="id_cancel" value="Скасувати"> </form></div></div></div>
<script>/* page-mod-quiz-view */</script>"""

VIEW_DONE = """<div id="region-main"><div role="main"><h2>Тест 8. Інженерна підготовка та мінна безпека</h2><div class="box py-3 quizinfo"><p>Кількість дозволених спроб: 1</p> <p>Обмеження в часі: 15 хв</p> </div><h3>Результати ваших попередніх спроб</h3><table class="generaltable quizattemptsummary"> <thead> <tr> <th class="header c0" scope="col">Стан</th> <th class="header c1 lastcol" scope="col">Огляд</th> </tr> </thead> <tbody><tr class="lastrow"> <td class="cell c0">Завершено<span class="statedetails">Здано п'ятниця, 20 листопада 2026, 17:15</span></td> <td class="cell c1 lastcol"><span class="noreviewmessage">Немає допуску</span></td> </tr> </tbody> </table> <div class="box py-3 quizattempt"><p>У Вас більше немає спроб</p> <div class="continuebutton"> <form method="get" action="https://pns.hneu.edu.ua/course/view.php"> <input type="hidden" name="id" value="13223"> <button type="submit" class="btn btn-secondary">Повернутися до курсу</button> </form> </div></div></div></div>"""

SUMMARY = """<div id="region-main"><table class="generaltable quizsummaryofattempt"><thead><tr><th>Питання</th><th>Статус</th></tr></thead><tbody>
<tr><td class="cell c0"><a href="#">1</a></td><td class="cell c1">Відповідь збережено</td></tr>
<tr><td class="cell c0">2</td><td class="cell c1">Відповіді ще не було</td></tr></tbody></table>
<div class="controls"><div class="singlebutton"><form method="post" action="https://pns.hneu.edu.ua/mod/quiz/processattempt.php"><input type="hidden" name="attempt" value="1936608"><input type="hidden" name="finishattempt" value="1"><input type="hidden" name="timeup" value="0"><input type="hidden" name="slots" value=""><input type="hidden" name="cmid" value="789164"><input type="hidden" name="sesskey" value="SESS"><button type="submit">Відправити все та завершити</button></form></div></div></div>
<script>M.mod_quiz.timer.init(Y, 600, false);</script>"""


def _page() -> quiz.AttemptPage:
    return quiz.parse_attempt_page(ATTEMPT)


def _q(number: str) -> quiz.Question:
    return next(q for q in _page().questions if q.number == number)


def test_attempt_page_meta():
    p = _page()
    assert (p.attempt, p.cmid, p.page, p.pages, p.time_left) == (1936608, 789164, 0, 3, 811)
    assert [n["number"] for n in p.nav] == [str(i) for i in range(1, 8)]
    assert p.nav[1]["state"] == "Відповідь збережено"
    assert [q.number for q in p.questions] == ["1", "2", "3", "4", "5"]
    assert p.form["sesskey"] == "SESS" and "next" not in p.current       # кнопка — не поле


def test_question_views():
    v1 = quiz.question_view(_q("1"))
    assert v1["choices"] == ["ПФМ-1С “Пелюстка”", "МОН-50", "ТМ-62"]
    assert [r["images"][0]["name"] for r in v1["rows"]] == ["ТМ-62.jpg", "МОН-50.jpg"]   # назва — підказка
    assert "saved" not in v1
    v2 = quiz.question_view(_q("2"))
    assert v2["options"][0] == "a) позначати на місцевості виявлені міни" and v2["saved"] == ["a"]
    v3 = quiz.question_view(_q("3"))
    assert v3["options"] == ["a) круговий", "b) три", "c) два"]                # без «Очистити мій вибір»
    assert v3["answer_format"].startswith("одна літера")
    assert quiz.question_view(_q("4"))["options"] == ["a) Правда", "b) Неправда"]
    assert quiz.question_view(_q("5"))["answer_format"] == "текст або число"


def test_fields_for_every_kind():
    f = quiz.fields_for(_q("1"), ["ТМ-62", "мон-50"])
    assert (f["q1936608:1_sub0"], f["q1936608:1_sub1"]) == ("3", "2")
    assert f["q1936608:1_:sequencecheck"] == "1"
    assert quiz.fields_for(_q("1"), "ТМ-62; МОН-50")["q1936608:1_sub1"] == "2"
    f = quiz.fields_for(_q("2"), "ac")
    assert (f["q1936608:2_choice0"], f["q1936608:2_choice1"], f["q1936608:2_choice2"]) == ("1", "0", "1")
    f = quiz.fields_for(_q("2"), ["b", "подавати команди"])
    assert (f["q1936608:2_choice0"], f["q1936608:2_choice1"], f["q1936608:2_choice2"]) == ("0", "1", "1")
    assert quiz.fields_for(_q("3"), "c")["q1936608:3_answer"] == "2"
    assert quiz.fields_for(_q("3"), "C.")["q1936608:3_answer"] == "2"
    assert quiz.fields_for(_q("3"), "два")["q1936608:3_answer"] == "2"
    assert quiz.fields_for(_q("4"), "Правда")["q1936608:4_answer"] == "1"
    assert quiz.fields_for(_q("4"), "b")["q1936608:4_answer"] == "0"
    assert quiz.fields_for(_q("5"), 110)["q1936608:5_answer"] == "110"


@pytest.mark.parametrize("number,answer,needle", [
    ("1", ["ТМ-62"], "треба 2"),
    ("1", ["ТМ-62", "ПМН-2"], "Немає варіанта"),
    ("3", "чотири", "Немає варіанта"),
    ("3", ["a", "b"], "одна відповідь"),
])
def test_fields_for_rejects(number, answer, needle):
    with pytest.raises(quiz.QuizError, match=needle):
        quiz.fields_for(_q(number), answer)


def _mock(handler) -> httpx.Client:
    return httpx.Client(base_url="https://pns.hneu.edu.ua", transport=httpx.MockTransport(handler),
                        follow_redirects=True)


def test_save_page_keeps_other_answers():
    sent = {}

    def handler(req: httpx.Request) -> httpx.Response:
        sent["url"] = str(req.url)
        sent["data"] = {k: v[-1] for k, v in parse_qs(req.content.decode()).items()}
        return httpx.Response(200, text=ATTEMPT)

    p = _page()
    q3 = _q("3")
    with _mock(handler) as c:
        quiz.save_page(c, p, {q3.slot: quiz.fields_for(q3, "c")})
    d = sent["data"]
    assert sent["url"].startswith("https://pns.hneu.edu.ua/mod/quiz/processattempt.php")
    assert d["q1936608:3_answer"] == "2"
    assert d["q1936608:2_choice0"] == "1"           # раніше збережене питання 2 не стерлось
    assert d["nextpage"] == "0" and d["thispage"] == "0" and d["sesskey"] == "SESS"
    assert d["slots"] == "1,2,3,4,5" and "next" not in d


def test_view_parsing():
    v = quiz.parse_view(VIEW_NEW)
    assert v["name"] == "Тест 9. Тактична підготовка"
    assert (v["time_limit"], v["attempts_allowed"], v["can_start"], v["can_continue"]) == ("30 хв", "1", True, False)
    assert v["preflight"]["submit"] == "Почати спробу" and not v["preflight"]["needs_password"]
    done = quiz.parse_view(VIEW_DONE)
    assert not done["can_start"] and done["messages"] == ["У Вас більше немає спроб"]
    assert done["attempts"][0]["Стан"].startswith("Завершено")


def test_start_uses_preflight_and_returns_attempt():
    posted = {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/mod/quiz/view.php":
            return httpx.Response(200, text=VIEW_NEW)
        if req.url.path == "/mod/quiz/startattempt.php":
            posted.update({k: v[-1] for k, v in parse_qs(req.content.decode()).items()})
            return httpx.Response(303, headers={"location": "/mod/quiz/attempt.php?attempt=55&cmid=789165"})
        return httpx.Response(200, text=ATTEMPT)

    with _mock(handler) as c:
        assert quiz.start(c, 789165) == 55
    assert posted == {"cmid": "789165", "sesskey": "SESS", "_qf__mod_quiz_preflight_check_form": "1",
                      "submitbutton": "Почати спробу"}


def test_summary_and_finish():
    s = quiz.parse_summary(SUMMARY)
    assert s["questions"] == [{"number": "1", "status": "Відповідь збережено"},
                              {"number": "2", "status": "Відповіді ще не було"}]
    assert s["time_left"] == 600
    posted = {}

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/mod/quiz/summary.php":
            return httpx.Response(200, text=SUMMARY)
        if req.url.path == "/mod/quiz/view.php":
            return httpx.Response(200, text=VIEW_DONE)
        posted.update({k: v[-1] for k, v in parse_qs(req.content.decode()).items()})
        return httpx.Response(303, headers={"location": "/mod/quiz/view.php?id=789164"})

    with _mock(handler) as c:
        url = quiz.finish(c, 1936608, 789164)
    assert url.endswith("/mod/quiz/view.php?id=789164")
    assert posted["finishattempt"] == "1" and posted["attempt"] == "1936608" and posted["sesskey"] == "SESS"


def test_quiz_off_by_default(monkeypatch):
    monkeypatch.delenv("PNS_ALLOW_QUIZ", raising=False)
    assert not server.quiz_allowed()
    # вимкнено — агент бачить лише quiz_start (спроби, час, термін); з дозволом решту перевіряє scripts/smoke.py
    assert {t.name for t in server.mcp._tool_manager.list_tools() if "quiz" in t.name} == {"quiz_start"}
    monkeypatch.setenv("PNS_ALLOW_QUIZ", "1")
    assert server.quiz_allowed()


# ── етап 2: огляд, «назад», налаштування, згода на відправку ──────────────────

REVIEW = """<div id="region-main"><div role="main">
<div id="question-77-3" class="que multichoice deferredfeedback correct"><div class="info"><h3 class="no">Питання <span class="qno">3</span></h3><div class="state">Правильно</div><div class="grade">Балів 1,00 з 1,00</div></div><div class="content"><div class="formulation clearfix"><div class="qtext"><p>Скільки секторів для стрільби облаштовують в окопі для кулемета?</p></div><div class="answer">
<div class="r0"><input type="radio" name="q77:3_answer" value="0" id="q77:3_answer0" aria-labelledby="q77:3_answer0_label" disabled="disabled" /><div id="q77:3_answer0_label"><span class="answernumber">a. </span><div>круговий</div></div></div>
<div class="r1"><input type="radio" name="q77:3_answer" value="1" id="q77:3_answer1" aria-labelledby="q77:3_answer1_label" disabled="disabled" /><div id="q77:3_answer1_label"><span class="answernumber">b. </span><div>три</div></div></div>
<div class="r0"><input type="radio" name="q77:3_answer" value="2" id="q77:3_answer2" aria-labelledby="q77:3_answer2_label" disabled="disabled" checked="checked" /><div id="q77:3_answer2_label"><span class="answernumber">c. </span><div>два</div></div></div>
</div></div></div></div>
<div id="question-77-4" class="que truefalse deferredfeedback incorrect"><div class="info"><h3 class="no">Питання <span class="qno">4</span></h3><div class="grade">Балів 0,00 з 1,00</div></div><div class="content"><div class="formulation clearfix"><div class="qtext"><p>Мінімальна безпечна відстань від БпЛА — 300 м.</p></div><div class="answer">
<div class="r0"><input type="radio" name="q77:4_answer" value="1" id="q77:4_answertrue" disabled="disabled" /><label for="q77:4_answertrue">Правда</label></div>
<div class="r1"><input type="radio" name="q77:4_answer" value="0" id="q77:4_answerfalse" disabled="disabled" checked="checked" /><label for="q77:4_answerfalse">Неправда</label></div>
</div></div></div></div>
</div></div>"""


def test_parse_review_states_marks_and_same_key_as_attempt():
    from pns_mcp.moodle import quiz_store
    rev = quiz.parse_review(REVIEW)
    assert [(r["number"], r["state"], r["mark"], r["max"], r["chosen"]) for r in rev] == [
        ("3", "correct", 1.0, 1.0, ["два"]), ("4", "incorrect", 0.0, 1.0, ["Неправда"])]
    # той самий ключ, що й у питання під час спроби (інший usage id, ті самі текст і варіанти)
    k_review = quiz_store.key_for(rev[0]["text"], rev[0]["rows"], rev[0]["options"])
    assert k_review == quiz_store.view_key(quiz.question_view(_q("3")))


def test_describe_and_saved_labels():
    assert quiz.describe_answer(_q("3"), "c") == ["два"]
    assert quiz.describe_answer(_q("2"), "ca") == ["подавати команди (сигнали) при виявленні мін",
                                                   "позначати на місцевості виявлені міни"]
    assert quiz.describe_answer(_q("1"), ["ТМ-62", "МОН-50"]) == ["ТМ-62", "МОН-50"]
    assert quiz.saved_labels(_q("2")) == ["позначати на місцевості виявлені міни"]
    assert quiz.saved_labels(_q("3")) == []


@pytest.mark.parametrize("sequential,expected", [(False, True), (True, False)])
def test_probe_back(sequential, expected):
    asked = []

    def handler(req: httpx.Request) -> httpx.Response:
        page = int(req.url.params.get("page", 0))
        asked.append(page)
        shown = 1 if sequential else page            # послідовна: ПНС завжди віддає поточну (1)
        return httpx.Response(200, text=ATTEMPT.replace('name="thispage" value="0"', f'name="thispage" value="{shown}"'))

    with _mock(handler) as c:
        assert quiz.probe_back(c, 1936608, 789164, 1) is expected
        assert asked == [1, 0]                           # лише сторінки спроби, жодного виходу
        with pytest.raises(quiz.QuizError):
            quiz.probe_back(c, 1, 1, 0)


class _FakeWS:
    def __init__(self, **quiz_over):
        self.quiz = {"id": 47315, "coursemodule": 789164, "name": "Тест 8", "timelimit": 900,
                     "overduehandling": "autosubmit", "graceperiod": 0, "attempts": 1, "grademethod": 1,
                     "navmethod": "free", "browsersecurity": "-", "sumgrades": 15, "grade": 9, **quiz_over}

    def call(self, fn, **kw):
        return {
            "core_course_get_course_module": {"cm": {"course": 13223, "name": "Тест 8"}},
            "mod_quiz_get_quizzes_by_courses": {"quizzes": [self.quiz]},
            "mod_quiz_get_quiz_access_information": {"activerulenames": ["quizaccess_timelimit"]},
            "mod_quiz_get_user_attempts": {"attempts": [{"id": 1936608, "attempt": 1, "state": "finished",
                                                         "sumgrades": 15, "timestart": 1, "timefinish": 2}]},
            "mod_quiz_get_user_best_grade": {"hasgrade": True, "grade": 9},
            "core_course_get_courses_by_field": {"courses": [{"fullname": "Основи національного спротиву, гр. 1"}]},
        }[fn]


def test_settings_warnings_and_block():
    s = quiz.settings(_FakeWS(), 789164)
    assert (s["course_id"], s["best_grade"], s["attempts"][0]["sumgrades"]) == (13223, 9, 15)
    w = " ".join(quiz.warnings(s))
    assert "15 хв" in w and "сам відправить" in w and "Спроб лишилось: 0 з 1" in w and "не виходити" in w
    assert "повернутись НЕ можна" not in w and not quiz.blocked(s)
    seq = quiz.settings(_FakeWS(navmethod="sequential", overduehandling="autoabandon", attempts=3), 789164)
    w = " ".join(quiz.warnings(seq))
    assert "повернутись НЕ можна" in w and "НЕ зараховується" in w and "найвища оцінка" in w
    assert "Safe Exam Browser" in quiz.blocked(quiz.settings(_FakeWS(browsersecurity="safebrowser"), 789164))


def _offline_server(monkeypatch, data: dict):
    """quiz_finish без мережі: сесія-заглушка, сторінка й підсумок — з фікстур, відправка заборонена."""
    monkeypatch.setenv("PNS_ALLOW_QUIZ", "1")
    monkeypatch.setattr(server, "_single", lambda account: "x")
    monkeypatch.setattr(server, "_run", lambda name, fn: fn(SimpleNamespace(client=None, username="x")))
    monkeypatch.setattr(quiz, "get_page", lambda *a, **k: _page())
    monkeypatch.setattr(quiz, "summary", lambda *a, **k: quiz.parse_summary(SUMMARY))
    monkeypatch.setattr(server, "_quiz_settings", lambda *a, **k: {})
    monkeypatch.setattr(server, "_quiz_store", lambda *a, **k: SimpleNamespace(load=lambda attempt: data))

    def boom(*a, **k):
        raise AssertionError("відправка не мала статись")
    monkeypatch.setattr(quiz, "finish", boom)


def test_finish_needs_user_confirmation(monkeypatch):
    data = {"questions": {"k": {"number": "3", "answer": ["два"], "confidence": 0.5, "source": ""}}}
    _offline_server(monkeypatch, data)
    preview = server.quiz_finish(1936608)
    assert "auto_submit" not in preview and "відправляй" in preview["next"]
    assert preview["doubts"][0]["number"] == "3"                 # сумнів із припущенням — людині
    assert preview["unanswered"] == ["2"]
    with pytest.raises(PermissionError, match="відправляй"):
        server.quiz_finish(1936608, confirm=True)


def test_old_auto_submit_archive_does_not_skip_review(monkeypatch):
    """Архіви старих спроб могли мати auto_submit=True — відправки без перегляду це не вмикає."""
    _offline_server(monkeypatch, {"auto_submit": True, "questions": {}})
    with pytest.raises(PermissionError, match="відправляй"):
        server.quiz_finish(1936608, confirm=True)


def test_browser_attempt_is_not_touched_by_api_tools():
    server._browser_attempts.add(424242)
    try:
        for call in (lambda: server.quiz_answer(424242, {"1": "a"}), lambda: server.quiz_attempt(424242),
                     lambda: server.quiz_finish(424242), lambda: server.quiz_probe_back(424242)):
            with pytest.raises(RuntimeError, match="режимі браузера"):
                call()
    finally:
        server._browser_attempts.discard(424242)
