"""Импорт официального JSON-экспорта Telegram Desktop (без HTML/UI).

Массив messages читается по одной записи: весь архив не загружается в RAM.
Поддерживается стандартная структура Telegram Desktop, где метаданные чата
(id/name/type) идут перед массивом messages.
"""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Iterator

from .ids import (make_group_id, make_import_id, make_message_id, make_participant_id,
                  make_participant_id_from_name, telegram_desktop_chat_id)
from .interfaces.ingestion import StoredRecord
from .interfaces.writer import MessageWriter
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


class _JsonStream:
    """Минимальный буферизованный JSON-декодер для больших top-level массивов."""

    def __init__(self, stream):
        self.stream = stream
        self.buffer = ""
        self.position = 0
        self.eof = False
        self.decoder = json.JSONDecoder()

    def _fill(self) -> None:
        if self.position:
            self.buffer = self.buffer[self.position:]
            self.position = 0
        chunk = self.stream.read(65536)
        if chunk:
            self.buffer += chunk
        else:
            self.eof = True

    def _available(self) -> bool:
        if self.position >= len(self.buffer) and not self.eof:
            self._fill()
        return self.position < len(self.buffer)

    def peek(self) -> str:
        while self.position >= len(self.buffer) and not self.eof:
            self._fill()
        if self.position >= len(self.buffer):
            return ""
        return self.buffer[self.position]

    def skip_ws(self) -> None:
        while True:
            while self.position < len(self.buffer) and self.buffer[self.position].isspace():
                self.position += 1
            if self.position < len(self.buffer) or self.eof:
                return
            self._fill()

    def expect(self, char: str) -> None:
        self.skip_ws()
        if self.peek() != char:
            raise ValueError(f"ожидался символ {char!r} в Telegram JSON")
        self.position += 1

    def decode(self):
        while True:
            self.skip_ws()
            if not self._available():
                raise ValueError("неожиданный конец Telegram JSON")
            try:
                value, end = self.decoder.raw_decode(self.buffer, self.position)
                self.position = end
                return value
            except json.JSONDecodeError as exc:
                if self.eof:
                    raise ValueError(f"повреждённый Telegram JSON: {exc}") from exc
                self._fill()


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
    if isinstance(value, int) and not isinstance(value, bool):
        return f"user{value}"
    return None


class TelegramJsonParser:
    """Потоково читает сообщения Telegram Desktop JSON."""

    def iter_export(self, path: str | Path):
        source = Path(path)
        try:
            stream = source.open("r", encoding="utf-8-sig")
        except OSError as exc:
            raise ValueError(f"не удалось открыть Telegram JSON: {exc}") from exc

        with stream:
            reader = _JsonStream(stream)
            reader.expect("{")
            metadata: dict[str, Any] = {}
            found_messages = False
            reader.skip_ws()
            if reader.peek() == "}":
                raise ValueError("пустой объект не является Telegram экспортом")

            while True:
                key = reader.decode()
                if not isinstance(key, str):
                    raise ValueError("ключ верхнего уровня Telegram JSON должен быть строкой")
                reader.expect(":")
                if key != "messages":
                    metadata[key] = reader.decode()
                else:
                    reader.skip_ws()
                    if reader.peek() != "[":
                        raise ValueError("поле messages должно быть массивом")
                    reader.expect("[")
                    found_messages = True
                    # Telegram Desktop помещает id/name/type перед messages.
                    yield ("metadata", metadata)
                    order = 0
                    reader.skip_ws()
                    if reader.peek() != "]":
                        while True:
                            item = reader.decode()
                            if not isinstance(item, dict):
                                raise ValueError(f"messages[{order}] должен быть объектом")
                            raw = RawRecord(
                                SourceFormat.TELEGRAM_JSON,
                                json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                            )
                            yield ("message", (raw, order))
                            order += 1
                            reader.skip_ws()
                            if reader.peek() == "]":
                                break
                            reader.expect(",")
                    reader.expect("]")

                reader.skip_ws()
                if reader.peek() == "}":
                    reader.expect("}")
                    break
                reader.expect(",")

            if not found_messages:
                raise ValueError("в Telegram JSON отсутствует массив messages")

    def iter_records(self, path: Path) -> Iterator[RawRecord]:
        for kind, value in self.iter_export(path):
            if kind == "message":
                yield value[0]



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

        reactions = []
        raw_reactions = item.get("reactions", [])
        if isinstance(raw_reactions, list):
            for reaction in raw_reactions:
                if not isinstance(reaction, dict):
                    continue
                emoji = reaction.get("emoji") or reaction.get("custom_emoji_id")
                count = reaction.get("count", 0)
                if emoji is not None and isinstance(count, int) and count > 0:
                    reactions.append(Reaction(str(emoji), count, "custom_emoji_id" in reaction))

        is_service = item.get("type") not in (None, "message")
        message_type = (
            MessageType.SERVICE if is_service else
            MessageType.MEDIA if media else
            MessageType.TEXT if text else
            MessageType.EMPTY
        )
        forwarded = ForwardInfo(sender_name=str(item["forwarded_from"])) if item.get("forwarded_from") else None

        reply_to = item.get("reply_to_message_id")
        if not isinstance(reply_to, int) or isinstance(reply_to, bool):
            reply_to = None
        reply_chat = item.get("reply_to_chat_id")
        if not isinstance(reply_chat, int) or isinstance(reply_chat, bool):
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
    """Импортирует экспорт через MessageWriter; не держит весь архив в памяти."""

    def __init__(self, parser: TelegramJsonParser | None = None,
                 normalizer: TelegramJsonNormalizer | None = None):
        self.parser = parser or TelegramJsonParser()
        self.normalizer = normalizer or TelegramJsonNormalizer()

    def import_file(self, path: str | Path, repository: MessageWriter) -> dict[str, Any]:
        source = Path(path)
        checksum = hashlib.sha256()
        with source.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                checksum.update(chunk)
        source_checksum = checksum.hexdigest()
        snapshot_at = datetime.fromtimestamp(source.stat().st_mtime, UTC)

        events = iter(self.parser.iter_export(source))
        try:
            kind, metadata = next(events)
        except StopIteration as exc:
            raise ValueError("пустой Telegram JSON экспорт") from exc
        if kind != "metadata":
            raise ValueError("некорректный порядок полей Telegram JSON")
        chat = metadata.get("chat") if isinstance(metadata.get("chat"), dict) else metadata
        export_chat_id = chat.get("id")
        chat_type = chat.get("type") or metadata.get("type")
        title = chat.get("title") or chat.get("name") or "Telegram chat"
        chat_id = telegram_desktop_chat_id(chat_type, export_chat_id)

        transaction = repository.transaction() if callable(getattr(repository, "transaction", None)) else nullcontext()
        with transaction:
            group_id = make_group_id(chat_id)
            import_id = make_import_id(group_id, source_checksum)
            repository.save_group(Group(group_id, chat_id, str(title)), observed_at=snapshot_at)
            repository.register_import(ImportInfo(
                import_id, group_id, SourceFormat.TELEGRAM_JSON, source_checksum, snapshot_at
            ))
    
            message_count = 0
            participants: set = set()
            for kind, stored in events:
                if kind != "message":
                    continue
                raw_record, source_order = stored
                stored_record = StoredRecord(raw_record, import_id, source_order)
                message = self.normalizer.normalize(group_id, stored_record)
                if message.participant_id is not None and message.participant_id not in participants:
                    item = json.loads(raw_record.payload)
                    peer_id = _peer_id(item)
                    identity = IdentitySource.TELEGRAM_ID if peer_id else IdentitySource.DISPLAY_NAME
                    repository.save_participant(Participant(
                        message.participant_id, group_id, message.author_name, identity, peer_id
                    ), import_id=import_id)
                    participants.add(message.participant_id)
                repository.save_message(message)
                message_count += 1
    
            return {
                "group_id": str(group_id),
                "import_id": str(import_id),
                "messages_seen": message_count,
                "messages_imported": message_count,
                "participants_seen": len(participants),
                "source_checksum": source_checksum,
                "snapshot_at": snapshot_at.isoformat(),
            }


def main() -> None:
    """Import one Telegram Desktop JSON archive into DATABASE_URL."""
    import argparse
    from .postgres import PostgresMessageRepository

    parser = argparse.ArgumentParser(description="Buben Telegram Desktop JSON importer")
    parser.add_argument("archive", type=Path, help="path to result.json")
    args = parser.parse_args()
    repository = PostgresMessageRepository()
    result = TelegramJsonImporter().import_file(args.archive, repository)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
