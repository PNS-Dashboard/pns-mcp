"""Вікно налаштувань: `pns-mcp-setup` відкриває сторінку в браузері.

    pns-mcp-setup             вхід у ПНС, застосунки, дозволи, самоперевірка
    pns-mcp-setup --doctor    самоперевірка текстом, для терміналу
    pns-mcp-setup --update    оновити клон репозиторію
    pns-mcp-setup --version

Сторінку (setup.html) віддає сам pns-mcp: лише на 127.0.0.1, на випадковому порту й лише тому, хто
має ключ з адреси. Пароль іде з браузера в ПНС і у файл налаштувань; назад на сторінку він не
повертається. Закрили вкладку — програма за пів хвилини завершується.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer

from pns_mcp import clients, config, version

HTML = Path(__file__).with_name("setup.html")
IDLE, FIRST_OPEN = 180, 900          # с без запитів: вкладка в тлі «дихає» раз на хвилину
MAX_BODY = 64 * 1024


class Problem(RuntimeError):
    """Текст, який побачить людина."""


def base_url() -> str:
    return os.environ.get("PNS_BASE_URL", "https://pns.hneu.edu.ua").rstrip("/")


# ── дії сторінки ──────────────────────────────────────────────────────────────

def state(_: dict | None = None) -> dict:
    config.load()
    bundle = config.flag("PNS_BUNDLE")
    return {
        "version": version.__version__,
        "file": str(config.path()),
        "bundle": bundle,                    # розширення Claude Desktop: частина налаштувань — у ньому
        "accounts": [{"account": name, "username": user,
                      "aliases": os.environ.get(config.key("PNS_ALIASES", name), ""),
                      "locked": config.locked(config.key("PNS_USERNAME", name))}
                     for name, (user, _pwd) in config.accounts().items()],
        "submit": config.flag("PNS_ALLOW_SUBMIT"), "submit_locked": config.locked("PNS_ALLOW_SUBMIT"),
        "quiz": config.flag("PNS_ALLOW_QUIZ"), "quiz_locked": config.locked("PNS_ALLOW_QUIZ"),
        "courses_dir": str(config.folder("PNS_COURSES_DIR", "~/ПНС")),
        "courses_locked": config.locked("PNS_COURSES_DIR"),
        "clients": [] if bundle else clients.states(),
        "base_url": base_url(),
    }


def _enter(user: str, pwd: str) -> str:
    """Пробний вхід у ПНС → ПІБ."""
    from pns_mcp.moodle.auth import BadCredentials, login as pns_login
    try:
        with pns_login(base_url(), user, pwd) as sess:
            return sess.fullname
    except BadCredentials:
        raise Problem("ПНС не прийняв цей логін чи пароль. Перевір розкладку клавіатури й спробуй ще раз.") from None
    except Exception as e:  # noqa: BLE001 — мережа, ПНС лежить: людині причина, а не traceback
        raise Problem(f"Не вдалося достукатися до ПНС ({type(e).__name__}). Перевір інтернет і спробуй за "
                      "кілька хвилин.") from e


def login(data: dict) -> dict:
    """Перевірити логін і пароль у ПНС і зберегти. account порожній — основний акаунт, "new" — ще один."""
    user, pwd = str(data.get("username") or "").strip(), str(data.get("password") or "")
    if not user or not pwd:
        raise Problem("Введи і логін, і пароль.")
    account, aliases = str(data.get("account") or config.DEFAULT), str(data.get("aliases") or "").strip()
    if account == "new":
        account = _free_name(aliases)
    elif account not in {config.DEFAULT, *config.accounts()}:
        raise Problem("Такого акаунта немає.")
    if config.locked(config.key("PNS_USERNAME", account)):
        raise Problem("Цей логін задано в самому застосунку. Зміни його там.")
    fullname = _enter(user, pwd)
    config.write({config.key("PNS_USERNAME", account): user, config.key("PNS_PASSWORD", account): pwd,
                  **({config.key("PNS_ALIASES", account): aliases} if aliases else {})})
    return {"fullname": fullname, "account": account, "state": state()}


def _free_name(aliases: str) -> str:
    """Ім'я нового акаунта в налаштуваннях. Людина кличе його аліасом («Катя»), тож тут досить латиниці."""
    first = aliases.split(",")[0].strip()
    if not first:
        raise Problem("Напиши, як ти називаєш цю людину, наприклад «Катя».")
    taken = config.accounts()
    if first.lower() in taken or any(first.lower() == a.strip().lower() for name in taken for a in
                                     os.environ.get(config.key("PNS_ALIASES", name), "").split(",")):
        raise Problem(f"«{first}» уже є.")
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,30}", first) and first.lower() not in ("all", config.DEFAULT):
        return first.lower()
    return next(f"friend{n}" for n in range(1, 1000) if f"friend{n}" not in taken)


def check(data: dict) -> dict:
    """Чи пускає ПНС із збереженим паролем → ПІБ."""
    config.load()
    account = str(data.get("account") or config.DEFAULT)
    if account not in config.accounts():
        raise Problem("Такого акаунта немає.")
    return {"fullname": _enter(*config.accounts()[account])}


def forget(data: dict) -> dict:
    account = str(data.get("account") or "")
    if account not in config.accounts():
        raise Problem("Такого акаунта немає.")
    config.write({config.key(k, account): None for k in ("PNS_USERNAME", "PNS_PASSWORD", "PNS_ALIASES")})
    return state()


def options(data: dict) -> dict:
    """Дозволи й тека курсів: приймаємо лише те, що прийшло."""
    changes: dict[str, str | None] = {}
    for name, key in (("submit", "PNS_ALLOW_SUBMIT"), ("quiz", "PNS_ALLOW_QUIZ")):
        if isinstance(data.get(name), bool):
            changes[key] = "1" if data[name] else "0"
    if "courses_dir" in data:
        folder = Path(os.path.expanduser(str(data["courses_dir"]).strip() or "~/ПНС"))
        if not folder.is_absolute():
            raise Problem("Потрібен повний шлях до теки, наприклад " + str(Path.home() / "ПНС"))
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            raise Problem(f"Не вийшло створити цю теку: {e.strerror or e}") from e
        changes["PNS_COURSES_DIR"] = str(folder)
    config.write(changes)
    return state()


def connect(data: dict) -> dict:
    """Підключити чи відключити застосунок. Не вийшло — віддаємо, що вставити руками."""
    cid = str(data.get("client") or "")
    if cid not in clients.CLIENTS:
        raise Problem("Невідомий застосунок.")
    try:
        (clients.connect if data.get("on", True) else clients.disconnect)(cid)
    except RuntimeError as e:
        return {"error": str(e), "snippet": clients.snippet(cid), "where": str(clients.files(cid)[0])}
    return {"client": clients.state(cid)}


def preview(_: dict) -> dict:
    """Те саме, що агент відповість на «що мені здати?»."""
    from pns_mcp import server
    server._refresh()
    try:
        return {"text": server.todo()["summary"]}
    except Exception as e:  # noqa: BLE001 — це лише приклад, а не крок налаштування
        raise Problem(server._explain(e)) from e


def report(_: dict) -> dict:
    from pns_mcp import doctor
    return {"text": doctor.run()}


ACTIONS = {"state": state, "login": login, "check": check, "forget": forget, "options": options,
           "connect": connect, "preview": preview, "doctor": report, "ping": lambda _: {}}


# ── сторінка ──────────────────────────────────────────────────────────────────

class Page(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.token = secrets.token_urlsafe(24)
        self.deadline = time.monotonic() + FIRST_OPEN

    def server_bind(self) -> None:
        """Без HTTPServer.server_bind: той питає в DNS, як звати 127.0.0.1, і деякі Mac чекають на це пів хвилини."""
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    @property
    def url(self) -> str:                    # ключ — після #: браузер не шле цю частину нікуди
        return f"http://127.0.0.1:{self.server_port}/#{self.token}"

    def close_when_idle(self) -> None:
        while time.monotonic() < self.deadline:
            time.sleep(1)
        self.shutdown()


class Handler(BaseHTTPRequestHandler):
    server: Page
    server_version, sys_version = "pns-mcp", ""

    def log_message(self, *args: object) -> None:
        pass

    def _host_ok(self) -> bool:
        """Чужий сайт може навести своє ім'я на 127.0.0.1 — тоді в Host буде воно, а не наша адреса."""
        return self.headers.get("Host") in (f"127.0.0.1:{self.server.server_port}",
                                            f"localhost:{self.server.server_port}")

    def _send(self, status: int, body: str, kind: str, csp: str = "default-src 'none'") -> None:
        raw = body.encode("utf-8")
        self.send_response(status)
        for name, value in {"Content-Type": f"{kind}; charset=utf-8", "Content-Length": str(len(raw)),
                            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                            "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
                            "Content-Security-Policy": csp}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if not self._host_ok() or self.path != "/":
            return self._send(404, "Немає такої сторінки", "text/plain")
        nonce = secrets.token_urlsafe(16)
        self._send(200, HTML.read_text(encoding="utf-8").replace("{{nonce}}", nonce), "text/html",
                   f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                   "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

    def do_POST(self) -> None:
        key = self.headers.get("X-Pns-Key") or ""
        if not self._host_ok() or not secrets.compare_digest(key.encode(), self.server.token.encode()):
            return self._json(403, {"error": "Це вікно вже застаріло. Відкрий налаштування ще раз."})
        name = self.path.removeprefix("/api/")
        if name == "bye":                    # вкладку закрили або оновили: оновлена встигне озватись
            self.server.deadline = time.monotonic() + 30
            return self._json(200, {})
        self.server.deadline = time.monotonic() + IDLE
        action = ACTIONS.get(name)
        length = int(self.headers.get("Content-Length") or 0)
        if action is None or length > MAX_BODY:
            return self._json(404, {"error": "Невідома дія"})
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
            out = action(data if isinstance(data, dict) else {})
        except (Problem, ValueError) as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001 — сторінка має показати причину, а не зависнути
            return self._json(500, {"error": f"Щось зламалось: {type(e).__name__}: {e}"})
        finally:                             # вхід у ПНС буває довшим за IDLE
            self.server.deadline = max(self.server.deadline, time.monotonic() + IDLE)
        self._json(200, out)

    def _json(self, status: int, data: dict) -> None:
        self._send(status, json.dumps(data, ensure_ascii=False), "application/json")


# ── команда ───────────────────────────────────────────────────────────────────

def launch(*flags: str) -> str:
    """Відкрити вікно окремою програмою → його адреса. Вікно живе й тоді, коли той, хто його відкрив, уже
    завершився: агент обриває команду, яка довго не повертається, а з нею закрилось би й вікно."""
    env = {**config.outer_env(), "PYTHONPATH": str(Path(__file__).resolve().parents[1]), "PYTHONIOENCODING": "utf-8"}
    quiet = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    window = subprocess.Popen([sys.executable, "-m", "pns_mcp.setup", *flags], env=env, stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, encoding="utf-8", **quiet)
    for line in window.stdout:
        if "http://127.0.0.1:" in line:
            return line.strip()
    raise RuntimeError("Вікно налаштувань не відкрилось. Запусти pns-mcp-setup, він покаже причину.")


def update() -> None:
    """Свіжий код з GitHub і залежності; налаштувань не чіпає."""
    if not (config.PROJECT / ".git").exists():
        sys.exit("pns-mcp встановлено не з git. Завантаж нову версію й запусти install з неї: "
                 "логін і налаштування лишаться.")
    print("Оновлюю pns-mcp…", flush=True)
    r = subprocess.run(["git", "-C", str(config.PROJECT), "pull", "--ff-only"], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit("git не зміг оновити: " + (r.stderr or r.stdout).strip()[:300]
                 + "\nЯкщо ти щось міняв у файлах pns-mcp, збережи свої зміни деінде й спробуй ще раз.")
    print(r.stdout.strip(), flush=True)
    subprocess.run([clients.which("uv") or "uv", "sync", "--directory", str(config.PROJECT)], check=False)
    print("Готово. Повністю перезапусти застосунок, у якому користуєшся ПНС.")


def main() -> None:
    for stream in (sys.stdout, sys.stderr):  # Windows: кирилиця в консолі зі старим кодуванням
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    args = sys.argv[1:]
    if "--from" in args:                     # так кличуть install.cmd та install.sh
        config.adopt(Path(args[args.index("--from") + 1]))
    if "--version" in args:
        return print(f"pns-mcp {version.__version__}")
    if "--update" in args:
        return update()
    if "--doctor" in args:
        return print(report({})["text"])
    if "--from" in args:
        url = launch(*(a for a in args if a == "--no-browser"))
        return print(f"""
pns-mcp {version.__version__} встановлено. У браузері відкрилось вікно налаштувань:

  1. Увійди в ньому в ПНС. Пароль вводь лише там, у чат його не пиши.
  2. Натисни «Підключити» біля свого застосунку.
  3. Перезапусти застосунок, відкрий новий чат і напиши: що мені здати?

Вікно не відкрилось? Встав у браузер цю адресу: {url}""")
    page = Page()
    threading.Thread(target=page.close_when_idle, daemon=True).start()
    print(f"Налаштування pns-mcp відкриваються в браузері.\nНе відкрились? Встав у браузер цю адресу:\n\n  {page.url}\n\n"
          "Закрити: просто закрий вкладку.", flush=True)
    if "--no-browser" not in args:
        webbrowser.open(page.url)
    try:
        page.serve_forever()
    except KeyboardInterrupt:
        pass
    print("Вікно налаштувань закрито. Відкрити знову: скажи агенту «відкрий налаштування ПНС» або запусти "
          "встановлення ще раз.")


if __name__ == "__main__":
    main()
