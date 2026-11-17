# pns-mcp

MCP-сервер для ПНС ХНЕУ ([pns.hneu.edu.ua](https://pns.hneu.edu.ua)). Дає Claude ходити в Moodle
напряму від твого імені: курси, дедлайни, оцінки, вміст курсів, відвідуваність і самовідмітка.
Від pns-dashboard не залежить — сам логіниться в ПНС і сам парсить сторінки.

## Інструменти

| Інструмент | Що робить |
|---|---|
| `list_accounts` | налаштовані акаунти та їхні імена для `account` |
| `whoami` | під ким залогінений сервер |
| `list_courses` | усі курси (id для інших інструментів) |
| `deadlines` | події календаря на N днів уперед |
| `schedule` | тижневий розклад занять з кабінету ХНЕУ (`week` — інший тиждень) |
| `personal_plan` | індивідуальний план з кабінету: оцінки за всі семестри |
| `grades_overview` | підсумкові бали по всіх курсах |
| `course_grades` | детальні оцінки курсу + статус здачі + підсумок |
| `course_contents` | теми й модулі курсу з посиланнями |
| `assignment` | умова завдання і файли |
| `search` | глобальний пошук ПНС (зміст курсів, курси, користувачі) |
| `read_page` | текст будь-якої сторінки ПНС |
| `course_attendance` | відвідуваність курсу + статистика |
| `open_attendance` | де зараз можна відмітитись |
| `attendance_options` | ⚠ варіанти статусів (може сам записати присутність) |
| `attendance_mark` | ⚠ відмітитись на занятті |

## Кілька акаунтів

Додаткові акаунти задаються в `.env` парами `PNS_USERNAME__<NAME>` / `PNS_PASSWORD__<NAME>`
(див. `.env.example`). Кожен інструмент приймає параметр `account`:

- `""` — акаунт за замовчуванням (`PNS_USERNAME` / `PNS_PASSWORD`);
- `"anna"` — один акаунт;
- `"anna,bob"` — кілька;
- `"all"` — усі.

Замість імені акаунта можна писати алиас: `PNS_ALIASES__ANNA=Анна,Аня,Іваненко`
(`PNS_ALIASES` — для акаунта за замовчуванням). Список акаунтів з алиасами вбудовано в опис
параметра `account`, тож на «у Анни і Боба» Claude одразу передасть `account="Анна,Боб"`.
Регістр не важливий; алиас, що вже належить іншому акаунту, ігнорується з попередженням.

Для кількох акаунтів запити йдуть паралельно (`PNS_MAX_PARALLEL`, за замовчуванням 5), а
відповідь має вигляд `{"results": {name: ...}, "errors": {name: "..."}}`: якщо один акаунт
впав, решта все одно повертаються. Кожен акаунт має окрему сесію в пам'яті. ⚠-інструменти
відмітки працюють лише з одним акаунтом за раз.

## Встановлення

Сервер ставиться **глобально**: він буде доступний у всіх проєктах і чатах Claude Code та в усіх
чатах Claude Desktop. Не реєструй його на рівні окремого проєкту (`.mcp.json`, `-s project`,
`-s local`), бо тоді його буде видно лише там.

### 1. Встанови uv

[uv](https://docs.astral.sh/uv/getting-started/installation/) потрібен, щоб запускати сервер.

| ОС | Команда |
|---|---|
| Windows | `winget install astral-sh.uv` або `powershell -c "irm https://astral.sh/uv/install.ps1 \| iex"` |
| macOS | `brew install uv` або `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| Linux | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |

### 2. Завантаж проєкт і впиши креди

```bash
git clone https://github.com/Un0wn3d/pns-mcp.git
cd pns-mcp
cp .env.example .env      # Windows (cmd): copy .env.example .env
uv sync
```

Відкрий `.env` і впиши `PNS_USERNAME` / `PNS_PASSWORD`. Якщо потрібно, додай інші акаунти й алиаси
(див. [Кілька акаунтів](#кілька-акаунтів)). Файл `.env` у git не потрапляє.

### 3. Дізнайся два абсолютні шляхи

Вони знадобляться для конфігів нижче:

- `<PROJECT>`: тека проєкту. Виконай у ній `pwd` (macOS/Linux, PowerShell) або `cd` (cmd).
- `<UV>`: повний шлях до uv: `which uv` (macOS/Linux) або `where uv` (Windows).

Повний шлях до uv потрібен тому, що Claude Desktop запускається не з терміналу і часто не бачить
твій `PATH`.

### 4. Claude Code (CLI, IDE, вкладка Code у десктопі)

```bash
claude mcp add pns-hneu -s user -- "<UV>" --directory "<PROJECT>" run pns-mcp
```

`-s user` реєструє сервер для користувача, тобто для всіх проєктів. Перевір так:

```bash
claude mcp list
```

У списку має бути `pns-hneu: … ✓ Connected`.

### 5. Claude Desktop (звичайні чати)

Відкрий файл конфігурації (найпростіше через **Settings → Developer → Edit Config**):

| ОС | Файл |
|---|---|
| Windows | `%APPDATA%\Claude\claude_desktop_config.json` |
| macOS | `~/Library/Application Support/Claude/claude_desktop_config.json` |
| Linux | офіційної збірки Claude Desktop немає, тож використовуй Claude Code (крок 4) |

Додай `pns-hneu` у `mcpServers`. Якщо в файлі вже є інші ключі, не видаляй їх.

macOS:

```json
{
  "mcpServers": {
    "pns-hneu": {
      "command": "/Users/<you>/.local/bin/uv",
      "args": ["--directory", "/Users/<you>/pns-mcp", "run", "pns-mcp"]
    }
  }
}
```

Windows: у JSON зворотні слеші подвоюються (або пиши шляхи через `/`):

```json
{
  "mcpServers": {
    "pns-hneu": {
      "command": "C:\Users\<you>\.local\bin\uv.exe",
      "args": ["--directory", "C:\Users\<you>\pns-mcp", "run", "pns-mcp"]
    }
  }
}
```

Підстав свої `<UV>` і `<PROJECT>` з кроку 3. Потім **повністю** перезапусти Claude Desktop:
вийди з програми, а на Windows закрий її ще й у треї. Інструменти з'являться в меню 🔨 у будь-якому
новому чаті.

### Примітки

- Креди й акаунти читаються з `.env` у `<PROJECT>`, тож не важливо, в якій теці відкритий чат.
  Змінні з конфігу MCP (`-e …` у Claude Code чи `"env": {…}` у Desktop) мають пріоритет над `.env`.
- Код запускається прямо з `<PROJECT>`. Після `git pull` чи зміни `.env` достатньо почати нову
  сесію Claude Code або перезапустити Desktop. Якщо переносиш теку, онови шлях в обох конфігах.
- Щоб перевірити роботу, у новому чаті спитай «хто я в ПНС» (інструмент `whoami`).
- Якщо сервер не стартує, запусти вручну `uv --directory "<PROJECT>" run pns-mcp`: помилки
  (немає `.env`, невірний логін) будуть видно в терміналі. Вийти можна через Ctrl+C.
