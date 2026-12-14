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
