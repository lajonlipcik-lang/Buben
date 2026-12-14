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
