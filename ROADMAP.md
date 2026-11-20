# Роадмап pns-mcp

**Мета:** помічник з навчання, який однокурсник ставить сам за 10 хвилин і який знає його
семестр: предмети, тех. карти, бали, що здати. Дані — лише з ПНС (pns.hneu.edu.ua) і «Єдиного
кабінету» ХНЕУ, наживо, від імені самої людини.

Цей файл — щоб будь-хто міг узяти наступний пункт і доробити його без пояснень.

## Як влаштовано

| Що | Де |
|---|---|
| Інструменти, меню команд (prompts), інструкції агенту | `src/pns_mcp/server.py` |
| Вхід у ПНС (веб-сесія, HTML) | `src/pns_mcp/moodle/auth.py`, `client.py` |
| Мобільний API ПНС (курси, завдання, здачі) | `src/pns_mcp/moodle/ws.py` → `_ws(name).call("mod_…")` |
| Кабінет ХНЕУ: план і розклад | `src/pns_mcp/cabinet/` |
| «Що здати», роботи без терміну, людські дати | `src/pns_mcp/moodle/todo.py` |
| Паспорт семестру, тех. карти, `course_check` | `src/pns_mcp/moodle/semester.py` |
| «Мій день» | `src/pns_mcp/moodle/day.py` |
| Курс на диск, `CLAUDE.md` у теці курсу | `src/pns_mcp/moodle/sync.py` |
| Текст з docx/pptx/pdf/xlsx | `src/pns_mcp/moodle/text.py` |
| Майстер, `--update`, `--doctor` | `src/pns_mcp/setup.py`, `doctor.py`, `version.py` |
| Файл для Claude Desktop (`.mcpb`) | `scripts/build_mcpb.py` |
| Хмарний конектор (не розгорнутий) | `src/pns_mcp/hosted.py`, `connector.py` |

**Правила коду, що склались:**
- Інструмент — `@tool(annotations=READ)` у `server.py`, тонка обгортка; логіка — чисті функції в
  `moodle/*.py` з тестами без мережі (`tests/test_sync.py`).
- Для людини — поле `summary` (готовий текст українською), агент показує його як є.
- Дані ПНС — через кеш (`_courses`, `_deadlines`, `_plan`, `_contents`, `_cached`).
- Назви предметів у кабінеті, розкладі й ПНС різні: зіставляй `semester.similarity` / `match_course`.
- Курси переюзаються між потоками: фільтруй роботи за семестром (`todo.semester_start`, `current_semester`).
- Нічого, що змінює ПНС, без «так»; здача вимкнена за замовчуванням (`PNS_ALLOW_SUBMIT`).
  `/mod/attendance/attendance.php` не відкривати: сам GET відмічає присутність.

**Перевірка перед PR:**

```bash
uv run --with ruff ruff check --select F src tests
uv run --with pytest pytest -q
uv run python scripts/smoke.py
```

Наживо — `.env` з логіном ПНС і будь-який MCP-клієнт. Самоперевірка: `uv run pns-mcp-setup --doctor`.

## Готово (0.4.2, листопад 2026)

- **Дані:** `my_semester`, `todo` (з роботами без терміну), `my_day`, `points`, `tech_card` з навчальним
  тижнем, `course_check`, оцінки, розклад, план; поточний семестр — за навчальним роком.
- **Лаби:** `sync_course` — курс на диск, текст файлів, свої здачі й відгуки, `CLAUDE.md`/`AGENTS.md`.
- **Зручність:** меню команд, будь-який MCP-клієнт, майстер, кілька акаунтів, `.mcpb`.
- **Надійність:** CI на Windows/macOS/Linux, версії й `--update`, `--doctor`, кеш, компактний JSON.
- **Тести ПНС** (`quiz_*`, від Вадима): вимкнені за замовчуванням (`PNS_ALLOW_QUIZ`), Safe Exam
  Browser не обходять, відправка лише після перегляду людиною; у `.mcpb` опції немає.
- **Довіра:** самовідмітки немає; перед здачею — перевірка назви файлу за умовою; здача вимкнена за замовчуванням, кожна — після «так», журнал
  `~/ПНС/Журнал здач.md`.

## Далі — по черзі

### 1. Перевірити `.mcpb` на Windows без Python і uv
Тип `uv` у `.mcpb` експериментальний, наживо файл не ставили. Зібрати
(`uv run python scripts/build_mcpb.py`), поставити на чистій Windows подвійним кліком, спитати
«що мені здати?» і «що в мене сьогодні?». **Готово, коли** працює без жодної ручної дії, крім
встановлення. Якщо ні — журнал у `%APPDATA%\Claude\logs\`; ймовірна причина — Desktop не поставив
uv/Python сам, тоді в README крок «спершу постав uv однією командою».

### 2. Розбір тех. карт у незвичній верстці
`points` читає розділ «НАКОПИЧУВАННЯ БАЛІВ» з xlsx і pdf (`text.pdf_table_text`). Якщо на якомусь
курсі `card_parsed: false` — подивитись текст карти й додати її варіант у `points.parse_card`
разом із тестом.

### 3. Допис у Telegram-канал
Коли пункт 1 підтверджено. Шаблон — `docs/telegram-channel.md` у репо pns-dashboard (без довгих
тире). Згадати «Мої бали». Публікує власник каналу.

## Відкладено свідомо

- **Хмарний конектор** (`hosted.py`, `connector.py`, `docker-compose.yml`) — готовий і протестований
  (вхід логіном ПНС, OAuth, пароль зашифрований, лише читання), але запити йшли б з IP сервера.
  Увімкнути: домен з HTTPS, `connector.env`, `docker compose --profile https up -d`.
- **Інтеграція з pns-dashboard** — гілка `later/dashboard-connector` у репо дашборда, лише локально.
- **Пароль у сховищі ОС** замість `.env` — `.env` влаштовує.

## Як працюємо

- Гілка й PR у `PNS-Dashboard/pns-mcp`; коміти англійською, conventional, без Co-Authored-By.
- Зливаємо (squash), коли CI зелений на Windows і Linux; PR лише з документацією — одразу.
- Нова версія: `version` у `pyproject.toml`, запис у `CHANGELOG.md`, зібрати `.mcpb`.
- Нове в поведінці — у `README.md` (приклад, таблиця інструментів, команда меню).
