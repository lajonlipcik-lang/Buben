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
