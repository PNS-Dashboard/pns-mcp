# pns-mcp

MCP-сервер для ПНС ХНЕУ ([pns.hneu.edu.ua](https://pns.hneu.edu.ua)). Дає Claude ходити в Moodle
напряму від твого імені: курси, дедлайни, оцінки, вміст курсів, відвідуваність і самовідмітка.
Від pns-dashboard не залежить — сам логіниться в ПНС і сам парсить сторінки.

## Інструменти

| Інструмент | Що робить |
|---|---|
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

## Встановлення

Потрібен [uv](https://docs.astral.sh/uv/).

```bash
cp .env.example .env    # і впиши PNS_USERNAME / PNS_PASSWORD
uv sync
```

### Claude Code

```bash
claude mcp add pns-hneu -s user -- uv run --directory C:/Users/Vadim/Desktop/pns-mcp pns-mcp
```

`-s user` — сервер доступний у всіх проєктах. Креди беруться з `.env` у теці проєкту;
замість нього можна передати `-e PNS_USERNAME=… -e PNS_PASSWORD=…`.

### Claude Desktop

`%APPDATA%\Claude\claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "pns-hneu": {
      "command": "uv",
      "args": ["run", "--directory", "C:/Users/Vadim/Desktop/pns-mcp", "pns-mcp"]
    }
  }
}
```