"""Дерево лише з основного вмісту сторінки Moodle (#region-main).

Сторінка ПНС ~230 КБ, а потрібний нам вміст — десята частина тегів: решта — навігація,
блоки, скрипти. Повне дерево BeautifulSoup — основний CPU синку (профіль на проді,
13.10.2026: ~5 с на акаунт із ~15, а GIL не дає розпаралелити). Тут удвічі швидше;
на 192 живих сторінках парсери дали ідентичний результат.
"""
from __future__ import annotations

from bs4 import BeautifulSoup, SoupStrainer

_MAIN = SoupStrainer(id="region-main")


def main_soup(html: str) -> BeautifulSoup:
    """Лише #region-main; немає такого блоку (інша верстка) — повне дерево, як раніше."""
    soup = BeautifulSoup(html, "lxml", parse_only=_MAIN)
    return soup if soup.find(id="region-main") else BeautifulSoup(html, "lxml")
