# Group Intelligence — импорт и нормализация

Статус: **этап 1 из 5**, контракт 1.3-draft на проверке. Парсеров и БД ещё нет.

```
src/group_intelligence/
  ids.py             детерминированные ID
  models/            Message, Participant, Group, RawRecord и вложенные типы
  interfaces/        MessageRepository (для движка), запись и контракты импорта
  memory.py          эталонный репозиторий в памяти
  serialization.py   Message <-> JSON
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
