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
