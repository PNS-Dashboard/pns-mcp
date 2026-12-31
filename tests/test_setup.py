"""Файл налаштувань, підключення застосунків і вікно налаштувань."""
import json
import os
import re
import socket
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from dataclasses import replace

import pytest

from pns_mcp import clients, config, setup


# ── файл .env ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("password", ["p@ss", "a=b#c", " з пробілами ", '"в лапках"', "'", 'край"', "ключ\\n", "$HOME `x`"])
def test_password_survives_the_file(env_file, password):
    config.write({"PNS_USERNAME": "123", "PNS_PASSWORD": password})
    assert config.read() == {"PNS_USERNAME": "123", "PNS_PASSWORD": password}


def test_write_keeps_the_rest_and_reads_notepad(env_file):
    env_file.parent.mkdir()
    # байтами: у текстовому режимі Windows додала б до кожного \r\n ще один \r
    env_file.write_bytes("\ufeff# мій коментар\r\npns_username = 1\r\nPNS_MAX_PARALLEL=3\r\n".encode("utf-8"))
    config.write({"PNS_USERNAME": "2", "PNS_PASSWORD": "b", "PNS_ALIASES": None})
    assert env_file.read_text(encoding="utf-8") == "# мій коментар\nPNS_USERNAME=2\nPNS_MAX_PARALLEL=3\nPNS_PASSWORD=b\n"
    if os.name != "nt":
        assert env_file.stat().st_mode & 0o077 == 0            # чужі користувачі комп'ютера пароля не прочитають
    with pytest.raises(ValueError):
        config.write({"PNS_PASSWORD": "a\nPNS_ALLOW_SUBMIT=1"})


def test_app_settings_win_over_the_file(env_file, monkeypatch):
    monkeypatch.setenv("PNS_USERNAME", "із застосунку")
    monkeypatch.setenv("PNS_COURSES_DIR", "")                  # порожнє поле розширення — це «не задано»
    config.write({"PNS_USERNAME": "із файлу", "PNS_PASSWORD": "x", "PNS_COURSES_DIR": "/курси"})
    config.load()
    assert os.environ["PNS_USERNAME"] == "із застосунку" and config.locked("PNS_USERNAME")
    assert os.environ["PNS_COURSES_DIR"] == "/курси" and not config.locked("PNS_COURSES_DIR")
    assert "PNS_PASSWORD" not in config.outer_env()            # дочірнім процесам пароль із файлу не йде


# ── застосунки ────────────────────────────────────────────────────────────────

@pytest.fixture
def apps(tmp_path, monkeypatch):
    """Конфіги всіх застосунків — у тимчасовій теці, а не в домашній."""
    for cid, c in clients.CLIENTS.items():
        if c.config:
            monkeypatch.setitem(clients.CLIENTS, cid, replace(c, config=tmp_path / cid / c.config.name))
    monkeypatch.setattr(clients, "SYSTEM", "Linux")
    return tmp_path


@pytest.mark.parametrize("cid", ["desktop", "cursor", "vscode", "gemini", "windsurf"])
def test_json_app_connects_and_disconnects(apps, cid):
    path, key = clients.CLIENTS[cid].config, clients.CLIENTS[cid].key
    path.parent.mkdir()
    path.write_text(json.dumps({key: {"інший": {"command": "x"}}, "theme": "dark"}), encoding="utf-8")
    assert clients.state(cid)["state"] == "off"
    clients.connect(cid)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["theme"] == "dark" and set(data[key]) == {"інший", "pns"} and clients.state(cid)["state"] == "on"
    clients.disconnect(cid)
    assert set(json.loads(path.read_text(encoding="utf-8"))[key]) == {"інший"}
    assert path.with_name(path.name + ".bak").exists()


def test_reconnect_repairs_a_moved_folder_and_drops_the_old_password(apps):
    path = clients.CLIENTS["cursor"].config
    path.parent.mkdir()
    path.write_text(json.dumps({"mcpServers": {"pns": {
        "command": os.path.abspath(os.sys.executable), "args": ["--directory", str(apps / "немає"), "run", "pns-mcp"],
        "env": {"PNS_PASSWORD": "старий", "PNS_CACHE_TTL": "0"}, "timeout": 900}}}), encoding="utf-8")
    assert clients.state("cursor")["state"] == "broken" and "немає" in clients.state("cursor")["detail"]
    clients.connect("cursor")
    pns = json.loads(path.read_text(encoding="utf-8"))["mcpServers"]["pns"]
    assert clients.state("cursor")["state"] == "on"
    assert pns["env"] == {"PNS_CACHE_TTL": "0"} and pns["timeout"] == 900


def test_broken_config_is_left_alone(apps):
    for cid, text in (("desktop", "{ зіпсовано"), ("codex", "= зіпсовано")):
        path = clients.CLIENTS[cid].config
        path.parent.mkdir()
        path.write_text(text, encoding="utf-8")
        assert clients.state(cid)["state"] == "bad"
        with pytest.raises(RuntimeError, match="Не вийшло змінити"):
            clients.connect(cid)
        assert path.read_text(encoding="utf-8") == text and "pns" in clients.snippet(cid)


def test_codex_table_is_replaced_whole(apps):
    path = clients.CLIENTS["codex"].config
    path.parent.mkdir()
    path.write_text('model = "x"\n\n[mcp_servers.pns]\ncommand = "старе"\n\n[mcp_servers.pns.env]\nPNS_PASSWORD = "1"\n\n'
                    '[mcp_servers.other]\ncommand = "y"\n', encoding="utf-8")
    clients.connect("codex")
    clients.connect("codex")                                   # другий раз не дублює таблицю
    text = path.read_text(encoding="utf-8")
    assert text.count("[mcp_servers.pns]") == 1 and "PNS_PASSWORD" not in text and "[mcp_servers.other]" in text
    assert clients.state("codex")["state"] == "on"
    clients.disconnect("codex")
    assert clients.state("codex")["state"] == "off" and 'model = "x"' in path.read_text(encoding="utf-8")


def test_claude_code_is_changed_by_its_own_command(apps, monkeypatch):
    calls = []
    monkeypatch.setattr(clients, "which", lambda name: f"/bin/{name}")
    monkeypatch.setattr(clients.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""))
    clients.connect("code")
    assert [c[2] for c in calls] == ["remove", "add"]          # add поверх старого підключення відмовляє
    assert calls[1][-len(clients.entry()["args"]) - 1:] == [clients.entry()["command"], *clients.entry()["args"]]


def test_store_version_of_claude_desktop(apps, monkeypatch):
    monkeypatch.setattr(clients, "SYSTEM", "Windows")
    monkeypatch.setenv("LOCALAPPDATA", str(apps / "Local"))
    store = apps / "Local/Packages/Claude_pzs8sxrjxfjjc/LocalCache/Roaming/Claude"
    store.mkdir(parents=True)
    assert clients.desktop_configs() == [store / "claude_desktop_config.json"]
    clients.CLIENTS["desktop"].config.parent.mkdir()
    clients.connect("desktop")                                 # є обидві теки — підключаємо в обох
    assert all("pns" in f.read_text(encoding="utf-8") for f in clients.desktop_configs()) and len(clients.desktop_configs()) == 2


# ── вікно ─────────────────────────────────────────────────────────────────────

@pytest.fixture
def page(env_file, monkeypatch):
    def enter(user, pwd):
        if pwd != "правильний":
            raise setup.Problem("ПНС не прийняв")
        return "Демченко Олена"
    monkeypatch.setattr(setup, "_enter", enter)
    monkeypatch.setattr(clients, "states", lambda: [])
    server = setup.Page()
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def call(path, data=None, method="POST", **headers):
        req = urllib.request.Request(f"http://127.0.0.1:{server.server_port}/{path}", method=method,
                                     data=json.dumps(data or {}).encode() if method == "POST" else None,
                                     headers={"X-Pns-Key": server.token, **headers})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read().decode(), r.headers
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(), e.headers
    call.server = server
    yield call
    server.shutdown()
    server.server_close()


def test_page_talks_only_to_its_own_tab(page):
    status, html, headers = page("", method="GET")
    assert status == 200 and "{{nonce}}" not in html and page.server.token not in html
    assert "script-src 'nonce-" in headers["Content-Security-Policy"] and headers["Cache-Control"] == "no-store"
    assert page("", method="GET", Host="evil.test")[0] == 404  # чуже ім'я, наведене на 127.0.0.1
    assert page("api/state", Host="evil.test")[0] == 403
    assert page("api/state", **{"X-Pns-Key": "no"})[0] == 403
    assert page("api/nope")[0] == 404 and page("api/state", {"x": "y" * setup.MAX_BODY})[0] == 404


def test_login_is_saved_only_after_pns_accepts_it(page, env_file):
    assert page("api/login", {"username": "1", "password": "ні"})[0] == 400 and not env_file.exists()
    status, body, _ = page("api/login", {"username": " 1 ", "password": "правильний"})
    assert status == 200 and json.loads(body)["fullname"] == "Демченко Олена" and "правильний" not in body
    assert config.read() == {"PNS_USERNAME": "1", "PNS_PASSWORD": "правильний"}
    status, body, _ = page("api/login", {"account": "new", "aliases": "Катя, Катерина", "username": "2", "password": "правильний"})
    assert json.loads(body)["account"] == "friend1" and config.read()["PNS_ALIASES__FRIEND1"] == "Катя, Катерина"
    assert "уже є" in page("api/login", {"account": "new", "aliases": "катя", "username": "3", "password": "правильний"})[1]
    page("api/forget", {"account": "friend1"})
    assert not [k for k in config.read() if "FRIEND1" in k]


def test_switches_and_folder(page, tmp_path):
    state = json.loads(page("api/options", {"submit": True, "courses_dir": str(tmp_path / "Курси")})[1])
    assert state["submit"] and not state["quiz"] and (tmp_path / "Курси").is_dir()
    assert not json.loads(page("api/options", {"submit": False})[1])["submit"]
    assert page("api/options", {"courses_dir": "просто слово"})[0] == 400


def test_installer_returns_and_the_window_stays(tmp_path):
    """Без клавіатури, як в агента: команда завершується, її вивід закрито, а вікно працює далі."""
    done = subprocess.run([sys.executable, "-m", "pns_mcp.setup", "--from", str(tmp_path), "--no-browser"], timeout=30,
                          stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8", env={**os.environ, "PYTHONIOENCODING": "utf-8"})
    url, key = re.search(r"(http://127\.0\.0\.1:\d+/)#(\S+)", done.stdout).groups()
    with urllib.request.urlopen(url, timeout=10) as r:
        assert r.status == 200
    urllib.request.urlopen(urllib.request.Request(url + "api/bye", b"{}", {"X-Pns-Key": key}), timeout=10).close()


def test_window_does_not_wait_for_dns(monkeypatch):
    """HTTPServer питає в DNS, як звати 127.0.0.1: на Mac у GitHub вікно чекало на це пів хвилини."""
    monkeypatch.setattr(socket, "getfqdn", lambda *_: pytest.fail("вікно питає DNS"))
    setup.Page().server_close()


def test_closed_tab_ends_the_program(page):
    before = page.server.deadline
    page("api/bye")
    assert page.server.deadline < before
    page("api/ping")                                           # вкладку лише оновили
    assert page.server.deadline > before - setup.FIRST_OPEN + setup.IDLE - 5
