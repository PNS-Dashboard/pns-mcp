"""Сервер стартує як справжній MCP (stdio) і віддає інструменти й меню — без акаунта ПНС.

Ловить те, чого не ловлять юніт-тести: падіння на старті (кодування на Windows, імпорти, залежності).

    uv run python scripts/smoke.py                                       код із цієї теки
    uv run python scripts/smoke.py ~/.local/bin/pns-mcp                  встановлена програма
    uv run python scripts/smoke.py uv run --directory dist/mcpb server.py   розширення Claude Desktop
"""
import asyncio
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def start(command: list[str], quiz: str) -> tuple[str, set[str], set[str]]:
    params = StdioServerParameters(command=command[0], args=command[1:], env={
        "PNS_USERNAME": "", "PNS_PASSWORD": "", "PNS_ALLOW_QUIZ": quiz, "PYTHONIOENCODING": ""})
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            tools = {t.name for t in (await s.list_tools()).tools}
            prompts = {p.name for p in (await s.list_prompts()).prompts}
    assert init.instructions and {"todo", "open_settings", "quiz_start"} <= tools and "what_to_submit" in prompts
    return init.serverInfo.version, tools, prompts


async def main() -> int:
    command = sys.argv[1:] or [sys.executable, "-m", "pns_mcp.server"]
    version, tools, prompts = await start(command, quiz="0")
    _, more_tools, more_prompts = await start(command, quiz="1")
    # тести вимкнено — агент не бачить, чим їх проходити; увімкнено — бачить
    assert more_tools - tools == {"quiz_attempt", "quiz_answer", "quiz_probe_back", "quiz_record", "quiz_finish",
                                  "quiz_history"} and more_prompts - prompts == {"take_quiz"}
    print(f"ok: pns-mcp {version}, {len(tools)} tools, {len(prompts)} prompts")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
