"""Зібрати розширення Claude Desktop: dist/pns-mcp.mcpb.

    uv run python scripts/build_mcpb.py

Тип "uv" (маніфест 0.4): Python і залежності ставить сам Claude Desktop, людині не треба
ні терміналу, ні git — лише двічі клацнути файл і ввести логін і пароль ПНС у вікні.
Версії Python і бібліотек — рівно ті, з якими пройшли тести (3.12, uv.lock).
Проходження тестів ПНС у розширення не винесено: вмикається лише у вікні налаштувань
встановленої програми.
Пакує офіційна утиліта `@anthropic-ai/mcpb` (через npx), вона ж перевіряє маніфест.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "dist"
STAGE = OUT / "mcpb"
MCPB = "@anthropic-ai/mcpb@2.1.2"   # прибита версія: схема типу uv ще експериментальна

ENTRY = '''"""Точка входу розширення: src/ у шлях, далі звичайний сервер pns-mcp."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "src"))
os.environ.setdefault("PNS_BUNDLE", "1")

from pns_mcp.server import main  # noqa: E402

main()
'''


def manifest(version: str, description: str) -> dict:
    return {
        "manifest_version": "0.4",
        "name": "pns-mcp",
        "display_name": "ПНС ХНЕУ",
        "version": version,
        "description": "Помічник з навчання для ПНС ХНЕУ: що здати, предмети, оцінки, тех. карти, лаби.",
        "long_description": description,
        "author": {"name": "PNS-Dashboard"},
        "icon": "icon.png",
        "server": {
            "type": "uv",
            "entry_point": "server.py",
            "mcp_config": {
                "command": "uv",
                "args": ["run", "--directory", "${__dirname}", "server.py"],
                "env": {
                    "PNS_USERNAME": "${user_config.pns_username}",
                    "PNS_PASSWORD": "${user_config.pns_password}",
                    "PNS_COURSES_DIR": "${user_config.courses_dir}",
                    "PNS_ALLOW_SUBMIT": "${user_config.allow_submit}",
                },
            },
        },
        "user_config": {
            "pns_username": {"type": "string", "title": "Логін ПНС", "required": True,
                             "description": "Той самий, що на pns.hneu.edu.ua (номер студента чи пошта)."},
            "pns_password": {"type": "string", "title": "Пароль ПНС", "required": True, "sensitive": True,
                             "description": "Пароль від pns.hneu.edu.ua. Зберігається лише на цьому комп'ютері."},
            "allow_submit": {"type": "boolean", "title": "Дозволити здачу робіт", "required": False,
                             "default": False,
                             "description": "Агент зможе здавати роботи в ПНС — кожну лише після твого «так». "
                                            "Вимкнено: він тільки перевіряє роботу й дає посилання."},
            "courses_dir": {"type": "directory", "title": "Тека для курсів", "required": False,
                            "default": "${HOME}/ПНС",
                            "description": "Куди вивантажувати курси для лаб (sync_course)."},
        },
        "tools_generated": True,
        "prompts_generated": True,
        "compatibility": {"platforms": ["darwin", "win32", "linux"], "runtimes": {"python": ">=3.11.5"}},
        "keywords": ["ПНС", "ХНЕУ", "moodle", "навчання"],
        "license": "MIT",
    }


def main() -> int:
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    if STAGE.exists():
        shutil.rmtree(STAGE)
    (STAGE / "src").mkdir(parents=True)
    shutil.copytree(ROOT / "src" / "pns_mcp", STAGE / "src" / "pns_mcp",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "connector.py", "hosted.py"))
    shutil.copy(ROOT / "docs" / "icon.png", STAGE / "icon.png")
    shutil.copy(ROOT / "LICENSE", STAGE / "LICENSE")
    (STAGE / "server.py").write_text(ENTRY, encoding="utf-8")
    # лише залежності, без [build-system]: uv ставить їх, а сам пакет береться з src/ (див. ENTRY)
    deps = "\n".join(f'    "{d}",' for d in meta["dependencies"])
    (STAGE / "pyproject.toml").write_text(
        f'[project]\nname = "pns-mcp-bundle"\nversion = "{meta["version"]}"\n'
        f'requires-python = "{meta["requires-python"]}"\ndependencies = [\n{deps}\n]\n', encoding="utf-8")
    # лише тут, не в корені: там цей файл змусив би uv під час оновлення клону перебудувати .venv
    # просто під програмою, що працює
    (STAGE / ".python-version").write_text("3.12\n", encoding="utf-8")
    shutil.copy(ROOT / "uv.lock", STAGE / "uv.lock")            # звідси uv бере версії, а зайве викине
    subprocess.run([shutil.which("uv") or "uv", "lock", "--quiet", "--directory", str(STAGE)], check=True)
    (STAGE / "manifest.json").write_text(
        json.dumps(manifest(meta["version"], meta["description"]), ensure_ascii=False, indent=2), encoding="utf-8")
    target = OUT / "pns-mcp.mcpb"                                # без версії: посилання на останній реліз не міняється
    npx = shutil.which("npx") or "npx"
    for args in (["validate", str(STAGE / "manifest.json")], ["pack", str(STAGE), str(target)]):
        r = subprocess.run([npx, "-y", MCPB, *args], capture_output=True, text=True)
        print((r.stdout + r.stderr).strip())
        if r.returncode != 0:
            return r.returncode
    print(f"\nГотово: {target.relative_to(ROOT)}, версія {meta['version']}. Ставиться подвійним кліком у Claude Desktop.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
