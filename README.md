# Buben — импорт и анализ истории Telegram-групп

Статус: JSON-импортёр и базовый PostgreSQL-адаптер реализованы в ветке разработки; Telegram runtime ещё не переключён на постоянное хранилище.

```
src/group_intelligence/
  ids.py             детерминированные ID
  models/            Message, Participant, Group, RawRecord и вложенные типы
  interfaces/        MessageRepository (для движка), запись и контракты импорта
  memory.py          эталонный репозиторий в памяти
  postgres.py        PostgreSQL writer + основные операции чтения
  telegram_json.py   потоковый импорт Telegram Desktop JSON
  serialization.py   Message <-> JSON
migrations/           SQL-схема (копия включена в пакет)
docs/                контракт и примеры объектов
tests/
```

Тесты (Python 3.12+, без внешних зависимостей):

    PYTHONPATH=src python3 -m unittest -v

Примеры (все данные вымышленные):

    PYTHONPATH=src python3 -m scripts.make_examples

Пересобрать контракт:

    PYTHONPATH=src python3 -m scripts.make_docs


## Аналитика переписки

Первый детерминированный аналитический модуль: хронология, окна активности,
лексические группы, повторяющиеся выражения, статистика участников, явные ответы
и полученные реакции. Использование и ограничения описаны в [docs/analysis.md](docs/analysis.md).
Модуль не использует нейросети и пока не подключён к Telegram-ответам.


## PostgreSQL

Установка и применение миграций описаны в
[docs/telegram-json-import.md](docs/telegram-json-import.md).
Кратко:

    pip install -e ".[postgres]"
    export DATABASE_URL="postgresql://USER:PASSWORD@HOST:5432/DB"
    python -m group_intelligence.postgres --migrate

Полный Telegram-бот пока не подключён к PostgreSQL; текущая работа добавляет
надёжное хранилище и импортёр, но не объявляет production runtime готовым.
