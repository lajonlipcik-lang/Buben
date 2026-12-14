# Контракт Group Intelligence 1.3-draft (на проверке)

Аналитика работает в том же процессе и зависит только от
`MessageRepository` и моделей, не от PostgreSQL. Реализация для разработки:
`memory.InMemoryMessageRepository`. Этот файл собирается из кода
(`scripts/make_docs.py`), править нужно шаблон.

## Семантика

### Чтение
- Порядок везде: `(timestamp, telegram_message_id)` по возрастанию.
- Пагинация по курсору. Фильтры при переходе между страницами не меняются.
- Период полуоткрытый `[start, end)`, время с часовым поясом.
- `get_message_context` возвращает соседей по времени, а не по диалогу.
- `get_reply_chain` идёт только вверх, по явным ответам. Потомков первого
  уровня даёт `iter_explicit_replies`.
- Отсутствующий или удалённый `message_id`: `get_message`, `get_message_context`
  и `get_reply_chain` возвращают None.

### Связи ответов
- `reply_to_*` — только явные Telegram reply. Предположения хранит движок у себя;
  методов записи связей в репозитории нет.
- `reply_to_message_id` вычисляется при чтении, когда цель есть в хранилище.
  Позднее появление цели не создаёт событие `updated` для ответа.
- Цель может быть удалена: ID заполнен, а `get_message` вернёт None.

### Версии (`message_versions`)
- Исходные записи и версии не изменяются и не удаляются.
- Изменением не считаются различия в `author_name`, имени в пересылке и путях
  к файлам. Такая запись сохраняется без события `message.updated`.
- Для каждой исходной записи берётся трактовка самого нового нормализатора.
- Среди записей выигрывает большее по порядку: `edited_at` (нет — самое раннее),
  формат (JSON выше HTML), самый поздний `snapshot_at`.
- При равенстве всех трёх выигрывает больший SHA-256 исходной записи. Выбор
  детерминирован, но не означает, что эта запись вернее.
- От порядка загрузки не зависят действующее содержимое и набор конфликтов.
  Зависят `version_number`, `recorded_at`, а также `import_id` и `source_order`
  (они берутся из импорта, первым создавшего версию).
- Действующая версия не обязательно последняя по номеру: смотрите `is_current`.

### Конфликты
- Конфликт: разное содержимое при равных `edited_at`, формате и `snapshot_at`.
- Фиксируется всегда: `SaveOutcome.CONFLICT`, событие `message.conflict`,
  `get_conflicts`. `is_active=False`: есть данные с более высоким приоритетом.
- `get_conflicts` отдаёт текущее состояние. Если новый нормализатор сделал
  трактовки одинаковыми, конфликт исчезает, а событие остаётся в журнале.

### Группы и участники
- Имя и название берутся из самого позднего экспорта; при равной дате выбирается
  большее по строковому сравнению.
- Переименование участника с Telegram ID даёт `participant.updated`. Сообщения
  переобрабатывать не нужно: их `author_name` остаётся именем на момент экспорта,
  актуальное имя берётся через `get_participant`.
- Участник без Telegram ID (HTML) определяется по имени, поэтому новое имя
  создаёт нового участника. Исправляется объединением.
- `link_identity` и `merge_participants` не меняют хранимые сообщения:
  `participant_id` подменяется при чтении.
- `unmerge_participant` снимает только прямую связь указанного участника. При
  цепочке A→B→C отмена B оставляет A объединённым с B. Если A уже был объединён,
  повторное `merge_participants(A, X)` переносит всю действующую группу (B) в X.
- `reassign_message` имеет приоритет над автором из любых следующих импортов.

### Изменения (`message_changes`, восьмая таблица)
| Событие | `participant_id` | `related_participant_id` |
|---|---|---|
| `message.created`, `updated`, `deleted`, `conflict` | — | — |
| `message.reassigned` | новый автор | прежний автор |
| `participant.created`, `updated` | участник | — |
| `participant.identity_changed`, `merged` | кого заменили | на кого |
| `participant.unmerged` | кого отделили | от кого |

- После `participant.unmerged` движок заново читает сообщения обоих участников.

- Для `message.*` заполнены `message_id` и `version_number`.
- Объединение даёт одно событие, а не по событию на каждое сообщение: движок
  перепривязывает свои данные с `participant_id` на `related_participant_id`.
- Позиции идут внутри группы как 1, 2, 3 без пропусков. `after_position` больше
  последней позиции вызывает `ValueError`.
- `deleted` создаётся лишь через `mark_deleted`. Отсутствие в экспорте и пропуск
  ID удалением не считаются. Для удалённых сообщений новые события не создаются.
- Событие не содержит текста: читайте данные через репозиторий.

Начальная загрузка без потери изменений:

```python
position = repo.get_latest_position(group_id)   # 1. запомнить позицию
for message in repo.iter_messages(group_id):    # 2. прочитать всё
    index(message)
while True:                                     # 3. догнать изменения
    batch = repo.get_changes(group_id, after_position=position)
    for event in batch.events:
        apply(event)                            # должно быть идемпотентным
    position = batch.next_position              # сохранять после обработки
    if not batch.has_more:
        break
```

Курсор чтения не заменяет журнал: импорт может добавить сообщения «в прошлое».

Требования к PostgreSQL (этап 4):

- Номер события берётся из счётчика в строке группы (`SELECT ... FOR UPDATE`) в
  той же транзакции, что и изменение. Обычная sequence не подходит: даёт пропуски
  и позволяет поздней позиции стать видимой раньше ранней.
- Для конфликтов нужно хранить все `snapshot_at`, в которых встречалась версия
  (поле в `message_versions`).
- `identity_corrections` (девятая таблица): журнал объединений, отмен, привязок
  и исправлений авторов, только на добавление. Действующее состояние получается
  применением записей по порядку `number`.

## Сигнатуры
```python
"""Интерфейс аналитического движка. Не зависит от способа хранения."""
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable
from uuid import UUID

from ..models import (ChangeEvent, IdentityCorrection, Message, MessageVersion, Participant,
                      VersionConflict)
from .reader import MessageCursor, MessageReader

DEFAULT_LIMIT = 100
MAX_LIMIT = 1000


@dataclass(frozen=True, slots=True)
class MessagePage:
    items: tuple[Message, ...]
    next_cursor: MessageCursor | None  # None: страниц больше нет


@dataclass(frozen=True, slots=True)
class MessageContext:
    before: tuple[Message, ...]  # по возрастанию времени
    target: Message
    after: tuple[Message, ...]


class ChainEnd(StrEnum):
    ROOT = "root"                      # дошли до начала цепочки
    TARGET_UNAVAILABLE = "unavailable" # родитель вне архива, удалён, в другом чате
    DEPTH_LIMIT = "depth_limit"
    CYCLE = "cycle"                    # повреждённые данные


@dataclass(frozen=True, slots=True)
class ReplyChain:
    messages: tuple[Message, ...]  # от самого раннего предка к запрошенному
    end: ChainEnd


@dataclass(frozen=True, slots=True)
class ChangeBatch:
    events: tuple[ChangeEvent, ...]
    next_position: int  # передать в следующий вызов
    has_more: bool


@runtime_checkable
class MessageRepository(MessageReader, Protocol):
    """Удалённые сообщения не возвращаются никем, кроме get_message_versions.

    participant_id в сообщениях всегда действующий: с учётом объединений и
    исправлений. get_message_versions отдаёт исходные значения.

    Периоды полуоткрытые: start <= timestamp < end. 1 <= limit <= MAX_LIMIT.
    """

    def get_participant(self, participant_id: UUID) -> Participant | None:
        """Для объединённого участника возвращает того, в кого он объединён."""
        ...

    def find_participant_by_telegram_id(
        self, group_id: UUID, telegram_peer_id: str,
    ) -> Participant | None:
        """telegram_peer_id как в экспорте: 'user123', 'channel456'."""
        ...

    def get_corrections(self, group_id: UUID) -> tuple[IdentityCorrection, ...]:
        """Все ручные исправления по порядку."""
        ...

    def get_conflicts(self, group_id: UUID, *,
                      active_only: bool = True) -> tuple[VersionConflict, ...]: ...

    def get_messages(
        self, group_id: UUID, *, author_id: UUID | None = None,
        start: datetime | None = None, end: datetime | None = None,
        after: MessageCursor | None = None, limit: int = DEFAULT_LIMIT,
    ) -> MessagePage: ...

    def get_messages_by_author(
        self, group_id: UUID, participant_id: UUID, *,
        start: datetime | None = None, end: datetime | None = None,
        after: MessageCursor | None = None, limit: int = DEFAULT_LIMIT,
    ) -> MessagePage: ...

    def get_messages_by_period(
        self, group_id: UUID, start: datetime, end: datetime, *,
        author_id: UUID | None = None,
        after: MessageCursor | None = None, limit: int = DEFAULT_LIMIT,
    ) -> MessagePage: ...

    def iter_messages(
        self, group_id: UUID, *, author_id: UUID | None = None,
        start: datetime | None = None, end: datetime | None = None,
        after: MessageCursor | None = None, batch_size: int = MAX_LIMIT,
    ) -> Iterator[Message]: ...

    def get_message_context(
        self, message_id: UUID, before: int = 10, after: int = 10,
    ) -> MessageContext | None:
        """Соседи по хронологии группы (не по диалогу). 0 <= before, after <= MAX_LIMIT."""
        ...

    def get_reply_chain(self, message_id: UUID, *,
                        max_depth: int = 100) -> ReplyChain | None:
        """Только явные reply вверх по предкам. max_depth: длина цепочки, >= 1."""
        ...

    def get_message_versions(self, message_id: UUID) -> tuple[MessageVersion, ...]: ...

    def get_changes(self, group_id: UUID, *, after_position: int = 0,
                    limit: int = DEFAULT_LIMIT) -> ChangeBatch: ...

    def get_latest_position(self, group_id: UUID) -> int: ...
```

Базовый интерфейс:

```python
"""Граница для аналитического движка: только чтение."""
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable
from uuid import UUID

from ..models import Group, Message, Participant


@dataclass(frozen=True, slots=True)
class MessageCursor:
    """Позиция в хронологии для продолжения чтения."""
    timestamp: datetime
    telegram_message_id: int

    @classmethod
    def of(cls, message: Message) -> "MessageCursor":
        return cls(*message.sort_key)


@runtime_checkable
class MessageReader(Protocol):
    def get_group(self, group_id: UUID) -> Group | None: ...

    def iter_participants(self, group_id: UUID) -> Iterator[Participant]: ...

    def get_message(self, message_id: UUID) -> Message | None: ...

    def iter_messages(self, group_id: UUID, *,
                      after: MessageCursor | None = None) -> Iterator[Message]:
        """По возрастанию (timestamp, telegram_message_id), строго после after."""
        ...

    def iter_explicit_replies(self, message_id: UUID) -> Iterator[Message]:
        """Сообщения, явно отвечающие на message_id, в хронологии."""
        ...
```

Только для импортёра:

```python
"""Запись: импортёр и исправления. Аналитике не нужна.

Порядок импорта: save_group, register_import, save_participant, save_message.
"""
from datetime import datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable
from uuid import UUID

from ..models import Group, ImportInfo, Message, Participant


class SaveOutcome(StrEnum):
    CREATED = "created"
    UPDATED = "updated"      # изменилось действующее значение
    UNCHANGED = "unchanged"  # действующее значение прежнее
    HISTORY = "history"      # более старые или менее полные данные
    CONFLICT = "conflict"    # появился новый конфликт равного приоритета


@runtime_checkable
class MessageWriter(Protocol):
    def save_group(self, group: Group, *, observed_at: datetime) -> SaveOutcome:
        """Название берётся из самого позднего observed_at."""
        ...

    def register_import(self, info: ImportInfo) -> None:
        """Повтор с теми же данными допустим, с другими вызывает ValueError."""
        ...

    def save_participant(self, participant: Participant, *,
                         import_id: UUID) -> SaveOutcome:
        """Создаёт или обновляет. Старый экспорт не откатывает имя."""
        ...

    def save_message(self, message: Message) -> SaveOutcome:
        """participant_id, если задан, должен быть уже сохранён."""
        ...

    def mark_deleted(self, message_id: UUID, *, known_at: datetime,
                     evidence: str) -> bool:
        """Только при известном факте удаления. False, если уже отмечено."""
        ...


@runtime_checkable
class IdentityCorrector(Protocol):
    """Ручные исправления. Исходные данные и версии не меняются."""

    def link_identity(self, participant_id: UUID, telegram_peer_id: str, *,
                      reason: str) -> UUID:
        """Привязать участника без Telegram ID к Telegram ID.

        Возвращает ID действующего участника.
        """
        ...

    def merge_participants(self, source_id: UUID, target_id: UUID, *,
                           reason: str) -> None: ...

    def unmerge_participant(self, source_id: UUID, *, reason: str) -> None:
        """Отменить объединение или привязку source_id.

        ValueError, если source_id не объединён.
        """
        ...

    def reassign_message(self, message_id: UUID, participant_id: UUID | None, *,
                         reason: str) -> bool:
        """Исправить автора. Действует и после повторных импортов."""
        ...
```

## Модели
```python
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from ..ids import make_message_id
from .content import ForwardInfo, MediaAttachment, Mention, MessageType, Reaction
from .raw import RawRecord


@dataclass(frozen=True, slots=True, kw_only=True)
class Message:
    """Нормализованное сообщение. Неизменяемое.

    reply_to_* содержат только ЯВНЫЕ связи из экспорта. Предположения о
    связях сюда не записываются.
    """
    id: UUID
    group_id: UUID
    telegram_message_id: int  # в мигрировавших чатах бывает отрицательным
    participant_id: UUID | None
    timestamp: datetime
    message_type: MessageType
    raw_data: RawRecord
    import_id: UUID
    source_order: int  # позиция записи в файле импорта, с нуля
    text: str = field(default="", repr=False)
    author_name: str | None = field(default=None, repr=False)
    reply_to_message_id: UUID | None = None
    reply_to_telegram_message_id: int | None = None
    reply_to_telegram_chat_id: int | None = None  # ответ в другой чат
    mentions: tuple[Mention, ...] = ()
    forwarded_from: ForwardInfo | None = None
    media_metadata: tuple[MediaAttachment, ...] = ()
    reactions: tuple[Reaction, ...] = ()
    edited_at: datetime | None = None
    service_action: str | None = None
    normalizer_version: int = 1

    def __post_init__(self) -> None:
        for name in ("mentions", "media_metadata", "reactions"):
            if not isinstance(getattr(self, name), tuple):
                raise TypeError(f"{name} должен быть tuple")
        if self.source_order < 0:
            raise ValueError("source_order не может быть отрицательным")
        times = [self.timestamp, self.edited_at]
        if self.forwarded_from:
            times.append(self.forwarded_from.original_timestamp)
        if any(t is not None and t.utcoffset() is None for t in times):
            raise ValueError("время должно содержать часовой пояс")
        if self.telegram_message_id == 0:
            raise ValueError("telegram_message_id не может быть 0")
        if self.id != make_message_id(self.group_id, self.telegram_message_id):
            raise ValueError("id не соответствует group_id и telegram_message_id")
        if self.reply_to_message_id is not None:
            target = self.reply_to_telegram_message_id
            if (target is None
                    or self.reply_to_telegram_chat_id is not None
                    or self.reply_to_message_id != make_message_id(self.group_id, target)):
                raise ValueError("несогласованная reply-связь")

    @property
    def sort_key(self) -> tuple[datetime, int]:
        return (self.timestamp, self.telegram_message_id)
```

```python
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum


class MessageType(StrEnum):
    TEXT = "text"
    MEDIA = "media"      # есть вложение (подпись, если есть, лежит в text)
    SERVICE = "service"  # системное событие
    EMPTY = "empty"      # нет ни текста, ни вложений
    OTHER = "other"      # опрос, контакт, геопозиция и т. п.


class MentionKind(StrEnum):
    USERNAME = "username"    # @username
    TEXT_LINK = "text_link"  # упоминание по имени с ID пользователя


@dataclass(frozen=True, slots=True)
class Mention:
    kind: MentionKind
    text: str = field(repr=False)
    telegram_user_id: int | None = None


@dataclass(frozen=True, slots=True)
class ForwardInfo:
    sender_name: str | None = field(default=None, repr=False)
    telegram_peer_id: str | None = None
    original_timestamp: datetime | None = None


@dataclass(frozen=True, slots=True)
class MediaAttachment:
    kind: str                     # photo, video_file, voice_message, sticker...
    file_path: str | None = field(default=None, repr=False)
    file_name: str | None = field(default=None, repr=False)
    mime_type: str | None = None
    size_bytes: int | None = None
    width: int | None = None
    height: int | None = None
    duration_seconds: int | None = None


@dataclass(frozen=True, slots=True)
class Reaction:
    value: str   # эмодзи или ID кастомного эмодзи
    count: int
    is_custom: bool = False

    def __post_init__(self) -> None:
        if self.count < 1:
            raise ValueError("count реакции должен быть положительным")
```

```python
from dataclasses import dataclass, field
from enum import StrEnum
from uuid import UUID

from ..ids import make_participant_id, make_participant_id_from_name


@dataclass(frozen=True, slots=True)
class Group:
    id: UUID
    telegram_chat_id: int
    title: str = field(repr=False)


class IdentitySource(StrEnum):
    TELEGRAM_ID = "telegram_id"   # надёжно
    DISPLAY_NAME = "display_name" # ненадёжно: тёзки и переименования


@dataclass(frozen=True, slots=True)
class Participant:
    id: UUID
    group_id: UUID
    display_name: str | None = field(repr=False)
    identity_source: IdentitySource
    telegram_peer_id: str | None = None

    def __post_init__(self) -> None:
        by_id = self.identity_source is IdentitySource.TELEGRAM_ID
        if by_id != (self.telegram_peer_id is not None):
            raise ValueError("telegram_peer_id не согласуется с identity_source")
        if by_id:
            expected = make_participant_id(self.group_id, self.telegram_peer_id)
        elif self.display_name:
            expected = make_participant_id_from_name(self.group_id, self.display_name)
        else:
            raise ValueError("без Telegram ID нужно имя")
        if self.id != expected:
            raise ValueError("id участника не соответствует его идентичности")
```

```python
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from .message import Message
from .raw import SourceFormat


@dataclass(frozen=True, slots=True)
class ImportInfo:
    id: UUID
    group_id: UUID
    source_format: SourceFormat
    source_checksum: str
    snapshot_at: datetime  # когда был сделан экспорт

    def __post_init__(self) -> None:
        if self.snapshot_at.utcoffset() is None:
            raise ValueError("snapshot_at должен содержать часовой пояс")


@dataclass(frozen=True, slots=True)
class MessageVersion:
    version_number: int  # с 1, в порядке записи (не в порядке редактирования)
    message: Message = field(repr=False)
    recorded_at: datetime
    is_current: bool


class ChangeType(StrEnum):
    MESSAGE_CREATED = "message.created"
    MESSAGE_UPDATED = "message.updated"
    MESSAGE_DELETED = "message.deleted"
    MESSAGE_REASSIGNED = "message.reassigned"  # сменился автор сообщения
    MESSAGE_CONFLICT = "message.conflict"      # разные данные с равным приоритетом
    PARTICIPANT_CREATED = "participant.created"
    PARTICIPANT_UPDATED = "participant.updated"  # переименование
    PARTICIPANT_IDENTITY_CHANGED = "participant.identity_changed"
    PARTICIPANT_MERGED = "participant.merged"
    PARTICIPANT_UNMERGED = "participant.unmerged"


@dataclass(frozen=True, slots=True, kw_only=True)
class ChangeEvent:
    position: int  # 1, 2, 3... внутри группы, без пропусков
    type: ChangeType
    group_id: UUID
    recorded_at: datetime
    message_id: UUID | None = None
    version_number: int | None = None
    participant_id: UUID | None = None          # затронутый / новый автор
    related_participant_id: UUID | None = None  # цель объединения / прежний автор


@dataclass(frozen=True, slots=True)
class VersionConflict:
    """Разные данные при равных edited_at, формате и snapshot_at."""
    message_id: UUID
    source_format: SourceFormat
    snapshot_at: datetime
    edited_at: datetime | None
    version_numbers: tuple[int, ...]
    is_active: bool  # True: приоритет конфликта высший, выбор сделан по хешу


class CorrectionType(StrEnum):
    LINK_IDENTITY = "link_identity"
    MERGE = "merge"
    UNMERGE = "unmerge"
    REASSIGN_MESSAGE = "reassign_message"


@dataclass(frozen=True, slots=True, kw_only=True)
class IdentityCorrection:
    """Строка identity_corrections. Только добавляется, не меняется."""
    number: int  # 1, 2, 3... внутри группы
    type: CorrectionType
    group_id: UUID
    reason: str = field(repr=False)
    recorded_at: datetime
    participant_id: UUID | None = None          # кого заменили / новый автор
    related_participant_id: UUID | None = None  # на кого / прежний автор
    message_id: UUID | None = None
```

## Примеры (вымышленные данные)

Сообщение:

```json
{
  "id": "9c91f52b-f321-5851-a51c-7176f4f97cb3",
  "group_id": "c3eec543-69f5-50ef-be49-47f7ef4e6613",
  "telegram_message_id": 2,
  "participant_id": "91fb5218-fb9b-5845-951b-5c1152edc352",
  "timestamp": "2026-01-15T12:01:00+00:00",
  "message_type": "media",
  "raw_data": {
    "source_format": "telegram_json",
    "payload": "{\"id\": 2, \"reply_to_message_id\": 1, \"width\": 800, \"height\": 600}"
  },
  "import_id": "11d759ed-c5fa-57c2-8b02-22d484244f1a",
  "source_order": 1,
  "text": "",
  "author_name": "Борис",
  "reply_to_message_id": "dd620aff-be0c-523a-acbe-f51d00b5e4a8",
  "reply_to_telegram_message_id": 1,
  "reply_to_telegram_chat_id": null,
  "mentions": [],
  "forwarded_from": null,
  "media_metadata": [
    {
      "kind": "photo",
      "file_path": null,
      "file_name": null,
      "mime_type": null,
      "size_bytes": null,
      "width": 800,
      "height": 600,
      "duration_seconds": null
    }
  ],
  "reactions": [],
  "edited_at": null,
  "service_action": null,
  "normalizer_version": 1
}
```

Страница `get_messages(group_id, limit=1)`:

```json
{
  "items": [
    "dd620aff-be0c-523a-acbe-f51d00b5e4a8"
  ],
  "next_cursor": {
    "timestamp": "2026-01-15T12:00:00+00:00",
    "telegram_message_id": 1
  }
}
```

Цепочка ответов (в примере только ID):

```json
{
  "messages": [
    "dd620aff-be0c-523a-acbe-f51d00b5e4a8",
    "9c91f52b-f321-5851-a51c-7176f4f97cb3"
  ],
  "end": "root"
}
```

Событие:

```json
{
  "position": 6,
  "type": "message.reassigned",
  "group_id": "c3eec543-69f5-50ef-be49-47f7ef4e6613",
  "recorded_at": "2026-01-15T12:30:00+00:00",
  "message_id": "dd620aff-be0c-523a-acbe-f51d00b5e4a8",
  "version_number": 1,
  "participant_id": "91fb5218-fb9b-5845-951b-5c1152edc352",
  "related_participant_id": "200d5ec2-c86a-5dc9-be6d-4f5875957262"
}
```

## Ограничения
- Без Telegram ID тёзки неразличимы; участники из HTML и JSON не сопоставляются.
- Для HTML `telegram_chat_id` задаётся вручную.
- Реализация в памяти не рассчитана на большие архивы.

## Бот Telegram и Railway (план, не реализовано)
- Бот не получает историю чата: прошлое по-прежнему импортируется из экспорта.
- Бот видит все обычные сообщения, только если выключен privacy mode (после
  этого бота нужно добавить заново) или он админ. Сообщения других ботов не видны.
- Правки приходят обновлениями, удаления не приходят.
- Нужен третий источник `telegram_bot_api` и правило его приоритета.
- ID чата в Bot API и в экспорте записываются по-разному (у супергрупп префикс
  `-100`), поэтому нужна нормализация до вычисления `group_id`.
- Склеивать сообщения бота и экспорта по ID надёжно можно только в супергруппе:
  в обычной группе нумерация у каждого аккаунта своя.
- Токен и доступ к БД только через переменные окружения.

## Проверить второму разработчику
1. Нужны ли события при смене названия группы? Сейчас их нет.
2. Что должен делать бот: отвечать по команде, при упоминании или сам?
