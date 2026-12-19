# tg-mcp: удалённый MCP-сервер для личного Telegram (только чтение)

Сервер даёт Claude доступ на чтение к вашему пользовательскому аккаунту Telegram. Работает через
MTProto (Telethon), а не через Bot API. Подключается в claude.ai как custom connector по Streamable HTTP.

- Python 3.12, Telethon, официальный MCP Python SDK (`mcp` 2.3: класс `MCPServer`, бывший `FastMCP`).
- Docker Compose: контейнер приложения и Caddy с автоматическим HTTPS. За домашним роутером Caddy можно
  не запускать, если TLS терминирует роутер (раздел 4, "За домашним роутером").
- Эндпоинт доступен только по секретному пути `https://<DOMAIN>/mcp/<MCP_SECRET_PATH>`, на любой другой путь сервер отвечает 404.
- Сервер сам не логинится в Telegram. Сессию создаёт отдельный скрипт `login.py`, который вы запускаете у себя.
- Инструменты только читают: отправки, удаления и редактирования нет, сообщения не помечаются прочитанными.

## Инструменты

| Инструмент | Параметры | Что возвращает |
|---|---|---|
| `list_dialogs` | `limit=50`, `unread_only=false` | id, название, тип (`user`, `bot`, `group`, `supergroup`, `forum`, `channel`, `community`), число непрочитанных, дата последнего сообщения |
| `get_messages` | `chat_id`, `limit=50`, `offset_id=None`, `since=None`, `around_id=None` | сообщения от новых к старым: id, дата, автор, текст, `reply_to`, тип медиа, ссылка и подробности (см. ниже); `next_offset_id` для следующей страницы |
| `search_messages` | `query`, `chat_id=None`, `limit=50` | поиск по всем чатам или в одном чате |
| `get_unread` | `limit_per_chat=20` | непрочитанные сообщения по чатам (до 50 чатов за вызов) |
| `get_chat_info` | `chat_id` | описание, число участников, до 200 участников |

Поля сообщения: всегда `id`, `date`, `sender`, `text`, `reply_to`; остальные выводятся, только если не пустые:
- `link` - ссылка на сообщение: `https://t.me/<username>/<id>` в публичном канале или группе, `https://t.me/c/<id канала без -100>/<id>` в приватной супергруппе или канале, в теме форума - с id темы в пути. У личных чатов и обычных групп ссылок нет.
- `forwarded_from` - источник пересылки: `id`, `name` (если известны) и исходная дата `date`.
- `reactions` - список `{emoji, count}`; кастомные эмодзи - `custom`.
- `views`, `edit_date`, `pinned`, `post_author` (подпись автора поста в канале), `comments_count` (комментарии к посту канала с обсуждением), `topic_id` (тема форума, `1` - общая тема).
- `media`, `service` (тип служебного сообщения), `out: true` у своих сообщений; у своих сообщений в личных чатах `sender` может быть `null`, признак своего - `out: true`.
- `text_truncated`, `text_length` - см. ниже.

Как работают ограничения:
- `limit` приводится к диапазону 1..200.
- Текст сообщения отдаётся в markdown Telethon: `**жирный**`, `__курсив__`, `~~зачёркнутый~~`, `` `код` ``, ```` ```блок``` ````, `[текст](url)`. Скрытые ссылки и упоминания по имени (`tg://user?id=...`) сохраняются как `[текст](url)`, одиночные `_` и `*` (`snake_case`, `a*b`) остаются как есть.
- Текст обрезается до `MAX_TEXT_CHARS` по markdown-тексту и не разрывает ссылку: если граница попадает внутрь `[текст](url)`, текст обрезается перед ссылкой. У обрезанного сообщения стоят `text_truncated` и длина полного markdown-текста `text_length`.
- Ответ инструмента не длиннее `MAX_RESPONSE_CHARS`. Если всё не поместилось, список обрезается, в ответе `truncated: true`, а `get_messages` возвращает `next_offset_id`. Первое сообщение `get_messages` отдаёт всегда, при необходимости с дополнительно урезанным текстом, поэтому пагинация не застревает.
- `get_unread` перечисляет в `skipped_chats` (`id`, `title`, `unread_count`) чаты, которые не попали в ответ: сверх 50 чатов, не влезли в размер ответа, не успели обработаться или Telegram вернул по ним ошибку. У чата с ошибкой есть поле `error` с её кодом, например `ChannelPrivateError`, остальные чаты обрабатываются дальше. Пропущенные чаты можно дочитать через `get_messages`.
- Вызов инструмента ограничен `TOOL_TIMEOUT`, один запрос к Telegram - 30 секундами. Если `get_unread` или `search_messages` по `ALLOWED_CHATS` не успели обойти все чаты (время, FloodWait, нет связи), они возвращают то, что успели, с `truncated: true`, причиной в `interrupted` и `retry_after` для FloodWait. Необработанные чаты перечислены в `skipped_chats` и `not_searched_chat_ids`, для них можно вызвать `search_messages(query, chat_id=...)`. Если Telegram вернул ошибку по одному из разрешённых чатов (например, `ChannelPrivateError`), `search_messages` ищет в остальных, а этот чат кладёт в `not_searched_chat_ids` и в `chat_errors` (`id`, `error`).
- Пагинация: `get_messages(chat_id, offset_id=<next_offset_id>)` возвращает сообщения старше указанного.
- Контекст вокруг сообщения: `get_messages(chat_id, around_id=<id>)` возвращает `limit` сообщений вокруг указанного (половина `limit` новее, остальное - само сообщение и старше), от новых к старым. Само сообщение помечено `around: true`, в ответе `around_id` и `around_found`. Если сообщения с таким id нет (удалено), приходят его соседи и `around_found: false`. `around_id` нельзя сочетать с `offset_id` и `since`; более старые сообщения дочитываются через `next_offset_id`, как обычно.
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

Чтобы сессия не появлялась на экране, запустите скрипт прямо на сервере с `--env-file`: он сам
впишет `TG_API_ID`, `TG_API_HASH` и `TG_SESSION` в `.env` и выставит ему права 600.

```bash
cd ~/apps/telegram-mcp   # каталог с .env и docker-compose.yml
docker compose build app
docker compose run --rm --no-deps --user "$(id -u):$(id -g)" -v "$PWD/.env:/app/.env" \
  --entrypoint python app login.py --env-file /app/.env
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
| `MCP_ALLOWED_HOSTS` | нет | `DOMAIN` + localhost | разрешённые значения заголовка `Host` (защита от DNS rebinding), регистр букв не важен |
| `MCP_API_KEY` | нет | | если задан, дополнительно нужен заголовок `Authorization: Bearer <ключ>` |
| `RATE_LIMIT_PER_MIN` | нет | `60` | запросов в минуту к эндпоинту, сверх лимита ответ 429 с `Retry-After`; `0` выключает лимит |
| `MAX_TEXT_CHARS` | нет | `4000` | обрезка текста одного сообщения и описания чата |
| `MAX_RESPONSE_CHARS` | нет | `100000` | максимальный размер ответа инструмента (у claude.ai предел около 150 000) |
| `FLOOD_WAIT_MAX` | нет | `30` | сколько секунд FloodWait сервер может переждать за один вызов инструмента (суммарно по всем запросам). Каждый запрос повторяется после ожидания не больше одного раза. Если Telegram просит ждать дольше остатка или FloodWait повторился, инструмент вернёт ошибку `Telegram ограничил частоту запросов (FloodWait), повторите через N с` |
| `TOOL_TIMEOUT` | нет | `200` | предельное время одного вызова инструмента в секундах (у claude.ai таймаут 240 с). По истечении инструмент вернёт ошибку `Вызов не уложился в TOOL_TIMEOUT=...` |
| `AUTH_MODE` | нет | `secret_path` | `oauth` зарезервирован под v2 и пока не запускается |
| `CADDY_HTTP_PORT`, `CADDY_HTTPS_PORT` | нет | `80`, `443` | порты Caddy на хосте (переменные Compose) |
| `COMPOSE_FILE`, `APP_BIND`, `APP_PORT` | для режима за роутером | | включают `docker-compose.proxy.yml`: приложение слушает HTTP на `APP_BIND:APP_PORT`, Caddy не запускается (раздел 4) |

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
   заполните `.env` (раздел 3) и ограничьте доступ к файлу: `chmod 600 .env`. `TG_SESSION` для сервера
   получите отдельным запуском `login.py` и больше нигде эту строку не запускайте: `login.py` отключается от
   Telegram до того, как напечатает строку, а второй одновременный клиент с той же сессией приводит к её
   аннулированию (см. предупреждение в разделе 5).
4. Запустите:

   ```bash
   docker compose up -d --build
   docker compose logs -f app      # ждём "telegram connected" и "mcp endpoint ready"
   ```

5. Обновление: скопируйте новые файлы тем же `rsync` (`.env` на сервере он не тронет) или сделайте
   `git pull`, если проект в вашем репозитории, затем `docker compose up -d --build`.

Контейнер приложения не публикует порты наружу, снаружи доступен только Caddy (в режиме за роутером
приложение слушает `APP_BIND:APP_PORT`, см. ниже). Caddy сам получает и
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

### За домашним роутером

Если сервер стоит в домашней сети, а внешний 443 занят самим роутером, claude.ai всё равно нужен публичный
HTTPS на порту 443 по IPv4. Есть два варианта.

**(а) TLS на роутере: веб-приложение KeenDNS (основной вариант для Keenetic).** Роутер сам принимает HTTPS на
внешнем 443 со своим сертификатом Let's Encrypt и передаёт запросы по HTTP на адрес в домашней сети. Caddy на
сервере не запускается, порты 80 и 443 сервера не нужны. Схема описана для режима KeenDNS "Прямой доступ".

1. Зарегистрируйте сервер в списке устройств роутера и закрепите за ним постоянный IP-адрес.
2. Допишите в `.env` сервера (адрес, порт и имена замените своими; комментарии в той же строке `.env` не
   поддерживаются):

   ```bash
   COMPOSE_FILE=docker-compose.yml:docker-compose.proxy.yml
   APP_BIND=192.168.1.60
   APP_PORT=38086
   DOMAIN=tg.myrouter.keenetic.pro
   MCP_ALLOWED_HOSTS=tg.myrouter.keenetic.pro,192.168.1.60,192.168.1.60:38086
   MCP_API_KEY=<python3 -c "import secrets; print(secrets.token_hex(32))">
   ```

   `APP_BIND` - LAN-адрес сервера, `APP_PORT` - свободный порт на нём. `COMPOSE_FILE` подключает
   `docker-compose.proxy.yml`, поэтому обычный `docker compose up -d --build` публикует приложение на
   `APP_BIND:APP_PORT` и не запускает Caddy (он переведён в профиль `caddy`). В `MCP_ALLOWED_HOSTS` есть и имя
   KeenDNS, и внутренний адрес: веб-приложение KeenDNS (проверено) передаёт `Host: <APP_BIND>` без порта.
   Без него SDK ответит 421 `Invalid Host header`.
   `MCP_API_KEY` нужен, потому что путь запроса с секретом может попасть в журнал роутера, а заголовок туда не
   попадает.
3. Проверьте из домашней сети: `curl -s -o /dev/null -w '%{http_code}\n' http://192.168.1.60:38086/` должен
   вернуть `404`.
4. В веб-интерфейсе Keenetic откройте "Доменное имя" (Domain Name), вкладку KeenDNS, и в разделе "Доступ к
   веб-приложениям домашней сети" (Access to Web Applications Running on Your Network) нажмите "Добавить":
   - устройство (Host): сервер из шага 1;
   - доменное имя: `tg`, получится имя 4-го уровня `tg.myrouter.keenetic.pro`;
   - доступ из интернета (Remote access from the Internet): без ограничений (Unrestricted). Не включайте
     авторизацию роутера: claude.ai её не пройдёт;
   - TCP-порт: `APP_PORT`.

   Названия пунктов зависят от версии KeeneticOS.
5. Проверьте снаружи, например через мобильный интернет, командами из раздела 5 с заголовком `Authorization`.
   URL коннектора: `https://tg.myrouter.keenetic.pro/mcp/<MCP_SECRET_PATH>`, вход "API key".

Что не проверено и зависит от роутера:
- Таймаут прокси Keenetic на долгие ответы. `get_unread` и `search_messages` могут работать до `TOOL_TIMEOUT`
  (200 с). Если долгие вызовы обрываются с 502 или 504, уменьшите `TOOL_TIMEOUT`, например до 50 с: тогда
  сервер раньше вернёт частичный результат.
- Передаёт ли прокси заголовок `Authorization`. Если снаружи с верным ключом приходит 404, а из домашней сети
  на `APP_BIND:APP_PORT` с тем же ключом 200, прокси заголовок срезает. Тогда уберите `MCP_API_KEY` (останется
  только секретный путь) или используйте вариант (б).
- Между роутером и сервером запросы идут по HTTP: секретный путь и ключ видны в домашней сети.

**(б) Проброс внешнего 443 на Caddy сервера.** Роутер передаёт TCP как есть, сертификат получает Caddy.
- В `.env` не задавайте `COMPOSE_FILE`. Задайте `DOMAIN` с A-записью на внешний IPv4 роутера и свободные порты
  Caddy на сервере, например `CADDY_HTTPS_PORT=8443` и `CADDY_HTTP_PORT=8080`.
- На роутере пробросьте внешний TCP 443 на `сервер:CADDY_HTTPS_PORT`. Caddy получит сертификат по TLS-ALPN
  через 443, поэтому проброс внешнего 80 на `CADDY_HTTP_PORT` необязателен: без него не будет только
  редиректа с `http://`.
- Минус: роутер теряет свой внешний 443, и HTTPS-доступ к нему и к веб-приложениям через KeenDNS перестаёт
  работать.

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

Локально сервер можно проверить до развёртывания: `set -a; . ./.env.local; set +a; uv run python -m tg_mcp`.
Затем укажите в Inspector `http://localhost:8000/mcp/<MCP_SECRET_PATH>`.

Одна строка `TG_SESSION` - один работающий экземпляр. Если та же сессия подключена одновременно из двух мест
(локальный запуск и сервер, два сервера), Telegram отвечает `AuthKeyDuplicatedError` и аннулирует сессию,
после чего нужен новый `login.py`. Для локальной проверки получите отдельную сессию через `login.py`, держите
её в отдельном файле (`.env.local`, не в `.env` сервера) и после проверки завершите её в Telegram:
Настройки > Устройства.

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
- Rate limit на эндпоинт (`RATE_LIMIT_PER_MIN`). Он стоит после проверки секретного пути и API key: запросы
  без секрета не ограничиваются и сразу получают 404, к Telegram они не обращаются. К Telegram одновременно
  идут не больше 2 запросов; ожидание FloodWait этот лимит не занимает.
- Переменные из `.env` (`env_file`) попадают в конфигурацию контейнера. Их видит каждый, кто может выполнить
  `docker inspect`, то есть root и пользователи группы `docker`. `chmod 600 .env` защищает только сам файл,
  поэтому не давайте доступ к Docker на сервере посторонним.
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

CI (`.github/workflows/ci.yml`) на каждый push и pull request выполняет те же команды с `uv sync --locked`.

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
docker-compose.proxy.yml  режим за роутером: HTTP на APP_BIND:APP_PORT, без Caddy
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
