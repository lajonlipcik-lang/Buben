# Buben — импорт и анализ истории Telegram-групп

Статус: Telegram runtime подключён к PostgreSQL; последняя полная проверка CI прошла. Перед эксплуатацией остаётся проверить бота в реальной группе и на Railway.

```
src/group_intelligence/
  ids.py             детерминированные ID
  models/            Message, Participant, Group, RawRecord и вложенные типы
  interfaces/        MessageRepository (для движка), запись и контракты импорта
  memory.py          эталонный репозиторий в памяти
  postgres.py        PostgreSQL writer + аналитические операции чтения
  telegram_json.py   потоковый импорт Telegram Desktop JSON
  bot/               Telegram long-polling, ответы, команды и live-ingestion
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
Модуль подключён к команде `/analyze` и детерминированным ответам бота.


## PostgreSQL

Установка и применение миграций описаны в
[docs/telegram-json-import.md](docs/telegram-json-import.md).
Кратко:

    pip install -e ".[postgres]"
    export DATABASE_URL="postgresql://USER:PASSWORD@HOST:5432/DB"
    python -m group_intelligence.postgres --migrate

Запуск бота: `python -m group_intelligence.bot`. Настройка Railway, подключение
группы, импорт архива и команды описаны в [docs/bot-deployment.md](docs/bot-deployment.md).
Перед запуском нужны только `BOT_TOKEN` и `DATABASE_URL`. Бубен принимает
любые группы; список разрешённых chat ID не требуется. В личке `/start`
показывает кнопку добавления бота в группу.


## Управление ролями в группе

Роли можно назначать обычными сообщениями в ответ на сообщение участника:
- «Повысить до 3», «назначь 2 уровень», «понизить до 1» — назначить соответствующий уровень.
- «Сними роль» — удалить назначенную роль.
- «Кто админ?» — показать участников по разделам.

Иерархия: ⭐⭐⭐⭐⭐ Создатель (уровень 5, определяется Telegram), ⭐⭐⭐⭐ Старший админ (4), ⭐⭐⭐ Младший админ (3), ⭐⭐ Старший модератор (2), ⭐ Младший модератор (1). Уровень 5 нельзя назначить вручную.
