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
