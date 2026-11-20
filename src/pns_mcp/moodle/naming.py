"""Правило назви файлу з умови завдання: «recipe-page_Прізвище_ЛР4», «Surname_Lab5».

Роботи повертають за неправильну назву, а саме правило сховане в pdf умови. Шукаємо в тексті
умови зразки з Прізвище / Surname / ПІБ і перевіряємо, чи назва файлу під них підходить.
Прізвище може бути як кирилицею, так і латиницею (минулі здачі бувають «Malyk»), тож на його
місці — будь-яке слово з літер; решта зразка («recipe-page», «ЛР4», «Lab5») — дослівно.
"""
from __future__ import annotations

import re
from pathlib import PurePath

_PLACEHOLDER = r"(?:Прізвище|прізвище|ПРІЗВИЩЕ|Surname|surname|SURNAME|ПІБ|Фамилия|Ім['’]я|Name)"
_SAMPLE = re.compile(rf"[\w\-.]*{_PLACEHOLDER}[\w\-]*(?:\.[a-zA-Z0-9]{{2,5}})?")


def patterns(text: str) -> list[str]:
    """Зразки назв з тексту умови, без повторів, у порядку появи."""
    seen: list[str] = []
    for m in _SAMPLE.finditer(text or ""):
        s = m.group(0).strip("._-")
        if "_" in s or "-" in s or "." in s:       # саме «Прізвище» у реченні — не зразок
            if s not in seen:
                seen.append(s)
    return seen[:5]


def to_regex(sample: str) -> re.Pattern:
    stem = re.sub(r"\.[a-zA-Z0-9]{2,5}$", "", sample)
    parts = re.split(f"({_PLACEHOLDER})", stem)
    rx = "".join(r"[^\W\d_]+" if re.fullmatch(_PLACEHOLDER, p) else
                 re.sub(r"\\-|_|\\ ", "[_ -]", re.escape(p)) for p in parts if p)
    return re.compile(rf"^{rx}$", re.I)


def check(file_names: list[str], text: str) -> dict | None:
    """None — правила в умові не знайшли. Інакше {expected, ok, bad}."""
    samples = patterns(text)
    if not samples:
        return None
    rxs = [to_regex(s) for s in samples]
    bad = [n for n in file_names if not any(rx.match(PurePath(n).stem) for rx in rxs)]
    return {"expected": samples, "ok": not bad, "bad": bad}
