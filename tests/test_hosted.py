"""Серверний режим: без локальних інструментів, акаунт — лише з токена."""
from pns_mcp import hosted, server


class _P:
    def __getattr__(self, n):
        async def f(*a, **k):
            return None
        return f


def test_hosted_tools_and_isolation():
    app = hosted.build(provider=_P(), issuer_url="https://x.test", resource_url="https://x.test/mcp",
                       credentials=lambda t: ("k", "u", "p"), allowed_hosts=["x.test"])
    names = set(app._tool_manager._tools)
    assert not names & hosted.LOCAL_ONLY and {"todo", "my_semester", "tech_card"} <= names
    # чужий сервер лише читає: ні здачі, ні тестів, ні файлів на своєму диску
    assert not {n for n in names if n.startswith(("submit_", "quiz_", "sync_", "download_"))}
    assert all(t.is_async for t in app._tool_manager._tools.values())
    tok = server.HOSTED_ACCOUNT.set("acc-7")
    try:
        assert server._resolve("all") == (["acc-7"], False)
        assert server._resolve("anna,bob") == (["acc-7"], False)
    finally:
        server.HOSTED_ACCOUNT.reset(tok)


def test_register_drops_stale_session_on_password_change():
    server._sessions["acc-9"] = object()
    hosted._register("acc-9", "u", "p1")
    server._sessions["acc-9"] = s = object()
    hosted._register("acc-9", "u", "p1")
    assert server._sessions["acc-9"] is s           # той самий пароль — сесія лишається
    hosted._register("acc-9", "u", "p2")
    assert "acc-9" not in server._sessions
