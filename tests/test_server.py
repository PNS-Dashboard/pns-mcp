"""Сервер: формат відповідей, паралельні запити, вхід і помилки."""
import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest
from mcp.types import ToolAnnotations

from pns_mcp import config, server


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


def _call(name, **args):
    blocks = asyncio.run(server.mcp.call_tool(name, args))
    return (blocks[0] if isinstance(blocks, tuple) else blocks)[0].text


@pytest.fixture
def extra_tool():
    """Зареєструвати інструмент лише на час тесту."""
    names = []

    def add(fn, annotations=server.READ):
        names.append(fn.__name__)
        server.tool(annotations=annotations)(fn)
    yield add
    for n in names:
        server.mcp._tool_manager._tools.pop(n)


def test_new_password_works_without_restart(env_file):
    config.write({"PNS_USERNAME": "111", "PNS_PASSWORD": "a", "PNS_ALIASES": "Олена"})
    assert '"username":"111"' in _call("list_accounts") and server._resolve("олена") == (["default"], False)
    server._sessions["default"] = SimpleNamespace(fullname="Олена")
    assert "Олена" in _call("list_accounts") and "default" in server._sessions       # нічого не змінилось
    config.write({"PNS_PASSWORD": "b"})
    _call("list_accounts")
    assert "default" not in server._sessions and server._ACCOUNTS["default"] == ("111", "b")


def test_long_tool_does_not_stop_the_server(extra_tool):
    done = threading.Event()

    def slow() -> dict:
        """довга робота"""
        return {"others_worked": done.wait(5)}
    extra_tool(slow)

    async def main():
        task = asyncio.create_task(server.mcp.call_tool("slow", {}))
        await asyncio.sleep(0.05)
        await server.mcp.call_tool("list_accounts", {})
        done.set()
        return await task
    assert "true" in str(asyncio.run(main()))


def test_changes_go_one_by_one_and_reads_together(extra_tool):
    now, most, together = [], [], threading.Barrier(2)

    def quiz_probe() -> str:
        """змінює спробу"""
        now.append(1)
        most.append(len(now))
        time.sleep(0.03)
        now.pop()
        return ""

    def reader() -> str:
        """лише читає"""
        together.wait(5)                       # друге читання має встигнути, поки перше ще йде
        return ""
    extra_tool(quiz_probe, ToolAnnotations(readOnlyHint=False))
    extra_tool(reader)

    async def both(name):
        await asyncio.gather(*(server.mcp.call_tool(name, {}) for _ in range(2)))
    asyncio.run(both("quiz_probe"))
    asyncio.run(both("reader"))
    assert max(most) == 1


def test_one_login_for_parallel_requests(monkeypatch):
    logins, together = [], threading.Barrier(2)
    monkeypatch.setattr(server, "_new_session", lambda name: logins.append(name) or time.sleep(0.03) or SimpleNamespace())
    try:
        with ThreadPoolExecutor(2) as pool:
            a, b = pool.map(lambda _: server._run("zz", lambda s: together.wait(5) and s or s), range(2))
        assert a is b and logins == ["zz"]
        with pytest.raises(server.SessionExpired):
            server._run("zz", lambda s: (_ for _ in ()).throw(server.SessionExpired("вийшов")))
        assert logins == ["zz", "zz"]          # протухла сесія — рівно один перелогін
    finally:
        server._sessions.pop("zz", None)


def test_wrong_password_is_not_hammered(monkeypatch):
    tries = []

    def login(*a):
        tries.append(a)
        raise server.BadCredentials("ні")
    monkeypatch.setattr(server, "login", login)
    monkeypatch.setitem(server._ACCOUNTS, "zz", ("u", "p"))
    for _ in range(3):
        with pytest.raises(RuntimeError, match="open_settings"):
            server._run("zz", lambda s: s)
    assert len(tries) == 1
    server.drop_account("zz")                  # новий пароль — пробуємо одразу
    with pytest.raises(RuntimeError):
        server._run("zz", lambda s: s)
    assert len(tries) == 2
    server.drop_account("zz")


def test_network_errors_are_human():
    pns = httpx.Request("GET", "https://pns.hneu.edu.ua/my/?secret=1")
    cabinet = httpx.Request("GET", "https://cabinet.hneu.edu.ua/x")
    assert "ПНС не відповідає" in server._explain(httpx.ConnectTimeout("", request=pns))
    assert "Кабінет ХНЕУ не відповідає" in server._explain(httpx.HTTPStatusError("", request=cabinet, response=httpx.Response(503)))
    gone = server._explain(httpx.HTTPStatusError("", request=pns, response=httpx.Response(404)))
    assert "немає такої сторінки" in gone and "secret" not in gone
    assert "не відповідає" in server._explain(httpx.ReadTimeout(""))
