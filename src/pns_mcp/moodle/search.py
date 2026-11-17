"""Глобальный поиск Moodle ПНС (/search/index.php).

Вкладки поиска — параметр cat: core-all (усі), core-course-content (зміст курсу),
core-courses (курси), core-users (користувачі).
Результаты — блоки div.result: заголовок-ссылка, и строка контекста с курсом.
"""
from __future__ import annotations

from dataclasses import dataclass

import httpx
from bs4 import BeautifulSoup

CATEGORIES = ("core-all", "core-course-content", "core-courses", "core-users")


@dataclass
class SearchHit:
    title: str
    url: str
    course: str
    course_url: str


def search(client: httpx.Client, query: str, category: str = "core-course-content",
           my_courses_only: bool = False) -> list[SearchHit]:
    """Результаты поиска Moodle. Пустой список — нічого не знайдено."""
    r = client.get("/search/index.php", params={
        "q": query, "title": "", "timestart": 0, "timeend": 0,
        "mycoursesonly": int(my_courses_only), "cat": category,
    })
    r.raise_for_status()
    return parse_results(r.text)


def parse_results(html: str) -> list[SearchHit]:
    soup = BeautifulSoup(html, "lxml")
    hits: list[SearchHit] = []
    for block in soup.select("div.search-results div.result"):
        link = block.select_one("h4.result-title a")
        if link is None:
            continue
        course_link = None
        for a in block.select(".result-context-info a"):
            if a.get_text(strip=True).startswith("В курсі"):
                course_link = a
                break
        hits.append(SearchHit(
            title=link.get_text(" ", strip=True),
            url=link.get("href", ""),
            course=course_link.get_text(" ", strip=True).removeprefix("В курсі").strip() if course_link else "",
            course_url=course_link.get("href", "") if course_link else "",
        ))
    return hits
