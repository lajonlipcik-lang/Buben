import importlib.util
import json
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from uuid import UUID

from group_intelligence.ids import make_group_id, make_message_id
from group_intelligence.postgres import PostgresMessageRepository
from group_intelligence.interfaces import MessageReader, MessageRepository, MessageWriter
from group_intelligence.telegram_json import TelegramJsonImporter
from group_intelligence.bot.history import TelegramLiveHistory


_ENABLED = bool(os.environ.get("DATABASE_URL") and importlib.util.find_spec("psycopg"))


@unittest.skipUnless(_ENABLED, "requires DATABASE_URL and psycopg[binary]")
class PostgresRepositoryIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        PostgresMessageRepository.apply_migrations()

    def setUp(self):
        self.export_chat_id = secrets.randbelow(999_999_999_999) + 1
        self.chat_id = -self.export_chat_id
        self.group_id = make_group_id(self.chat_id)
        self.repo = PostgresMessageRepository()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "result.json"

    def tearDown(self):
        import psycopg
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            ids = [self.group_id]
            if hasattr(self, "other_group_id"):
                ids.append(self.other_group_id)
            for table in ("bot_response_feedback", "bot_knowledge_items"):
                conn.execute(f"DELETE FROM {table} WHERE group_id = ANY(%s)", (ids,))
            conn.execute("DELETE FROM groups WHERE id = ANY(%s)", (ids,))

    def _write_export(self, *, bad_date=False):
        self.path.write_text(json.dumps({
            "name": "Postgres integration",
            "type": "private_group",
            "id": self.export_chat_id,
            "messages": [{
                "id": 1, "type": "message",
                "date": "not-a-date" if bad_date else "2026-01-01T10:00:00Z",
                "from": "Test User", "from_id": "user987",
                "text": "persistent hello",
            }],
        }), encoding="utf-8")

    def test_postgres_adapter_satisfies_reader_and_writer_protocols(self):
        self.assertIsInstance(self.repo, MessageReader)
        self.assertIsInstance(self.repo, MessageWriter)
        self.assertIsInstance(self.repo, MessageRepository)

    def test_import_survives_repository_recreation(self):
        self._write_export()
        result = TelegramJsonImporter().import_file(self.path, self.repo)
        new_instance = PostgresMessageRepository()
        message = new_instance.get_message(make_message_id(self.group_id, 1))
        self.assertIsNotNone(message)
        self.assertEqual(message.text, "persistent hello")
        self.assertEqual(result["messages_imported"], 1)
        self.assertEqual(len(list(new_instance.iter_messages(self.group_id))), 1)

    def test_import_is_idempotent(self):
        self._write_export()
        importer = TelegramJsonImporter()
        first = importer.import_file(self.path, self.repo)
        second = importer.import_file(self.path, PostgresMessageRepository())
        self.assertEqual(first["import_id"], second["import_id"])
        self.assertEqual(len(list(self.repo.iter_messages(self.group_id))), 1)

    def test_delete_requires_evidence_and_is_idempotent(self):
        self._write_export()
        TelegramJsonImporter().import_file(self.path, self.repo)
        message_id = make_message_id(self.group_id, 1)
        from datetime import UTC, datetime
        self.assertTrue(self.repo.mark_deleted(
            message_id, known_at=datetime.now(UTC), evidence="confirmed deletion event"
        ))
        self.assertFalse(self.repo.mark_deleted(
            message_id, known_at=datetime.now(UTC), evidence="confirmed deletion event"
        ))
        self.assertIsNone(PostgresMessageRepository().get_message(message_id))

    def test_live_bot_messages_persist_edits_and_forget_me_erases_them(self):
        history = TelegramLiveHistory(self.repo)
        incoming = {
            "message_id": 44, "date": 1767261600,
            "chat": {"id": self.chat_id, "type": "group", "title": "Live test"},
            "from": {"id": 987654, "is_bot": False, "first_name": "Live", "last_name": "User"},
            "text": "first version",
        }
        history.store(incoming)
        edited = {**incoming, "text": "edited version", "edit_date": 1767261660}
        history.store(edited)
        other_chat = self.chat_id - 1
        self.other_group_id = make_group_id(other_chat)
        history.store({
            "message_id": 45, "date": 1767261601,
            "chat": {"id": other_chat, "type": "group", "title": "Other group"},
            "from": {"id": 987654, "is_bot": False, "first_name": "Live", "last_name": "User"},
            "text": "same user in another group",
        })
        reader = PostgresMessageRepository()
        messages = list(reader.iter_messages(self.group_id))
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].text, "edited version")
        self.assertEqual(len(reader.get_message_versions(messages[0].id)), 2)
        self.assertEqual(history.forget_user(self.chat_id, 987654), 2)
        reader = PostgresMessageRepository()
        self.assertEqual(list(reader.iter_messages(self.group_id)), [])
        self.assertEqual(list(reader.iter_messages(self.other_group_id)), [])

    def test_shared_knowledge_uses_keyed_provenance_and_forget_deletes_both_sides(self):
        self.repo.add_shared_learned_replies(
            self.group_id, 123456, [("Какая погода?", "Сегодня дождь", "")],
            prompt_user_id=654321,
        )
        self.assertEqual(self.repo.get_shared_learned_replies()[0]["reply"], "Сегодня дождь")
        import psycopg
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            row = conn.execute(
                "SELECT source_group_key, contributor_key, prompt_author_key "
                "FROM shared_learned_replies WHERE prompt = %s",
                ("Какая погода?",),
            ).fetchone()
        self.assertEqual(len(row[0]), 64)
        self.assertEqual(len(row[1]), 64)
        self.assertEqual(len(row[2]), 64)
        self.assertNotIn(str(self.chat_id), "".join(row))
        self.assertNotIn("123456", "".join(row))
        self.assertNotIn("654321", "".join(row))
        self.repo.forget_shared_knowledge_user(654321)
        self.assertEqual(self.repo.get_shared_learned_replies(), [])

    def test_bot_settings_and_privacy_survive_repository_restart(self):
        state = {"paused": [self.chat_id], "opted_out": [987654],
                 "names": {str(self.chat_id): ["бубен", "бубна"]}}
        self.repo.save_bot_state(state)
        loaded = PostgresMessageRepository().load_bot_state()
        self.assertEqual(set(loaded["paused"]), {self.chat_id})
        self.assertEqual(set(loaded["opted_out"]), {987654})
        self.assertEqual(loaded["names"][str(self.chat_id)], ["бубен", "бубна"])

    def test_local_knowledge_and_response_feedback_persist(self):
        self.assertTrue(self.repo.add_knowledge_item(
            self.group_id, kind="fact", subject="встреча",
            content="Встреча в пятницу", confidence=0.6,
        ))
        self.assertFalse(self.repo.add_knowledge_item(
            self.group_id, kind="fact", subject="встреча",
            content="Встреча в пятницу", confidence=0.8,
        ))
        items = PostgresMessageRepository().get_knowledge_items(self.group_id)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["confidence"], 0.8)
        self.repo.record_response_feedback(
            self.group_id, prompt_text="когда встреча?", reply_text="в пятницу",
            outcome="local_answer", confidence=0.8,
        )
        import psycopg
        with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM bot_response_feedback WHERE group_id = %s",
                (self.group_id,),
            ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_failed_import_rolls_back_group_and_import(self):
        self._write_export(bad_date=True)
        with self.assertRaises(ValueError):
            TelegramJsonImporter().import_file(self.path, self.repo)
        self.assertIsNone(self.repo.get_group(self.group_id))


if __name__ == "__main__":
    unittest.main()
