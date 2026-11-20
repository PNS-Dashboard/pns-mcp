"""Зібрати скіли у zip для завантаження в Claude Desktop / claude.ai.

    uv run python scripts/build_skill.py      →  dist/pns-skill.zip, dist/pns-quiz-skill.zip

У кожному архіві тека <скіл>/ із SKILL.md у корені — такий формат очікує Claude.
"""
from __future__ import annotations

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKILLS = ROOT / "skills"


def main() -> None:
    (ROOT / "dist").mkdir(exist_ok=True)
    for skill in sorted(d for d in SKILLS.iterdir() if (d / "SKILL.md").is_file()):
        out = ROOT / "dist" / f"{skill.name}-skill.zip"
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
            for f in sorted(skill.rglob("*")):
                if f.is_file():
                    z.write(f, Path(skill.name) / f.relative_to(skill))
        print(out)


if __name__ == "__main__":
    main()
