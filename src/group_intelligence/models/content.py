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
