# Buben API — интеграция нативного iOS-клиента

Документ описывает фактический HTTP API существующего backend Buben. Не создавать отдельную базу, не обращаться из iOS напрямую к PostgreSQL и не переносить генерацию ответов в приложение. Все запросы идут на существующий HTTPS-домен Buben.

## Базовый адрес

`https://buben-production.up.railway.app`

Префикс API: `/api`. Проверка доступности: `GET /health`.

Все запросы и ответы — JSON UTF-8, кроме случаев, где указано иное.

## Важное ограничение авторизации

Текущий backend поддерживает:
- Telegram Mini App: `POST /api/auth` с `{"initData":"<Telegram.WebApp.initData>"}`, подпись initData проверяется сервером.
- Гостевую сессию: `POST /api/auth` с пустым объектом; сервер устанавливает HttpOnly Secure cookie `buben_guest`.

Текущий API **ещё не принимает Telegram OpenID Connect ID token и не выдаёт Bearer-токен для нативного iOS-клиента**. Нельзя подменять это передачей Telegram user ID или username: это не является аутентификацией. Для полноценного Swift-входа требуется отдельный серверный обмен Telegram OIDC ID token на Buben access/refresh session. До появления этого endpoint Swift может использовать гостевую cookie-сессию через URLSession с cookie storage. Не хранить bot token, ключи моделей или секреты в IPA.

## Авторизация и профиль

### Нативный вход через Telegram (iOS)

Для этого сценария Swift-клиент использует Telegram Login SDK / OIDC и получает подписанный `id_token`. Клиент никогда не отправляет Telegram ID как доказательство входа.

Серверная переменная Railway:
- `BUBEN_TELEGRAM_CLIENT_ID` — Client ID из BotFather → нужный бот → Login Widget. Это публичный идентификатор приложения, но его всё равно задаёт владелец проекта. Не путать с BOT_TOKEN.

Перед началом входа запросить одноразовый nonce:

`POST /api/auth/telegram/nonce`

Тело: `{}`

Ответ:
```json
{"nonce":"<random-value>","expires_in":600}
```

Передать этот nonce в Telegram Login SDK при получении ID token. После успешной авторизации отправить:

`POST /api/auth/telegram`

```json
{"id_token":"<signed-telegram-id-token>","nonce":"<nonce-from-server>"}
```

Сервер проверяет подпись по Telegram JWKS, алгоритм RS256, issuer, audience, срок действия и одноразовый nonce. Затем создаёт собственную Buben-сессию и возвращает:

```json
{
  "ok": true,
  "token_type": "Bearer",
  "access_token": "<opaque-buben-session>",
  "expires_in": 2592000,
  "user": {
    "id": 123456789,
    "username": "username",
    "first_name": "Name",
    "last_name": "",
    "is_guest": false
  }
}
```

Для всех следующих запросов передавать заголовок:

`Authorization: Bearer <access_token>`

Buben хранит только SHA-256-хеш сессии; сам токен хранится в iOS Keychain. Срок сессии — 30 дней. Сырой Telegram ID token не сохранять.

Выход:
`POST /api/auth/logout`

Передать тот же Bearer-заголовок. Ответ: `{"ok":true}`. Сессия отзывается на сервере.

Если `BUBEN_TELEGRAM_CLIENT_ID` не задан, нативная авторизация не активируется и сервер вернёт ошибку конфигурации. Не заменять его BOT_TOKEN и не добавлять Client Secret в IPA.

### Гостевой и Mini App вход

### POST /api/auth
Гостевая сессия:
```json
{}
```
Ответ:
```json
{
  "ok": true,
  "user": {
    "id": -123,
    "username": null,
    "first_name": "Гость",
    "last_name": "",
    "is_guest": true
  }
}
```
Для Telegram Mini App передавать `initData` в JSON. Не передавать обычный Telegram user ID как доказательство личности.

### GET /api/me
Требует действующую сессию. Возвращает профиль, регион и ограничения:
```json
{
  "user": {
    "id": 123,
    "username": "username",
    "first_name": "Name",
    "last_name": "",
    "is_guest": false,
    "country": "KG",
    "country_source": "ip_geolocation"
  },
  "restriction": null,
  "age_check": null
}
```

## Чаты

### GET /api/chats
Список чатов текущего пользователя:
```json
{"chats":[{"id":"UUID","title":"Новый чат","model":"base","created_at":"ISO-8601","updated_at":"ISO-8601"}]}
```

### POST /api/chats
Создать чат:
```json
{"model":"base","title":"Новый чат"}
```
Допустимые значения model: `base`, `human`, `code`, `man`, `bunny`. В данный момент `man` закрыт сервером и вернёт 403.
Ответ 201:
```json
{"chat":{"id":"UUID","title":"Новый чат","model":"base"}}
```

### GET /api/chats/{chat_id}
Получить чат и сообщения. В ответе `chat.messages` содержатся `id`, `role`, `content`, `created_at`, `rating`, `attachment_data_url`, `attachment_filename`, `client_request_id`.

### PATCH /api/chats/{chat_id}
Переименовать:
```json
{"title":"Новое название"}
```

### DELETE /api/chats/{chat_id}
Удалить один чат. `DELETE /api/chats` удаляет все чаты текущего пользователя.

## Генерация ответа модели

### POST /api/chat
Главный endpoint. Сервер сам загружает историю из PostgreSQL, применяет выбранный режим, память и общие знания Buben там, где это предусмотрено, вызывает серверный генератор и сохраняет сообщения в БД. Клиент не должен отправлять собственную копию всей истории как источник истины.

Запрос:
```json
{
  "chat_id": "UUID",
  "message": "Привет, Бубен",
  "client_request_id": "UUID",
  "generation_id": "UUID",
  "effort": "medium",
  "language": "ru"
}
```
Поля:
- `chat_id` — обязательный ID ранее созданного чата.
- `message` — обязательный текст, 1–8000 символов.
- `client_request_id` — UUID для безопасного повтора запроса без дублирования сообщений; рекомендуется создавать для каждого отправляемого сообщения.
- `generation_id` — UUID для отмены генерации.
- `effort` — уровень усилий: `low`, `medium`, `high`, `very_high`, `maximum`.
- `language` — `ru` или `en`; при отсутствии сервер ориентируется на язык сообщения.
- Для поддерживаемых AI-режимов можно приложить `image_data_url` в формате PNG/JPEG/WEBP base64 и `attachment_filename`. Изображение до 3 MB. Режим base не принимает изображения.

Успешный ответ:
```json
{
  "answer": "Ответ Бубена",
  "model": "base",
  "message_id": 456,
  "user_message_id": 455
}
```

Не вызывать сторонний LLM API из Swift. Не передавать API-ключи модели в приложение. Источник ответов — серверный pipeline Buben и подключённая на сервере модель.

### POST /api/chat/prepare
```json
{"generation_id":"UUID"}
```
Подготовить идентификатор генерации перед запросом.

### POST /api/chat/cancel
```json
{"generation_id":"UUID"}
```
Отменить текущую генерацию.

### POST /api/chat/feedback
```json
{
  "chat_id":"UUID",
  "message_id":456,
  "rating":"up",
  "reasons":[]
}
```
Оценка ответа: `up` или `down`.

## Ошибки

Клиент обязан обрабатывать HTTP-статусы и JSON-флаги:
- 400 — некорректный запрос.
- 401 — сессия отсутствует или недействительна; повторить авторизацию.
- 403 — региональное/возрастное ограничение или закрытая модель; показать `error`.
- 404 — чат или сообщение не найдено.
- 409 — конфликт состояния или отменённая генерация.
- 429 — лимит/временная нагрузка; проверить `temporary_unavailable`, `retry_after_seconds`, `limit_reached`.
- 502/503 — генератор или сервис временно недоступен.
- 500 — внутренняя ошибка сервера.

Пример временной нагрузки:
```json
{
  "error":"Сейчас высокая нагрузка на модель. Подождите немного и отправьте запрос ещё раз.",
  "temporary_unavailable":true,
  "retry_after_seconds":20
}
```

## Требования к Swift-клиенту

1. Использовать HTTPS и URLSession.
2. Для гостевого режима сохранять HttpOnly cookie через системное cookie storage; не извлекать и не подменять её вручную.
3. Для Telegram-входа дождаться серверного OIDC exchange endpoint. Пока он не реализован, не имитировать авторизацию и не считать локальный Telegram ID доверенным.
4. Хранить только пользовательскую сессию в Keychain после появления Bearer session API. Не хранить секреты backend/LLM.
5. После входа вызвать `GET /api/me`, затем `GET /api/chats`.
6. Создавать чат через `POST /api/chats`; отправлять сообщения только через `POST /api/chat`; перечитывать историю через `GET /api/chats/{id}`.
7. Сохранять один `client_request_id` на одну логическую отправку и использовать его же при сетевом retry.
8. Не менять имена моделей и не создавать параллельные таблицы/историю в Supabase или локальной БД. PostgreSQL Buben остаётся источником истины.
9. Не считать API готовым к production native Telegram login, пока не реализован и не проверен серверный OIDC token exchange.

## Пример последовательности

1. `POST /api/auth` с `{}` для гостевой сессии.
2. `GET /api/me`.
3. `POST /api/chats` с `{"model":"base"}`.
4. `POST /api/chat` с ID чата и сообщением.
5. `GET /api/chats/{id}` для восстановления полной переписки.

Этот контракт основан на существующих маршрутах `src/group_intelligence/bot/webapp.py`. Если backend меняет контракт, обновлять этот документ вместе с кодом.
