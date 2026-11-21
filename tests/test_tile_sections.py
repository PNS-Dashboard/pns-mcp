"""Секції курсу-«плитки» добираємо з ?section=N, а у звичайних курсах зайвих запитів у ПНС не робимо."""
from __future__ import annotations

from types import SimpleNamespace

from pns_mcp.moodle import course_page
from pns_mcp.moodle.course_page import PageModule, PageSection


class FakeClient:
    def __init__(self):
        self.calls = []

    def get(self, path, params=None):
        self.calls.append(params["section"])
        return SimpleNamespace(status_code=200, text="sec",
                               url=f"https://pns/course/view.php?id=1&section={params['section']}")


def test_only_tiles_courses_fetch_sections(monkeypatch):
    mod = PageModule(id=7, type="assign", kind="work", name="ЛР 1")
    monkeypatch.setattr(course_page, "parse_course_page",
                        lambda html: [PageSection(num=2, name="Лабораторні", modules=[mod])])

    plain = [PageSection(num=1, name="Секція 1", modules=[mod]), PageSection(num=2, name="Секція 2")]
    c = FakeClient()
    course_page.fill_tile_sections(c, 1, plain, '<body class="format-topics">')
    assert c.calls == [] and plain[1].modules == []        # звичайний курс: порожня секція так і лишається

    tiles = [PageSection(num=1, name="Секція 1", modules=[mod]), PageSection(num=2, name="Секція 2")]
    c = FakeClient()
    course_page.fill_tile_sections(c, 1, tiles, '<body class="format-tiles path-course">')
    assert c.calls == [2]                                   # лише порожня
    assert tiles[1].modules == [mod] and tiles[1].name == "Лабораторні"
