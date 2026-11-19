"""Серверний режим: ті самі інструменти, але як віддалений конектор (HTTP + OAuth).

Так pns-mcp підключається в Claude, ChatGPT чи Gemini посиланням, як Google Drive, без
терміналу. Хто саме — вирішує токен підключення: `credentials(token)` повертає логін і
пароль ПНС саме цієї людини (сховище — у застосунку, що хостить, напр. pns-dashboard),
і HOSTED_ACCOUNT прив'язує до нього весь виклик. Параметр account інструментів тут
нічого не важить.

Що прибрано: усе, що читає чи пише диск машини, на якій крутиться сервер (синк курсу,
скачування, здача файлів «з комп'ютера»): на чужому сервері це був би чужий диск.

    app = hosted.build(provider=..., issuer_url=..., resource_url=..., credentials=...)
    starlette_app = app.streamable_http_app()     # /mcp + /authorize /token /register ...
"""
from __future__ import annotations

import functools
from typing import Any, Callable

import anyio
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from pns_mcp import server

# інструменти, яким потрібен диск людини або кілька акаунтів
LOCAL_ONLY = {"list_accounts", "sync_course", "read_course_file", "download_files", "submit_assignment"}

NOTE = """\
Це підключення через інтернет: доступу до диска людини тут немає, тож sync_course,
read_course_file, download_files і submit_assignment недоступні. Умови робіт читай через
assignment і course_overview, тех. карти — tech_card. Здати роботу людина може сама в ПНС
(дай посилання на завдання) або через локальний pns-mcp, де кожна здача — лише після її «так».

"""

Credentials = Callable[[AccessToken], tuple[str, str, str]]   # → (ключ акаунта, логін, пароль)


def _register(key: str, username: str, password: str) -> None:
    """Акаунт у таблиці сервера; змінився пароль — стара сесія й токен WS більше не годяться."""
    if server._ACCOUNTS.get(key) != (username, password):
        server._ACCOUNTS[key] = (username, password)
        server._sessions.pop(key, None)
        ws = server._ws_clients.pop(key, None)
        if ws:
            ws.close()


def _bind(fn: Callable[..., Any], credentials: Credentials) -> Callable[..., Any]:
    """Синхронний інструмент → async: акаунт з токена, сама робота — у потоці, щоб
    скрейп ПНС на кілька секунд не зупиняв event loop застосунку, що хостить."""
    @functools.wraps(fn)
    async def run(**kwargs: Any) -> Any:
        token = get_access_token()
        if token is None:
            raise PermissionError("Підключення без входу — перепідключи конектор")
        key, username, password = await anyio.to_thread.run_sync(credentials, token)
        _register(key, username, password)

        def call() -> Any:
            server.HOSTED_ACCOUNT.set(key)
            return fn(**kwargs)
        return await anyio.to_thread.run_sync(call)
    return run


# Веб-застосунки, що кличуть /mcp: якщо їхній бекенд шле Origin, без цього списку захист від
# DNS rebinding віддасть 403. Безпеки це не знімає: /mcp однаково вимагає Bearer-токен.
CLIENT_ORIGINS = ["https://claude.ai", "https://chatgpt.com", "https://chat.openai.com",
                  "https://gemini.google.com"]


def build(*, provider: Any, issuer_url: str, resource_url: str, credentials: Credentials,
          allowed_hosts: list[str] | None = None, extra_origins: list[str] | None = None) -> FastMCP:
    hosts = allowed_hosts or []
    app = FastMCP(
        "pns",
        instructions=NOTE + server.INSTRUCTIONS,
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=issuer_url,
            resource_server_url=resource_url,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
            validate_token_resource=False,     # провайдер сам прив'язує токен до клієнта
        ),
        stateless_http=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=bool(hosts), allowed_hosts=hosts,
            allowed_origins=[f"https://{h}" for h in hosts] + CLIENT_ORIGINS + (extra_origins or [])),
    )
    for name, tool in server.mcp._tool_manager._tools.items():
        if name in LOCAL_ONLY:
            continue
        app._tool_manager._tools[name] = tool.model_copy(update={"fn": _bind(tool.fn, credentials),
                                                                 "is_async": True})
    for name, prompt in server.mcp._prompt_manager._prompts.items():
        if name != "do_lab":                      # do_lab тримається на sync_course — диск людини
            app._prompt_manager._prompts[name] = prompt
    return app
