"""Генерирует docs/examples/messages.json из вымышленных данных."""
import json
from datetime import UTC, datetime
from pathlib import Path

from group_intelligence.ids import (make_group_id, make_import_id, make_message_id,
                                    make_participant_id)
from group_intelligence.models import (Group, IdentitySource, ImportInfo,
                                       MediaAttachment, Participant, Mention, MentionKind, Message,
                                       MessageType, RawRecord, Reaction, SourceFormat)
from group_intelligence.serialization import message_to_dict

GROUP = make_group_id(1000000001)
ANNA, BORIS = (make_participant_id(GROUP, p) for p in ("user1", "user2"))

IMPORT = make_import_id(GROUP, "example")


def raw(**fields) -> RawRecord:
    return RawRecord(SourceFormat.TELEGRAM_JSON, json.dumps(fields, ensure_ascii=False))


def at(minute: int) -> datetime:
    return datetime(2026, 1, 15, 12, minute, tzinfo=UTC)


def build() -> list[Message]:
    def common(number, author, minute):
        return dict(id=make_message_id(GROUP, number), group_id=GROUP,
                    telegram_message_id=number, participant_id=author,
                    timestamp=at(minute),
                    import_id=IMPORT, source_order=number - 1)
    return [
        Message(**common(1, ANNA, 0), author_name="Анна", message_type=MessageType.TEXT,
                text="Привет, @boris! 👋",
                mentions=(Mention(MentionKind.USERNAME, "@boris"),),
                reactions=(Reaction("👍", 2),),
                raw_data=raw(id=1, text="Привет, @boris! 👋")),
        Message(**common(2, BORIS, 1), author_name="Борис", message_type=MessageType.MEDIA,
                reply_to_telegram_message_id=1,
                reply_to_message_id=make_message_id(GROUP, 1),
                media_metadata=(MediaAttachment("photo", width=800, height=600),),
                raw_data=raw(id=2, reply_to_message_id=1, width=800, height=600)),
        Message(**common(3, None, 2), message_type=MessageType.SERVICE,
                service_action="pin_message", raw_data=raw(id=3, type="service")),
    ]


def seed(repo) -> None:
    """Группа, импорт и участники, без сообщений."""
    repo.save_group(Group(GROUP, 1000000001, "Пример"), observed_at=at(30))
    repo.register_import(ImportInfo(IMPORT, GROUP, SourceFormat.TELEGRAM_JSON,
                                    "example", at(30)))
    for ident, name, peer in ((ANNA, "Анна", "user1"), (BORIS, "Борис", "user2")):
        repo.save_participant(Participant(ident, GROUP, name,
                                          IdentitySource.TELEGRAM_ID, peer),
                              import_id=IMPORT)


if __name__ == "__main__":
    target = Path(__file__).parents[1] / "docs/examples/messages.json"
    target.write_text(json.dumps([message_to_dict(m) for m in build()],
                                 ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
