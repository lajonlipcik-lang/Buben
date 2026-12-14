"""Импорт официального JSON-экспорта Telegram Desktop (без HTML/UI)."""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .ids import make_group_id, make_import_id, make_message_id, make_participant_id, make_participant_id_from_name
from .interfaces.ingestion import StoredRecord
from .interfaces.writer import MessageWriter
from .memory import InMemoryMessageRepository
from .models import (
    ForwardInfo, Group, IdentitySource, ImportInfo, MediaAttachment, Message,
    MessageType, Participant, RawRecord, Reaction, SourceFormat,
)


_MEDIA_KEYS = {
    "photo": "photo", "file": "file", "video_file": "video_file",
    "voice_message": "voice_message", "audio_file": "audio_file",
    "sticker": "sticker", "video_message": "video_message",
    "animation": "animation", "round_video_message": "round_video_message",
}


def _timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("у сообщения отсутствует корректное поле date")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(
            part if isinstance(part, str)
            else str(part.get("text", "")) if isinstance(part, dict)
            else ""
            for part in value
        )
    return ""


def _peer_id(item: dict[str, Any]) -> str | None:
    value = item.get("from_id")
    if isinstance(value, str) and value:
        return value
    # Older exports may contain numeric from_id.
    if isinstance(value, int):
        return f"user{value}"
    return None


class TelegramJsonParser:
    """Читает структуру Telegram Desktop JSON и отдаёт отдельные RawRecord."""

    def load(self, path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        try:
            with path.open("r", encoding="utf-8-sig") as stream:
                data = json.load(stream)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"не удалось прочитать Telegram JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("корень Telegram JSON должен быть объектом")
        messages = data.get("messages")
        if not isinstance(messages, list):
            raise ValueError("в Telegram JSON отсутствует массив messages")
        return data, [item for item in messages if isinstance(item, dict)]

    def iter_records(self, path: Path):
        _, messages = self.load(path)
        for item in messages:
            yield RawRecord(
                SourceFormat.TELEGRAM_JSON,
                json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            )


class TelegramJsonNormalizer:
    """Детерминированно преобразует одну исходную запись в модель Message."""

    version = 1

    def normalize(self, group_id, stored: StoredRecord) -> Message:
        try:
            item = json.loads(stored.record.payload)
        except json.JSONDecodeError as exc:
            raise ValueError("повреждённая исходная запись JSON") from exc
        if not isinstance(item, dict):
            raise ValueError("запись сообщения должна быть объектом")

        message_id = item.get("id")
        if not isinstance(message_id, int) or isinstance(message_id, bool) or message_id == 0:
            raise ValueError("у сообщения отсутствует корректный числовой id")

        peer_id = _peer_id(item)
        author_name = item.get("from") if isinstance(item.get("from"), str) else None
        if peer_id:
            participant_id = make_participant_id(group_id, peer_id)
        elif author_name:
            participant_id = make_participant_id_from_name(group_id, author_name)
        else:
            participant_id = None

        text = _text(item.get("text"))
        media = []
        for key, kind in _MEDIA_KEYS.items():
            if key in item:
                raw = item[key]
                media.append(MediaAttachment(
                    kind=kind,
                    file_path=raw if isinstance(raw, str) else None,
                    file_name=Path(raw).name if isinstance(raw, str) else None,
                ))

        raw_reactions = item.get("reactions", [])
        reactions = []
        if isinstance(raw_reactions, list):
            for reaction in raw_reactions:
                if not isinstance(reaction, dict):
                    continue
                emoji = reaction.get("emoji") or reaction.get("custom_emoji_id")
                count = reaction.get("count", 0)
                if emoji is not None and isinstance(count, int) and count > 0:
                    reactions.append(Reaction(
                        str(emoji), count, "custom_emoji_id" in reaction
                    ))

        is_service = item.get("type") not in (None, "message")
        message_type = (
            MessageType.SERVICE if is_service else
            MessageType.MEDIA if media else
            MessageType.TEXT if text else
            MessageType.EMPTY
        )
        forwarded = None
        if item.get("forwarded_from"):
            forwarded = ForwardInfo(sender_name=str(item["forwarded_from"]))

        reply_to = item.get("reply_to_message_id")
        if not isinstance(reply_to, int):
            reply_to = None
        reply_chat = item.get("reply_to_chat_id")
        if not isinstance(reply_chat, int):
            reply_chat = None

        edited_at = _timestamp(item["edited"]) if item.get("edited") else None
        return Message(
            id=make_message_id(group_id, message_id),
            group_id=group_id,
            telegram_message_id=message_id,
            participant_id=participant_id,
            timestamp=_timestamp(item.get("date")),
            message_type=message_type,
            raw_data=stored.record,
            import_id=stored.import_id,
            source_order=stored.source_order,
            text=text,
            author_name=author_name,
            reply_to_telegram_message_id=reply_to,
            reply_to_telegram_chat_id=reply_chat,
            forwarded_from=forwarded,
            media_metadata=tuple(media),
            reactions=tuple(reactions),
            edited_at=edited_at,
            service_action=str(item.get("action")) if item.get("action") else None,
            normalizer_version=self.version,
        )


class TelegramJsonImporter:
    """Импортирует JSON в совместимый с MessageWriter репозиторий.

    Для первого этапа поддержан InMemoryMessageRepository; интерфейс записи
    оставлен общим, чтобы позже подключить PostgreSQL без смены нормализатора.
    """

    def __init__(self, parser: TelegramJsonParser | None = None,
                 normalizer: TelegramJsonNormalizer | None = None):
        self.parser = parser or TelegramJsonParser()
        self.normalizer = normalizer or TelegramJsonNormalizer()

    def import_file(self, path: str | Path, repository: InMemoryMessageRepository) -> dict[str, Any]:
        source = Path(path)
        data, items = self.parser.load(source)
        chat = data.get("chat") if isinstance(data.get("chat"), dict) else data
        chat_id = chat.get("id")
        title = chat.get("title") or chat.get("name") or "Telegram chat"
        if not isinstance(chat_id, int) or isinstance(chat_id, bool):
            raise ValueError("в экспорте отсутствует числовой id чата")
        group_id = make_group_id(chat_id)
        snapshot_at = datetime.fromtimestamp(source.stat().st_mtime, UTC)
        checksum = hashlib.sha256(source.read_bytes()).hexdigest()
        import_id = make_import_id(group_id, checksum)
        group = Group(group_id, chat_id, str(title))
        repository.save_group(group, observed_at=snapshot_at)
        repository.register_import(ImportInfo(
            import_id, group_id, SourceFormat.TELEGRAM_JSON, checksum, snapshot_at
        ))

        normalized = []
        participants: dict = {}
        for order, item in enumerate(items):
            raw = RawRecord(
                SourceFormat.TELEGRAM_JSON,
                json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            )
            message = self.normalizer.normalize(
                group_id, StoredRecord(raw, import_id, order)
            )
            normalized.append(message)
            if message.participant_id is not None:
                if item.get("from_id"):
                    peer_id = str(item["from_id"])
                    identity = IdentitySource.TELEGRAM_ID
                else:
                    peer_id = None
                    identity = IdentitySource.DISPLAY_NAME
                participants[message.participant_id] = Participant(
                    message.participant_id, group_id, message.author_name,
                    identity, peer_id,
                )

        for participant in participants.values():
            repository.save_participant(participant, import_id=import_id)
        for message in normalized:
            repository.save_message(message)

        return {
            "group_id": str(group_id),
            "import_id": str(import_id),
            "messages_seen": len(items),
            "messages_imported": len(normalized),
            "participants_seen": len(participants),
            "source_checksum": checksum,
            "snapshot_at": snapshot_at.isoformat(),
        }
