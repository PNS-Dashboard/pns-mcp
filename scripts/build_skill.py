"""Зібрати скіл pns у zip для завантаження в Claude Desktop / claude.ai.

    uv run python scripts/build_skill.py      →  dist/pns-skill.zip

У архіві тека pns/ із SKILL.md у корені — такий формат очікує Claude.
"""
from __future__ import annotations

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "pns"
OUT = ROOT / "dist" / "pns-skill.zip"


def main() -> None:
    OUT.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(SKILL.rglob("*")):
            if f.is_file():
                z.write(f, Path("pns") / f.relative_to(SKILL))
    print(OUT)


if __name__ == "__main__":
    main()
