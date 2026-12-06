# Гайка — помощник TerraFirmaGreg

Гайка читает игровой чат через SFTP, отвечает через RCON и при необходимости ищет информацию в интернете. Ответы намеренно публичные: команда `tellraw @a` показывает их всем игрокам сервера.

## Что умеет

- Поддерживает отдельную историю разговора для каждого игрока.
- Разбирает сложные вопросы и объясняет решения нормальным русским языком.
- Ищет информацию в интернете и читает страницы, сверяя сведения с версией сборки.
- Использует отдельный детерминированный калькулятор для ковки на наковальне.
- Не обрезает ответы по фиксированному количеству строк: длинный ответ разбивается на несколько сообщений Minecraft.
- Кэширует результаты поиска и прочитанные страницы на 10 минут.
- Не позволяет содержимому веб-страниц подменять инструкции агента.

## Настройки модели

Обязательные параметры в `.env`:

- `LLM_BASE_URL` — базовый URL OpenAI-compatible API.
- `LLM_API_KEY` — ключ API.
- `LLM_MODEL` — точное имя модели.

Параметры работы агента (значения по умолчанию):

| Параметр | По умолчанию | Назначение |
|---|---:|---|
| `MAX_TOKENS` | 12000 | Максимум выходных токенов за один ответ API. Если модель сообщает об обрезании, Гайка может продолжить ответ ещё до двух раз. |
| `MAX_TOTAL_TOKENS` | 100000 | Учтённый суммарный расход токенов всех запросов в рамках одного вопроса. Работает, если провайдер возвращает `usage.total_tokens`. |
| `ANSWER_TIMEOUT` | 300 | Общий срок работы над одним вопросом, секунд. |
| `LLM_REQUEST_TIMEOUT` | 90 | Таймаут одного запроса к модели, секунд. |
| `MAX_TOOL_ROUNDS` | 8 | Максимум циклов работы модели с инструментами. |
| `MAX_TOOL_CALLS` | 32 | Общий предохранитель по числу вызовов инструментов; отдельного лимита поисков или посещённых страниц нет. |
| `MAX_TOOL_RESULT_CHARS` | 100000 | Максимальный суммарный объём текста, полученного от инструментов, на один вопрос. |

Эти ограничения — предохранители от бесконечного поиска и неконтролируемых расходов, а не ограничения на длину обычного ответа. Если провайдер не возвращает статистику `usage`, токенный бюджет не может быть точно проверен; в этом случае остаются ограничения по времени и инструментам.

Дополнительные параметры `LLM_EXTRA_JSON` передаются напрямую в API. Поддерживаемые поля зависят от провайдера и модели (например, настройки reasoning). Не добавляйте туда параметры, которые ваш API не поддерживает.

## Запуск

```bash
pip install -r requirements.txt
python gaika.py
```

Тестовый режим без подключения к игровому серверу:

```bash
python gaika.py --test
```

В тестовом режиме вводите строки вида:

```text
<Игрок> Гайка, как сделать бронзу?
```

## Важные файлы

- `persona.txt` — характер и манера общения.
- `pack_info.txt` — версия сборки, сведения о сервере и приоритет источников.
- `anvil.py` — локальный калькулятор ковки.
- `tools.py` — веб-поиск, чтение страниц и инструменты доступа к базе мира.

## World database integration

Gaika is connected to the local SQLite world database:

- On every player question, Gaika automatically loads a compact profile, team membership, important notes and a cautious progress summary for the chat sender.
- Model tools: `get_player_profile`, `list_quest_chapters`, `search_quests`, `get_quest_details`, `get_quest_progress`, `list_player_notes` and `save_player_note`.
- Quest details include the chapter, stored dependency data, resolvable prerequisite quest titles, tasks and rewards.
- Gaika can save its own player notes. Imported game data and raw progress observations remain read-only to the assistant.
- Progress values are deliberately labelled as raw FTB observations until their exact meaning is verified. Gaika must not claim that a quest is completed from an ambiguous raw value.
- The database is local at `data/gaika_world.sqlite` by default and can be overridden with `GAIKA_DB_PATH`.

The collector remains a separate process. It polls RCON and, when players are online, imports player/team records, FTB quest definitions and progress over read-only SFTP. Start it in a second CMD window with `python collector.py` when you want the local database refreshed. It shares the local `.env` file and never writes to server files.

Validate the integration after pulling:

```cmd
pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m py_compile world_db.py collector.py gaika.py tools.py
```

Then start Gaika normally with `python gaika.py`. It initializes the local database schema safely and includes the current chat player's profile in the model context.
