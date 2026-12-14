# Импорт истории Telegram JSON

Бубен принимает **Telegram Desktop → Export chat history → Machine-readable JSON**.
HTML и Mini App для этого не требуются.

## Текущее состояние

- JSON парсер читает верхнеуровневый массив `messages` по одной записи через
  буфер, не загружая весь архив в оперативную память.
- Для каждой записи сохраняется канонический исходный JSON в `RawRecord`.
- Нормализуются ID сообщения и автора, дата, текстовые сущности, ответы,
  тип сообщения, медиа-метаданные, реакции и время редактирования.
- ID группы, участника, сообщения и импорта детерминированы.
- Повторный импорт того же файла не создаёт новых версий сообщений.
- Импортёр принимает общий интерфейс записи и выполняет весь импорт в одной
  транзакции, если репозиторий поддерживает `transaction()`.
- `InMemoryMessageRepository` остаётся эталонным хранилищем для тестов.
- `PostgresMessageRepository` записывает группы, импорты, участников, исходные
  записи, версии сообщений и журнал событий; реализует основные операции чтения
  истории и подтверждённое удаление сообщений.

## Пример вызова

```python
from group_intelligence.memory import InMemoryMessageRepository
from group_intelligence.telegram_json import TelegramJsonImporter

repository = InMemoryMessageRepository()
result = TelegramJsonImporter().import_file("result.json", repository)
print(result)
```

Это пример для локальных тестов: после завершения процесса память очищается.
Для постоянного хранения используйте PostgreSQL-адаптер ниже.

## PostgreSQL

Схема находится в `migrations/`: миграция 001 создаёт историю сообщений,
миграция 002 — постоянные настройки бота и отказы от хранения. Она описывает группы,
импорты, участников, исходные записи, версии сообщений, журнал изменений,
исправления идентичности, реакции и упоминания.

Реализован PostgreSQL-адаптер для записи и основных операций аналитического
чтения: выборки по времени и автору, контекст, цепочки явных ответов, версии,
конфликты, участники и журнал изменений. Ручные операции исправления личности
в PostgreSQL-адаптере пока не реализованы.

Telegram-бот уже использует этот адаптер для живых сообщений, поиска, статистики,
анализа и импорта архива. Настройки и глобальные отказы от хранения также
сохраняются в PostgreSQL.

Установить зависимость и применить миграции:

```bash
pip install -e ".[postgres]"
export DATABASE_URL="postgresql://USER:PASSWORD@HOST:5432/DB"
python -m group_intelligence.postgres --migrate
```

Использование импортёра:

```python
from group_intelligence.postgres import PostgresMessageRepository
from group_intelligence.telegram_json import TelegramJsonImporter

repository = PostgresMessageRepository()
result = TelegramJsonImporter().import_file("result.json", repository)
print(result)
```

Миграции входят в Python-пакет, выполняются один раз и проверяются по checksum.
Весь импорт архива атомарен: ошибка нормализации откатывает группу, импорт и
все уже записанные сообщения.

CI запускает интеграционные тесты на PostgreSQL 16, включая live-ingestion,
редактирование, перезапуск репозитория и удаление пользовательских данных
во всех группах. Инструкции запуска бота находятся в `docs/bot-deployment.md`.
