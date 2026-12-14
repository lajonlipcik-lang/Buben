import json
import tempfile
import unittest
from pathlib import Path

from group_intelligence.ids import make_group_id, make_message_id, telegram_desktop_chat_id
from group_intelligence.memory import InMemoryMessageRepository
from group_intelligence.telegram_json import TelegramJsonImporter, TelegramJsonParser


class TelegramJsonImporterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "result.json"
        self.data = {
            "name": "Test group",
            "type": "private_supergroup",
            "id": 123,
            "messages": [
                {
                    "id": 10, "type": "message", "date": "2026-01-01T10:00:00",
                    "from": "Alice", "from_id": "user42",
                    "text": ["Привет, ", {"type": "bold", "text": "мир"}],
                    "reactions": [{"emoji": "👍", "count": 2}],
                },
                {
                    "id": 11, "type": "message", "date": "2026-01-01T10:01:00Z",
                    "from": "Bob", "from_id": 77, "text": "Ответ",
                    "reply_to_message_id": 10,
                },
                {
                    "id": 12, "type": "message", "date": "2026-01-01T10:02:00Z",
                    "from": "Alice", "from_id": "user42", "photo": "photos/photo.jpg",
                    "text": "",
                },
                {
                    "id": 13, "type": "service", "date": "2026-01-01T10:03:00Z",
                    "action": "create_group", "text": "",
                },
            ],
        }
        self.path.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
        self.repo = InMemoryMessageRepository()
        self.importer = TelegramJsonImporter()

    def test_imports_messages_participants_and_metadata(self):
        result = self.importer.import_file(self.path, self.repo)
        group_id = make_group_id(-1000000000123)
        self.assertEqual(result["messages_seen"], 4)
        self.assertEqual(result["messages_imported"], 4)
        self.assertEqual(len(list(self.repo.iter_participants(group_id))), 2)

        first = self.repo.get_message(make_message_id(group_id, 10))
        self.assertEqual(first.text, "Привет, мир")
        self.assertEqual(first.reactions[0].value, "👍")
        self.assertEqual(first.reactions[0].count, 2)

        reply = self.repo.get_message(make_message_id(group_id, 11))
        self.assertEqual(reply.reply_to_message_id, make_message_id(group_id, 10))

        media = self.repo.get_message(make_message_id(group_id, 12))
        self.assertEqual(media.message_type.value, "media")
        self.assertEqual(media.media_metadata[0].kind, "photo")

        service = self.repo.get_message(make_message_id(group_id, 13))
        self.assertEqual(service.message_type.value, "service")

    def test_reimport_is_idempotent(self):
        first = self.importer.import_file(self.path, self.repo)
        second = self.importer.import_file(self.path, self.repo)
        self.assertEqual(first["import_id"], second["import_id"])
        group_id = make_group_id(-1000000000123)
        messages = list(self.repo.iter_messages(group_id))
        self.assertEqual(len(messages), 4)
        self.assertEqual(len(self.repo.get_message_versions(make_message_id(group_id, 10))), 1)

    def test_parser_streams_across_multiple_buffer_chunks(self):
        messages = [
            {"id": i + 1, "type": "message", "date": "2026-01-01T10:00:00Z",
             "from": "Alice", "from_id": "user42", "text": "x" * 120}
            for i in range(3000)
        ]
        self.path.write_text(json.dumps({
            "name": "Large test", "type": "private_supergroup", "id": 123,
            "messages": messages,
        }), encoding="utf-8")
        records = list(TelegramJsonParser().iter_records(self.path))
        self.assertEqual(len(records), 3000)
        self.assertIn('"id":1', records[0].payload)
        self.assertIn('"id":3000', records[-1].payload)

    def test_desktop_supergroup_id_maps_to_bot_api_id(self):
        self.assertEqual(telegram_desktop_chat_id("private_supergroup", 123),
                         -1000000000123)
        self.assertEqual(telegram_desktop_chat_id("public_supergroup", 456),
                         -1000000000456)

    def test_desktop_basic_group_id_maps_to_negative_id(self):
        self.assertEqual(telegram_desktop_chat_id("private_group", 123), -123)

    def test_rejects_unknown_or_invalid_chat_ids(self):
        with self.assertRaises(ValueError):
            telegram_desktop_chat_id("unknown", 123)
        with self.assertRaises(ValueError):
            telegram_desktop_chat_id("private_supergroup", -123)

    def test_rejects_invalid_export(self):
        self.path.write_text('{"name":"broken","messages":{}}', encoding="utf-8")
        with self.assertRaises(ValueError):
            self.importer.import_file(self.path, self.repo)


if __name__ == "__main__":
    unittest.main()
