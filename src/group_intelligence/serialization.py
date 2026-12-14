"""JSON-представление Message для движка в отдельном процессе."""
from dataclasses import asdict
from datetime import datetime
from typing import Any
from uuid import UUID

from .models import (ForwardInfo, MediaAttachment, Mention, MentionKind, Message,
                     MessageType, RawRecord, Reaction, SourceFormat)

_UUIDS = ("id", "group_id", "participant_id", "reply_to_message_id",
          "import_id")


def _time(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def message_to_dict(message: Message) -> dict[str, Any]:
    data = asdict(message)
    for key in _UUIDS:
        data[key] = None if data[key] is None else str(data[key])
    data["timestamp"] = message.timestamp.isoformat()
    data["edited_at"] = message.edited_at and message.edited_at.isoformat()
    forward = data["forwarded_from"]
    if forward and forward["original_timestamp"]:
        forward["original_timestamp"] = forward["original_timestamp"].isoformat()
    for key in ("mentions", "media_metadata", "reactions"):
        data[key] = list(data[key])
    return data


def message_from_dict(data: dict[str, Any]) -> Message:
    values = dict(data)
    for key in _UUIDS:
        values[key] = None if values[key] is None else UUID(values[key])
    values["timestamp"] = _time(values["timestamp"])
    values["edited_at"] = _time(values["edited_at"])
    values["message_type"] = MessageType(values["message_type"])
    raw = values["raw_data"]
    values["raw_data"] = RawRecord(SourceFormat(raw["source_format"]), raw["payload"])
    values["mentions"] = tuple(
        Mention(**{**m, "kind": MentionKind(m["kind"])}) for m in values["mentions"])
    values["media_metadata"] = tuple(MediaAttachment(**m) for m in values["media_metadata"])
    values["reactions"] = tuple(Reaction(**r) for r in values["reactions"])
    forward = values["forwarded_from"]
    if forward:
        values["forwarded_from"] = ForwardInfo(**{
            **forward, "original_timestamp": _time(forward["original_timestamp"])})
    return Message(**values)
