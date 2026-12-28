# Підключення вручну й для розробників

[← На головну](../README.md)

Звичайно все це робить вікно налаштувань. Ця сторінка для випадків, коли твого застосунку немає в
списку, хочеш розібратись у конфігах або допрацювати pns-mcp.

- [Застосунки](#застосунки)
- [Налаштування у файлі](#налаштування-у-файлі)
- [З коду, через git](#з-коду-через-git)
- [Скіли й агент для Claude](#скіли-й-агент-для-claude)
- [Журнали](#журнали)
- [Видалення](#видалення)

## Застосунки

Після `install.cmd` чи `install.sh` сервер це одна команда без аргументів:

| Система | Команда |
|---|---|
| Windows | `C:\Users\<ти>\.local\bin\pns-mcp.exe` |
| macOS, Linux | `/Users/<ти>/.local/bin/pns-mcp` (Linux: `/home/<ти>/…`) |

Шлях потрібен повний: застосунки з вікном часто не бачать `PATH`. Підключай **для всього
комп'ютера**, а не для одного проєкту, інакше ПНС буде видно лише в ньому.

| Застосунок | Файл | Ключ |
|---|---|---|
| Claude Desktop, Windows | `%APPDATA%\Claude\claude_desktop_config.json` | `mcpServers` |
| Claude Desktop, macOS | `~/Library/Application Support/Claude/claude_desktop_config.json` | `mcpServers` |
| Cursor | `~/.cursor/mcp.json` | `mcpServers` |
| Windsurf | `~/.codeium/windsurf/mcp_config.json` | `mcpServers` |
| Gemini CLI | `~/.gemini/settings.json` | `mcpServers` |
| VS Code (Copilot) | палітра команд → **MCP: Open User Configuration** | `servers` |
| Codex | `~/.codex/config.toml` | `mcp_servers` |
| Claude Code | команда нижче | |

Claude Desktop, Cursor, Windsurf, Gemini CLI і більшість інших:

```json
{
  "mcpServers": {
    "pns": { "command": "/Users/olena/.local/bin/pns-mcp" }
  }
}
```

На Windows слеші подвоюються: `"C:\\Users\\Olena\\.local\\bin\\pns-mcp.exe"`.

VS Code:

```json
{
  "servers": {
    "pns": { "type": "stdio", "command": "/Users/olena/.local/bin/pns-mcp" }
  }
}
```

Codex. Перше вивантаження великого курсу триває хвилини, а Codex чекає інструмент 60 секунд, тому
межу піднято:

```toml
[mcp_servers.pns]
command = "/Users/olena/.local/bin/pns-mcp"
tool_timeout_sec = 600
```

Claude Code:

```bash
claude mcp add pns -s user -- ~/.local/bin/pns-mcp
```

Що варто знати про Claude Desktop:

- Поки він відкритий, він може переписати свій конфіг. Закрий його **повністю**, на Windows і біля
  годинника, потім редагуй.
- Версія з Microsoft Store тримає конфіг у
  `%LOCALAPPDATA%\Packages\Claude_…\LocalCache\Roaming\Claude\`. Вікно налаштувань пише в обидва місця.

## Налаштування у файлі

Вікно налаштувань зберігає все у файлі `.pns-mcp/.env` у твоїй домашній теці, доступному лише тобі.
У клоні репозиторію використовується його власний `.env`, якщо він є. Приклад з усіма рядками:
[.env.example](../.env.example).

| Змінна | Що задає | Якщо не вказано |
|---|---|---|
| `PNS_USERNAME`, `PNS_PASSWORD` | головний акаунт | |
| `PNS_USERNAME__ANNA`, `PNS_PASSWORD__ANNA` | ще один акаунт з коротким ім'ям `anna` | |
| `PNS_ALIASES`, `PNS_ALIASES__ANNA` | як ти називаєш цю людину: `Анна,Аня,Іваненко` | |
| `PNS_ALLOW_SUBMIT` | `1` дозволяє здачу робіт | вимкнено |
| `PNS_ALLOW_QUIZ` | `1` дозволяє тести, після перезапуску застосунку | вимкнено |
| `PNS_COURSES_DIR` | тека курсів | `~/ПНС` |
| `PNS_DOWNLOAD_DIR`, `PNS_MAX_DOWNLOAD_MB` | куди качати окремі файли і найбільший розмір | `~/Downloads/pns-mcp`, `500` |
| `PNS_CACHE_TTL` | скільки секунд пам'ятати курси, календар і план | `120` |
| `PNS_MAX_PARALLEL` | скільки акаунтів питати одночасно | `5` |

Логіни, прізвиська, дозвіл на здачу й теки підхоплюються одразу, решта після перезапуску застосунку.
Змінні, задані в конфігу самого застосунку (`"env": {…}`), важливіші за файл.

Параметр `account` у кожному інструменті: порожньо означає головний акаунт, `"anna"` один, `"anna,bob"`
кілька, `"all"` усі. Для кількох відповідь має вигляд `{"results": {…}, "errors": {…}}`.

## З коду, через git

Потрібен [uv](https://docs.astral.sh/uv/), Python він поставить сам.

```bash
git clone https://github.com/PNS-Dashboard/pns-mcp.git
```

```bash
cd pns-mcp && uv run pns-mcp-setup
```

Відкриється те саме вікно, а застосунки запускатимуть код просто з цієї теки: змінив файл,
перезапустив застосунок, перевірив. Перенесеш теку, натисни «Підключити» знову.

| Команда | Що робить |
|---|---|
| `uv run pns-mcp-setup` | вікно налаштувань |
| `uv run pns-mcp-setup --doctor` | самоперевірка в терміналі |
| `uv run pns-mcp-setup --update` | `git pull` і залежності |
| `uv run --with pytest pytest -q` | тести, мережа не потрібна |
| `uv run python scripts/smoke.py` | запустити сервер і порахувати інструменти |
| `uv run python scripts/build_mcpb.py` | зібрати `dist/pns-mcp.mcpb`, потрібен Node.js |

Як усе влаштовано і як випустити версію: [ROADMAP.md](../ROADMAP.md).

## Скіли й агент для Claude

Необов'язкові: головні правила сервер і так передає застосунку.

- **[`skills/pns`](../skills/pns)** вчить Claude складати інструменти в сценарії: розібрати курс,
  зробити й здати роботу, кілька акаунтів, де викладачі ховають умови й софт.
- **[`skills/pns-quiz`](../skills/pns-quiz)**: порядок дій для [тесту](guide.md#тести).
- **[`agents/pns-scout.md`](../agents/pns-scout.md)**, лише Claude Code: субагент, який читає багато
  сторінок ПНС у власному контексті й повертає таблицю. Здавати роботи не може.

У Claude Desktop і claude.ai: візьми `pns-skill.zip` з
[релізу](https://github.com/PNS-Dashboard/pns-mcp/releases/latest) і завантаж його в налаштуваннях
Claude, у розділі зі скілами. У Claude Code, з теки репозиторію:

```bash
mkdir -p ~/.claude/skills ~/.claude/agents && cp -r skills/pns skills/pns-quiz ~/.claude/skills/ && cp agents/pns-scout.md ~/.claude/agents/
```

## Журнали

Коли сервер не стартує, причину видно в `mcp-server-pns.log`:

- Windows: `%APPDATA%\Claude\logs\`, для версії з Microsoft Store той самий шлях усередині
  `%LOCALAPPDATA%\Packages\Claude_…\LocalCache\Roaming\`;
- macOS: `~/Library/Logs/Claude/`.

Без Claude: запусти команду сервера в терміналі, помилку буде видно одразу. Вийти: Ctrl+C.

## Видалення

1. У вікні налаштувань натисни «Відключити» біля кожного застосунку. Розширення `.mcpb` прибирається в
   самому Claude: Settings → Extensions.
2. Прибери програму:

```bash
uv tool uninstall pns-mcp
```

3. Видали теку `.pns-mcp` у домашній теці: там логін, пароль і налаштування. Тека `ПНС` з курсами
   твоя, її видаляй лише за бажанням.
