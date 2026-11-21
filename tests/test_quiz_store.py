"""Архів тестів без мережі: ключ питання, банк відповідей, висновки між спробами, журнал оцінок."""
from types import SimpleNamespace

from pns_mcp.moodle import quiz_store as qs

Q_TEXT = "Скільки секторів для стрільби облаштовують в окопі для кулемета?"
OPTS = ["круговий", "три", "два"]


def _view(number="3", options=OPTS, letters="abc"):
    return {"number": number, "type": "multichoice", "text": Q_TEXT,
            "options": [f"{lt}) {o}" for lt, o in zip(letters, options)], "answer_format": "одна літера"}


def test_key_ignores_shuffle_letters_and_case():
    a = qs.view_key(_view())
    b = qs.view_key(_view(options=["два", "Круговий", "три"], letters="xyz"))
    assert a == b and len(a) == 12
    assert a != qs.view_key(_view(options=["круговий", "три", "чотири"]))


def test_split_meta_and_doubt():
    assert qs.split_meta("c") == ("c", {})
    val, meta = qs.split_meta({"answer": "c", "confidence": "1.7", "source": "Лекція 2", "x": 1})
    assert val == "c" and meta == {"confidence": 1.0, "source": "Лекція 2"}
    assert qs.is_doubt({"answer": ["два"], "confidence": 0.6, "source": "Лекція 2"})
    assert qs.is_doubt({"answer": ["два"], "confidence": 0.95})               # без джерела — теж сумнів
    assert not qs.is_doubt({"answer": ["два"], "confidence": 0.9, "source": "Лекція 2"})


def _att(attempt, answers: dict, score, per_q=None):
    qsd = {k: {"number": str(n), "text": f"питання {k}", "options": ["a", "b", "c"], "answer": [ans]}
           for n, (k, ans) in enumerate(answers.items(), 1)}
    return {"attempt": attempt, "started_at": f"2026-11-2{attempt}", "questions": qsd,
            "result": {"sumgrades": score, **({"per_question": per_q} if per_q else {})}}


def test_bank_from_review_and_from_score_difference():
    a1 = _att(1, {"k1": "a", "k2": "b"}, 1, per_q={"k1": {"state": "correct"}})
    a2 = _att(2, {"k1": "a", "k2": "c"}, 2)              # змінено лише k2, бал виріс → c правильна
    bank = qs.build_bank([a1, a2])
    assert bank["k1"]["correct"] == ["a"] and bank["k1"]["evidence"].startswith("огляд")
    assert bank["k2"]["correct"] == ["c"] and bank["k2"]["wrong"] == [["b"]]
    assert "1 → 2" in bank["k2"]["evidence"]
    a3 = _att(3, {"k1": "a", "k2": "a"}, 1)              # відносно a2 бал упав: a хибна, c лишається
    bank = qs.build_bank([a1, a2, a3])
    assert bank["k2"]["correct"] == ["c"] and ["a"] in bank["k2"]["wrong"]


def test_two_changes_prove_nothing():
    bank = qs.build_bank([_att(1, {"k1": "a", "k2": "a"}, 0), _att(2, {"k1": "b", "k2": "b"}, 1)])
    assert bank["k1"]["correct"] is None and bank["k2"]["correct"] is None


def test_plan_answers_explores_only_with_highest_grade():
    key = qs.view_key(_view())
    bank = {key: {"text": Q_TEXT, "options": OPTS, "correct": None, "wrong": [["три"]], "evidence": "",
                  "tried": [{"attempt": 1, "answer": ["два"], "score": 1, "confidence": 0.5},
                            {"attempt": 2, "answer": ["три"], "score": 0, "confidence": 0.4}]}}
    tips = qs.plan_answers(bank, [_view()], grademethod=1)
    assert tips["3"]["known_answer"] == ["два"] and not tips["3"]["proven"]
    assert tips["3"]["explore"] == ["круговий"] and tips["3"]["known_wrong"] == [["три"]]
    tips = qs.plan_answers(bank, [_view()], grademethod=2)             # середня — не ризикуємо
    assert "explore" not in tips["3"] and "_note" in tips
    bank[key]["correct"], bank[key]["evidence"] = ["два"], "огляд спроби 1: правильно"
    tips = qs.plan_answers(bank, [_view()], grademethod=1)
    assert tips["3"]["proven"] and "explore" not in tips["3"]


def test_grade_row_and_diff():
    items = [SimpleNamespace(name="Тест 7. Тактика", grade_raw="8", grade=8.0, range_raw="0–9"),
             SimpleNamespace(name="Тест 8. Інженерна підготовка та мінна безпека", grade_raw="9,00",
                             grade=9.0, range_raw="0–9")]
    after = qs.grade_row(items, "Тест 8. Інженерна підготовка та мінна безпека")
    assert after["raw"] == "9,00"
    before = {"raw": "-", "grade": None}
    assert qs.grade_diff(before, after)["grade"] == 9.0
    assert qs.grade_diff(after, after) is None                         # нічого не змінилось
    assert qs.grade_diff(before, {"raw": "-", "grade": None}) is None   # приховано


def test_store_merge_and_readme(tmp_path):
    st = qs.Store(tmp_path, "Основи національного спротиву", "Тест 8. Інженерна: підготовка?")
    assert "?" not in st.dir.name and ":" not in st.dir.name
    key = qs.view_key(_view())
    st.save(1, quiz="Тест 8", mode="api", started_at="2026-11-20T17:00",
            questions={key: {**qs.record(_view()), "answer": ["два"], "confidence": 0.6, "source": "Лекція 2"}})
    st.save(1, questions={key: {"answer": ["два"]}}, result={"sumgrades": 15, "display": "9/9", "source": "ПНС"})
    assert st.load(1)["questions"][key]["confidence"] == 0.6       # знімок ПНС не стер метадані
    bank = st.rebuild()
    text = (st.dir / "README.md").read_text(encoding="utf-8")
    assert "| 1 |" in text and "9/9" in text and "впевненість 60%" in text and key in bank
    st.save_pending({"grade_row": {"raw": "-"}})
    assert st.pending()["grade_row"] == {"raw": "-"}


# Журнал ОНС: тести приховані, видно лише «Загальна» з підказкою агрегації поруч із назвою.
_ONS_GRADES = """<div id="region-main"><table>
<tr><th class="header column-itemname" id="itemname">Елемент оцінювання</th></tr>
<tr><th class="level1 levelodd column-itemname"><i class="icon fa fa-folder" title="Категорія"></i>
Основи національного спротиву</th></tr>
<tr><th class="level1 levelodd baggt b2b column-itemname">
<span class="gradeitemheader" title="Загальна"><img alt="Сума балів"/>Загальна</span>
<div class="gradeitemdescription">Врахувати порожні оцінки.</div></th>
<td class="column-grade">75,00</td><td class="column-range">0–100</td></tr>
</table></div>"""


def _sess(html):
    resp = SimpleNamespace(text=html, raise_for_status=lambda: None)
    return SimpleNamespace(userid=1, client=SimpleNamespace(get=lambda *a, **k: resp))


def test_course_total_snapshot_when_quiz_row_hidden():
    from pns_mcp.moodle import grades
    items = grades.get_course_grades(_sess(_ONS_GRADES), 13223, with_status=False)
    assert [it.name for it in items] == ["Загальна"]                      # без «Врахувати порожні оцінки.»
    assert qs.grade_row(items, "Тест 9. Тактична підготовка") is None     # рядка тесту немає
    before = qs.course_total_row(items)
    assert before == {"grade": 75.0, "raw": "75,00"}
    after = {"grade": 81.82, "raw": "81,82"}
    assert qs.total_change(before, after) == {"before": "75,00", "after": "81,82", "change": 6.82}
    assert qs.total_change(None, after) == {"before": "—", "after": "81,82"}   # знімка до старту не було
    assert qs.total_change(before, None) is None


def test_readme_shows_course_total(tmp_path):
    st = qs.Store(tmp_path, "ОНС", "Тест 9")
    st.save(1, quiz="Тест 9", mode="api", result={
        "display": "6.82/9", "source": "ПНС", "course_total": {"before": "75,00", "after": "81,82", "change": 6.82}})
    st.rebuild()
    assert "75,00 → 81,82 (+6.82)" in (st.dir / "README.md").read_text(encoding="utf-8")
