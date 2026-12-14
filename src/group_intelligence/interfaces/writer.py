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
