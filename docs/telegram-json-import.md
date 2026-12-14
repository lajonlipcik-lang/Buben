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
- Сейчас импортёр принимает реализацию `MessageWriter`; проверенная реализация
  в репозитории — `InMemoryMessageRepository`. Это пока не постоянное хранилище.

## Пример вызова

```python
from group_intelligence.memory import InMemoryMessageRepository
from group_intelligence.telegram_json import TelegramJsonImporter

repository = InMemoryMessageRepository()
result = TelegramJsonImporter().import_file("result.json", repository)
print(result)
```

Это пример для локальных тестов: после завершения процесса память очищается.
Не использовать как production storage для Railway.

## PostgreSQL

Начальная схема находится в `migrations/001_initial.sql`. Она описывает группы,
импорты, участников, исходные записи, версии сообщений, журнал изменений,
исправления идентичности, реакции и упоминания.

**Схема ещё не подключена к рабочему репозиторию.** Прежде чем запускать бота на
Railway с постоянной историей, нужно реализовать PostgreSQL-адаптер
`MessageWriter` и `MessageRepository`, транзакционный импорт, миграционный
runner и интеграционные тесты на настоящем PostgreSQL. Не задавайте
`DATABASE_URL` в Railway, ожидая, что текущий бот уже начнёт использовать БД.
