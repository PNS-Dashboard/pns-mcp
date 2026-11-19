"""Сервер стартує як справжній MCP (stdio) і віддає інструменти й меню — без акаунта ПНС.

Ловить те, чого не ловлять юніт-тести: падіння на старті (кодування на Windows, імпорти,
залежності). Запуск: uv run python scripts/smoke.py
"""
import asyncio
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main() -> int:
    params = StdioServerParameters(command=sys.executable, args=["-m", "pns_mcp.server"],
                                   env={"PNS_USERNAME": "", "PNS_PASSWORD": "", "PYTHONIOENCODING": ""})
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            tools = [t.name for t in (await s.list_tools()).tools]
            prompts = [p.name for p in (await s.list_prompts()).prompts]
    assert init.instructions and "todo" in tools and "what_to_submit" in prompts, (tools, prompts)
    print(f"ok: {len(tools)} tools, {len(prompts)} prompts")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
