# tg-mcp: удалённый MCP-сервер для личного Telegram (только чтение)

Сервер даёт Claude доступ на чтение к вашему пользовательскому аккаунту Telegram. Работает через
MTProto (Telethon), а не через Bot API. Подключается в claude.ai как custom connector по Streamable HTTP.

- Python 3.12, Telethon, официальный MCP Python SDK (`mcp` 2.3: класс `MCPServer`, бывший `FastMCP`).
- Docker Compose: контейнер приложения и Caddy с автоматическим HTTPS.
- Эндпоинт доступен только по секретному пути `https://<DOMAIN>/mcp/<MCP_SECRET_PATH>`, на любой другой путь сервер отвечает 404.
- Сервер сам не логинится в Telegram. Сессию создаёт отдельный скрипт `login.py`, который вы запускаете у себя.
- Инструменты только читают: отправки, удаления и редактирования нет, сообщения не помечаются прочитанными.

## Инструменты

| Инструмент | Параметры | Что возвращает |
|---|---|---|
| `list_dialogs` | `limit=50`, `unread_only=false` | id, название, тип (`user`, `bot`, `group`, `supergroup`, `forum`, `channel`, `community`), число непрочитанных, дата последнего сообщения |
| `get_messages` | `chat_id`, `limit=50`, `offset_id=None`, `since=None` | сообщения от новых к старым: id, дата, автор, текст, `reply_to`, тип медиа; `next_offset_id` для следующей страницы |
| `search_messages` | `query`, `chat_id=None`, `limit=50` | поиск по всем чатам или в одном чате |
| `get_unread` | `limit_per_chat=20` | непрочитанные сообщения по чатам (до 50 чатов за вызов) |
| `get_chat_info` | `chat_id` | описание, число участников, до 200 участников |

Как работают ограничения:
- `limit` приводится к диапазону 1..200.
- Текст сообщения обрезается до `MAX_TEXT_CHARS`, у обрезанного сообщения стоят `text_truncated` и исходная длина `text_length`.
- Ответ инструмента не длиннее `MAX_RESPONSE_CHARS`. Если всё не поместилось, список обрезается, в ответе `truncated: true`, а `get_messages` возвращает `next_offset_id`. Первое сообщение `get_messages` отдаёт всегда, при необходимости с дополнительно урезанным текстом, поэтому пагинация не застревает.
- `get_unread` перечисляет в `skipped_chats` (`id`, `title`, `unread_count`) чаты, которые не попали в ответ: сверх 50 чатов, не влезли в размер ответа или не успели обработаться. Их можно дочитать через `get_messages`.
- Вызов инструмента ограничен `TOOL_TIMEOUT`, один запрос к Telegram - 30 секундами. Если `get_unread` или `search_messages` по `ALLOWED_CHATS` не успели обойти все чаты (время, FloodWait, нет связи), они возвращают то, что успели, с `truncated: true`, причиной в `interrupted` и `retry_after` для FloodWait. Необработанные чаты перечислены в `skipped_chats` и `not_searched_chat_ids`, для них можно вызвать `search_messages(query, chat_id=...)`.
- Пагинация: `get_messages(chat_id, offset_id=<next_offset_id>)` возвращает сообщения старше указанного.
- `since` принимает дату в ISO 8601 (`2026-12-01`, `2026-12-01T10:00:00+03:00`). Время без часового пояса считается UTC.
- Медиа не скачиваются, в ответе только тип: `photo`, `video`, `voice`, `audio`, `video_note`, `sticker`, `gif`, `document` (имя файла, MIME, размер), `geo`, `poll`, `webpage` и т. д.
- `chat_id` берётся из `list_dialogs`. Пользователь > 0, группа < 0, канал или супергруппа `-100...`.

## 1. api_id и api_hash

1. Войдите на <https://my.telegram.org> по номеру телефона аккаунта.
2. Откройте **API development tools** и создайте приложение. Название и short name любые, платформа: Desktop.
3. Сохраните `App api_id` (число) и `App api_hash` (строка). Это `TG_API_ID` и `TG_API_HASH`.

Не публикуйте api_hash. Не используйте аккаунт для спама и массовых действий: Telegram ограничивает такие аккаунты.

## 2. Сессия: login.py

`login.py` запускается у вас локально в интерактивном режиме. Он спрашивает телефон, код из Telegram и
пароль 2FA (если он включён), затем печатает строку `TG_SESSION=...`.

```bash
uv sync
uv run python login.py
```

Если `TG_API_ID` и `TG_API_HASH` заданы в окружении, скрипт возьмёт их оттуда, иначе спросит.
Без локального Python можно запустить скрипт из образа:

```bash
docker build -t tg-mcp .
docker run -it --rm --entrypoint python tg-mcp login.py
```

Строка сессии даёт полный доступ к аккаунту, храните её как пароль. Отозвать доступ можно в Telegram:
Настройки > Устройства > завершить сеанс этого приложения.

Сервер с этой строкой только подключается и проверяет авторизацию. Если сессия не авторизована или
отозвана, сервер не стартует и пишет в лог: `Сессия TG_SESSION не авторизована: запустите login.py ...`.

## 3. Конфигурация

```bash
cp .env.example .env
python3 -c "import secrets; print(secrets.token_urlsafe(32))"   # значение для MCP_SECRET_PATH
```

| Переменная | Обязательна | По умолчанию | Назначение |
|---|---|---|---|
| `TG_API_ID`, `TG_API_HASH` | да | | данные приложения с my.telegram.org |
| `TG_SESSION` | да | | StringSession из `login.py` |
| `MCP_SECRET_PATH` | да | | секрет в пути `/mcp/<секрет>`, не короче 32 символов, `A-Z a-z 0-9 - _` |
| `DOMAIN` | для Caddy | | домен сервера; по умолчанию попадает в разрешённые `Host` |
| `ALLOWED_CHATS` | нет | все чаты | id чатов через запятую; все инструменты работают только с ними |
| `LOG_LEVEL` | нет | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` |
| `MCP_ALLOWED_HOSTS` | нет | `DOMAIN` + localhost | разрешённые значения заголовка `Host` (защита от DNS rebinding) |
| `MCP_API_KEY` | нет | | если задан, дополнительно нужен заголовок `Authorization: Bearer <ключ>` |
| `RATE_LIMIT_PER_MIN` | нет | `60` | запросов в минуту к эндпоинту, сверх лимита ответ 429 с `Retry-After`; `0` выключает лимит |
| `MAX_TEXT_CHARS` | нет | `4000` | обрезка текста одного сообщения и описания чата |
| `MAX_RESPONSE_CHARS` | нет | `100000` | максимальный размер ответа инструмента (у claude.ai предел около 150 000) |
| `FLOOD_WAIT_MAX` | нет | `30` | сколько секунд FloodWait сервер может переждать за один вызов инструмента (суммарно по всем запросам). Каждый запрос повторяется после ожидания не больше одного раза. Если Telegram просит ждать дольше остатка или FloodWait повторился, инструмент вернёт ошибку `Telegram ограничил частоту запросов (FloodWait), повторите через N с` |
| `TOOL_TIMEOUT` | нет | `200` | предельное время одного вызова инструмента в секундах (у claude.ai таймаут 240 с). По истечении инструмент вернёт ошибку `Вызов не уложился в TOOL_TIMEOUT=...` |
| `AUTH_MODE` | нет | `secret_path` | `oauth` зарезервирован под v2 и пока не запускается |
| `PORT` | нет | `8000` | порт приложения внутри контейнера (Caddy и healthcheck ждут 8000) |

Про `ALLOWED_CHATS`:
- `list_dialogs` и `get_unread` показывают только разрешённые чаты.
- `get_messages`, `get_chat_info` и `search_messages` с `chat_id` отказывают для остальных чатов и не обращаются к Telegram.
- `search_messages` без `chat_id` ищет по каждому разрешённому чату отдельно, а не глобальным поиском.

## 4. Развёртывание на VPS

Требования claude.ai к удалённому серверу: публичный HTTPS на порту 443, домен с A-записью на IPv4-адрес
(только AAAA-записи недостаточно), транспорт Streamable HTTP.

1. Нужен VPS с Docker и Compose v2 (`docker compose`) или `docker-compose` 1.29+.
2. Создайте A-запись `DOMAIN` на IPv4 сервера. Откройте входящие 80/tcp (выпуск сертификата) и 443/tcp.
3. Скопируйте каталог проекта на сервер, например `rsync -a --exclude .venv --exclude .env ./ user@server:tg-mcp/`
   (или `scp -r`). Если вы держите проект в своём git-репозитории, можно сделать `git clone`. На сервере
   заполните `.env` (раздел 3) и ограничьте доступ к файлу: `chmod 600 .env`.
4. Запустите:

   ```bash
   docker compose up -d --build
   docker compose logs -f app      # ждём "telegram connected" и "mcp endpoint ready"
   ```

5. Обновление: скопируйте новые файлы тем же `rsync` (`.env` на сервере он не тронет) или сделайте
   `git pull`, если проект в вашем репозитории, затем `docker compose up -d --build`.

Контейнер приложения не публикует порты наружу, снаружи доступен только Caddy. Caddy сам получает и
продлевает сертификат Let's Encrypt; данные лежат в volume `caddy_data`. Access-логи в Caddy и uvicorn
выключены, потому что путь запроса содержит секрет. По той же причине в Caddy выключен журнал ошибок
`http.log.error`: при 502 (например, пока приложение перезапускается) он пишет URI запроса целиком.

Если сервер не стартует, причина будет в `docker compose logs app`:
- не задана переменная окружения;
- повреждена `TG_SESSION`;
- сессия не авторизована;
- нет связи с Telegram.

Compose перезапускает упавший контейнер, поэтому одна и та же ошибка будет повторяться в логе.

Дополнительно можно пускать только IP коннекторов Anthropic (160.79.104.0/21, 153.61.216.0/21). Для этого
раскомментируйте блок в `Caddyfile`. Тогда MCP Inspector с другого адреса работать перестанет.

## 5. Проверка

Быстрая проверка curl (секрет берётся из `.env` и не попадает в историю shell):

```bash
set -a; . ./.env; set +a
curl -s -o /dev/null -w '%{http_code}\n' "https://$DOMAIN/"                    # 404
curl -s "https://$DOMAIN/mcp/$MCP_SECRET_PATH" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"curl","version":"1"}}}'
```

Если задан `MCP_API_KEY`, добавьте `-H "Authorization: Bearer $MCP_API_KEY"`.

### MCP Inspector

```bash
npx @modelcontextprotocol/inspector
```

1. В открывшемся интерфейсе выберите **Transport Type: Streamable HTTP**.
2. URL: `https://<DOMAIN>/mcp/<MCP_SECRET_PATH>`. Если задан `MCP_API_KEY`, добавьте в Authentication
   заголовок `Authorization` со значением `Bearer <ключ>`.
3. Режим подключения оставьте через прокси Inspector (по умолчанию). Сервер не отдаёт CORS-заголовки,
   поэтому прямое подключение из браузера не работает.
4. Нажмите **Connect**, затем **Tools > List Tools**. Должно быть 5 инструментов. Вызовите
   `list_dialogs`.

Без интерфейса: `npx @modelcontextprotocol/inspector --cli "https://$DOMAIN/mcp/$MCP_SECRET_PATH" --transport http --method tools/list`.

Локально сервер можно проверить до развёртывания: `set -a; . ./.env; set +a; uv run python -m tg_mcp`.
Затем укажите в Inspector `http://localhost:8000/mcp/<MCP_SECRET_PATH>`.

## 6. Подключение к claude.ai

В ТЗ указан путь Settings > Plugins > Add custom connector. В актуальной документации claude.ai такого
пункта нет, путь сейчас такой:

- **Pro и Max:** откройте `claude.ai/customize/connectors` (Customize > Connectors), нажмите **+ Add** и
  выберите **Add custom connector**.
- **Team и Enterprise:** Organization settings > Connectors > Add custom connector. Добавлять могут только
  Owners, затем участники включают коннектор у себя.

Заполните форму:
- **Name:** например, `Telegram`.
- **URL:** `https://<DOMAIN>/mcp/<MCP_SECRET_PATH>`, только `https://`. Запрос на `http://` уйдёт открытым
  текстом вместе с секретом в пути ещё до того, как Caddy ответит редиректом 308 на HTTPS. Если такое
  случилось, смените `MCP_SECRET_PATH`.
- **Вход:** "No sign-in". Если задан `MCP_API_KEY`, выберите "API key" и укажите ключ: claude.ai будет
  отправлять `Authorization: Bearer <ключ>`.

Затем включите коннектор в чате через меню инструментов. Ограничения claude.ai: результат инструмента
около 150 000 символов (поэтому `MAX_RESPONSE_CHARS` по умолчанию 100 000), таймаут вызова 240 с
(поэтому `TOOL_TIMEOUT` по умолчанию 200 с, а `FLOOD_WAIT_MAX` 30 с на вызов).

## 7. Безопасность

- Секретный путь работает как пароль. Он не должен попадать в логи, скриншоты и репозиторий. Если секрет
  утёк, смените `MCP_SECRET_PATH`, перезапустите сервер и обновите URL коннектора.
- Пути сравниваются за постоянное время (`hmac.compare_digest`). На неверный путь, путь со слэшем на
  конце и любые другие запросы сервер отвечает 404 с пустым телом, без редиректов.
- Заголовки `Host` и `Origin` проверяет SDK (защита от DNS rebinding): чужой `Host` получает 421, чужой
  `Origin` получает 403.
- Rate limit на эндпоинт (`RATE_LIMIT_PER_MIN`). К Telegram одновременно идут не больше 2 запросов;
  ожидание FloodWait этот лимит не занимает.
- В лог попадают только имя инструмента, `chat_id`, `limit`, длина поискового запроса, число результатов,
  длительность и тип ошибки. Тексты сообщений, поисковые запросы, сессия и секреты не логируются. Логи
  Telethon и SDK подняты до уровня WARNING. Совпадения с секретами в итоговой строке лога, включая
  трейсбеки, заменяются на `***`.
- `ALLOWED_CHATS` ограничивает, какие чаты видит Claude.

## Разработка

```bash
uv sync
uv run pytest
uv run ruff check && uv run ruff format --check
```

Тесты не ходят в Telegram: клиент Telethon заменён фейком (`tests/conftest.py`). Фейк записывает вызовы,
и тесты проверяют, что сервер не вызывает `start()`, `sign_in` и методы пометки прочитанным.

```
login.py                  интерактивный вход, печатает TG_SESSION
src/tg_mcp/
  __main__.py             точка входа: uvicorn без access-лога
  config.py               настройки из env и их проверка
  app.py                  ASGI-приложение: lifespan (Telegram + SDK), гард, rate limit
  auth/secret_path.py     секретный путь (v1) и необязательный API key
  auth/oauth.py           заготовка OAuth 2.1 (v2)
  telegram.py             обёртка над TelegramClient: только чтение, FloodWait, ALLOWED_CHATS
  tools.py                5 инструментов MCP
  serializers.py          сообщения, диалоги и сущности в JSON
  limits.py               rate limit, бюджет размера ответа, clamp
  logging_setup.py        настройка логов и маскирование секретов
tests/                    pytest с фейковым Telethon
Dockerfile, docker-compose.yml, Caddyfile
```

## Роадмап: OAuth 2.1 (v2)

В v1 доступ защищён секретным путём (плюс необязательный API key). Следующий шаг: OAuth 2.1 с Dynamic
Client Registration и PKCE. claude.ai поддерживает этот способ входа.

План (подробнее в `src/tg_mcp/auth/oauth.py`):
- `AUTH_MODE=oauth` включает `MCPServer(auth=AuthSettings(...), auth_server_provider=...)` из SDK.
- Провайдер реализует `register_client` (DCR), выдачу кода с проверкой PKCE S256, токены и отзыв. Данные
  хранятся в sqlite в volume.
- Вход владельца подтверждается одноразовой страницей с паролем.
- Гард пропускает только маршруты OAuth (`/.well-known/oauth-authorization-server`,
  `/.well-known/oauth-protected-resource/...`, `/authorize`, `/token`, `/register`, `/revoke`) и `/mcp`.
  Всё остальное по-прежнему получает 404.

Сейчас `AUTH_MODE=oauth` останавливает запуск с ошибкой `NotImplementedError`.
