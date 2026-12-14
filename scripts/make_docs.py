"""Собирает docs/interfaces.md: сигнатуры и примеры берутся из кода."""
import json
from dataclasses import asdict
from pathlib import Path

from group_intelligence.interfaces import MessageCursor
from group_intelligence.memory import InMemoryMessageRepository
from group_intelligence.serialization import message_to_dict
from scripts.make_examples import BORIS, GROUP, build, seed

ROOT = Path(__file__).parents[1]
SRC = ROOT / "src/group_intelligence"


def block(value) -> str:
    text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    return f"```json\n{text}\n```"


def code(path: str) -> str:
    return f"```python\n{(SRC / path).read_text(encoding='utf-8').rstrip()}\n```"


def render() -> str:
    repo = InMemoryMessageRepository()
    seed(repo)
    messages = build()
    for message in messages:
        repo.save_message(message)
    page = repo.get_messages(GROUP, limit=1)
    cursor: MessageCursor = page.next_cursor
    chain = repo.get_reply_chain(messages[1].id)
    position = repo.get_latest_position(GROUP)
    repo.reassign_message(messages[0].id, BORIS, reason="пример")
    event = asdict(repo.get_changes(GROUP, after_position=position).events[0])
    event["recorded_at"] = "2026-01-15T12:30:00+00:00"  # в примере фиксировано
    values = {
        "REPOSITORY": code("interfaces/repository.py"),
        "READER": code("interfaces/reader.py"),
        "WRITER": code("interfaces/writer.py"),
        "MESSAGE": code("models/message.py"),
        "CONTENT": code("models/content.py"),
        "ENTITIES": code("models/entities.py"),
        "HISTORY": code("models/history.py"),
        "EX_MESSAGE": block(message_to_dict(messages[1])),
        "EX_PAGE": block({"items": [str(m.id) for m in page.items],
                          "next_cursor": asdict(cursor) | {
                              "timestamp": cursor.timestamp.isoformat()}}),
        "EX_CHAIN": block({"messages": [str(m.id) for m in chain.messages],
                           "end": chain.end}),
        "EX_EVENT": block(event),
    }
    text = (ROOT / "docs/interfaces.template.md").read_text(encoding="utf-8")
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    return text


if __name__ == "__main__":
    (ROOT / "docs/interfaces.md").write_text(render(), encoding="utf-8")
