"""Persist live Telegram updates in the same message model as imported archives."""
from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from contextlib import nullcontext
from uuid import UUID

from ..ids import make_group_id, make_import_id, make_message_id, make_participant_id
from ..models import (
    Group, IdentitySource, ImportInfo, MediaAttachment, Message, MessageType,
    Participant, RawRecord, SourceFormat,
)


_MEDIA = ("photo", "video", "video_note", "voice", "audio", "document", "sticker", "animation")
_SERVICE_KEYS = (
    "new_chat_members", "left_chat_member", "new_chat_title", "new_chat_photo",
    "delete_chat_photo", "group_chat_created", "supergroup_chat_created",
    "channel_chat_created", "migrate_to_chat_id", "migrate_from_chat_id",
    "pinned_message", "forum_topic_created", "forum_topic_edited",
    "forum_topic_closed", "forum_topic_reopened", "video_chat_scheduled",
    "video_chat_started", "video_chat_ended", "video_chat_participants_invited",
)


class TelegramLiveHistory:
    """Convert Bot API messages into canonical Buben records and persist them."""

    def __init__(self, repository):
        self.repository = repository

    def store(self, message: dict) -> Message:
        chat = message["chat"]
        chat_id = int(chat["id"])
        group_id = make_group_id(chat_id)
        timestamp = datetime.fromtimestamp(int(message["date"]), UTC)
        edited_value = message.get("edit_date")
        edited_at = datetime.fromtimestamp(int(edited_value), UTC) if edited_value else None

        user = message.get("from") or {}
        sender_chat = message.get("sender_chat") or {}
        if user.get("id") is not None:
            peer_id = f"user{int(user['id'])}"
            display_name = " ".join(filter(None, (user.get("first_name"), user.get("last_name"))))
            identity_source = IdentitySource.TELEGRAM_ID
        elif sender_chat.get("id") is not None:
            peer_id = f"channel{int(sender_chat['id'])}"
            display_name = sender_chat.get("title") or sender_chat.get("username") or "Анонимный отправитель"
            identity_source = IdentitySource.TELEGRAM_ID
        else:
            peer_id = None
            display_name = None
            identity_source = None
        participant_id = make_participant_id(group_id, peer_id) if peer_id else None

        text = message.get("text") or message.get("caption") or ""
        reply = message.get("reply_to_message") or {}
        reply_id = reply.get("message_id")
        attachments = tuple(
            MediaAttachment(kind=kind)
            for kind in _MEDIA
            if message.get(kind) is not None
        )
        service_action = next((key for key in _SERVICE_KEYS if key in message), None)
        message_type = (
            MessageType.SERVICE if service_action else
            MessageType.MEDIA if attachments else
            MessageType.TEXT if text else
            MessageType.EMPTY
        )
        exported = {
            "id": int(message["message_id"]),
            "type": "message",
            "date": timestamp.isoformat().replace("+00:00", "Z"),
            "from": display_name,
            "from_id": peer_id,
            "text": text,
            "reply_to_message_id": reply_id,
        }
        if service_action:
            exported["action"] = service_action
        if edited_at:
            exported["edited"] = edited_at.isoformat().replace("+00:00", "Z")
        for kind in _MEDIA:
            if message.get(kind) is not None:
                exported[kind] = {"type": kind}
        payload = json.dumps(exported, ensure_ascii=False, separators=(",", ":"))
        checksum = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        import_id = make_import_id(group_id, checksum)
        title = (chat.get("title") or chat.get("username") or
                 " ".join(filter(None, (chat.get("first_name"), chat.get("last_name")))) or
                 str(chat_id))
        raw = RawRecord(SourceFormat.TELEGRAM_JSON, payload)
        normalized = Message(
            id=make_message_id(group_id, int(message["message_id"])),
            group_id=group_id,
            telegram_message_id=int(message["message_id"]),
            participant_id=participant_id,
            timestamp=timestamp,
            message_type=message_type,
            raw_data=raw,
            import_id=import_id,
            source_order=0,
            text=text,
            author_name=display_name,
            reply_to_telegram_message_id=(
                int(reply_id) if isinstance(reply_id, int) and not isinstance(reply_id, bool) else None
            ),
            reply_to_telegram_chat_id=None,
            media_metadata=attachments,
            edited_at=edited_at,
            service_action=service_action,
            normalizer_version=1,
        )
        group = Group(group_id, chat_id, str(title))
        info = ImportInfo(import_id, group_id, SourceFormat.TELEGRAM_JSON, checksum,
                          edited_at or timestamp)
        transaction_factory = getattr(self.repository, "transaction", None)
        transaction = transaction_factory() if callable(transaction_factory) else nullcontext()
        with transaction:
            self.repository.save_group(group, observed_at=edited_at or timestamp)
            self.repository.register_import(info)
            if participant_id is not None:
                self.repository.save_participant(
                    Participant(participant_id, group_id, display_name,
                                identity_source, peer_id),
                    import_id=import_id,
                )
            self.repository.save_message(normalized)
        return normalized

    def forget_user(self, chat_id: int, user_id: int) -> int:
        erase_all = getattr(self.repository, "forget_telegram_user", None)
        if callable(erase_all):
            return erase_all(user_id, evidence="user_requested_forget_me")
        erase_shared = getattr(self.repository, "forget_shared_knowledge_user", None)
        if callable(erase_shared):
            erase_shared(user_id)
        group_id = make_group_id(chat_id)
        participant_id = make_participant_id(group_id, f"user{user_id}")
        return self.repository.forget_participant_messages(
            group_id, participant_id, evidence="user_requested_forget_me"
        )
