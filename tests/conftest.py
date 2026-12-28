"""Тести не бачать справжніх налаштувань розробника: ні його .env, ні змінних PNS_* з оточення."""
import os
from pathlib import Path

import pytest

from pns_mcp import config

for name in [k for k in os.environ if k.upper().startswith("PNS_")]:
    del os.environ[name]
config.path = lambda: Path(__file__).with_name("немає") / ".env"


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    """Свій файл налаштувань; після тесту сервер знову без акаунтів."""
    from pns_mcp import server
    target = tmp_path / "home" / ".env"
    monkeypatch.setattr(config, "path", lambda: target)
    yield target
    target.unlink(missing_ok=True)
    server._refresh()
