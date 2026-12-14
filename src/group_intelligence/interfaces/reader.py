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
