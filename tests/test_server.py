"""Формат відповідей інструментів: компактний JSON одним текстовим блоком."""
import asyncio

from pns_mcp import server


def test_tool_output_is_compact_json():
    server._ACCOUNTS["zz"], server._ALIASES["zz"] = ("user", "pwd"), []
    try:
        blocks = asyncio.run(server.mcp.call_tool("list_accounts", {}))
    finally:
        server._ACCOUNTS.pop("zz"), server._ALIASES.pop("zz")
    content = blocks[0] if isinstance(blocks, tuple) else blocks
    assert len(content) == 1                       # список — один блок, не по блоку на елемент
    text = content[0].text
    assert '"account":"zz"' in text and "\n" not in text and "pwd" not in text


def test_cache_ttl_and_forget():
    calls = []
    fetch = lambda: calls.append(1) or len(calls)
    assert server._cached("u1", ("x",), fetch) == 1
    assert server._cached("u1", ("x",), fetch) == 1          # з кешу
    assert server._cached("u2", ("x",), fetch) == 2          # інший акаунт — окремо
    server._forget("u1")
    assert server._cached("u1", ("x",), fetch) == 3          # після здачі — свіже
    old, server.CACHE_TTL = server.CACHE_TTL, 0
    try:
        assert server._cached("u2", ("x",), fetch) == 4      # протухло
    finally:
        server.CACHE_TTL = old
