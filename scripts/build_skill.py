"""Зібрати скіл pns-hneu у zip для завантаження в Claude Desktop / claude.ai.

    uv run python scripts/build_skill.py      →  dist/pns-hneu-skill.zip

У архіві тека pns-hneu/ із SKILL.md у корені — такий формат очікує Claude.
"""
from __future__ import annotations

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "pns-hneu"
OUT = ROOT / "dist" / "pns-hneu-skill.zip"


def main() -> None:
    OUT.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(SKILL.rglob("*")):
            if f.is_file():
                z.write(f, Path("pns-hneu") / f.relative_to(SKILL))
    print(OUT)


if __name__ == "__main__":
    main()
