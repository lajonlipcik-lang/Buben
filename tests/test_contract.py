import json
import unittest
from dataclasses import FrozenInstanceError, replace
from datetime import datetime
from pathlib import Path

from group_intelligence.ids import make_group_id, make_message_id
from group_intelligence.models import (IdentitySource, Participant, RawRecord,
                                       SourceFormat)
from group_intelligence.serialization import message_from_dict, message_to_dict
from scripts.make_examples import ANNA, GROUP, build

EXAMPLES = Path(__file__).parents[1] / "docs/examples/messages.json"


class ModelTests(unittest.TestCase):
    def setUp(self):
        self.first, self.reply, self.service = build()

    def test_ids_are_deterministic_and_scoped_by_group(self):
        self.assertEqual(make_message_id(GROUP, 1), self.first.id)
        self.assertNotEqual(make_message_id(make_group_id(2), 1), self.first.id)

    def test_message_and_raw_data_are_immutable(self):
        with self.assertRaises(FrozenInstanceError):
            self.first.text = "другое"
        with self.assertRaises(FrozenInstanceError):
            self.first.raw_data.payload = "{}"
        with self.assertRaises(TypeError):
            replace(self.first, mentions=[])

    def test_renormalization_keeps_raw_record(self):
        newer = replace(self.first, text="новая трактовка", normalizer_version=2)
        self.assertIs(newer.raw_data, self.first.raw_data)
        self.assertEqual(newer.raw_data.checksum, self.first.raw_data.checksum)

    def test_invalid_values_are_rejected(self):
        for changes in (dict(timestamp=datetime(2026, 1, 1)),
                        dict(telegram_message_id=0),
                        dict(telegram_message_id=99),
                        dict(reply_to_message_id=self.reply.id),
                        dict(reply_to_telegram_message_id=1,
                             reply_to_telegram_chat_id=5,
                             reply_to_message_id=self.first.id)):
            with self.subTest(changes=list(changes)), self.assertRaises(ValueError):
                replace(self.first, **changes)

    def test_reply_to_missing_target_keeps_telegram_id(self):
        orphan = replace(self.first, reply_to_telegram_message_id=500)
        self.assertIsNone(orphan.reply_to_message_id)

    def test_migrated_negative_id_is_allowed(self):
        replace(self.first, telegram_message_id=-5, id=make_message_id(GROUP, -5))

    def test_repr_does_not_leak_content(self):
        shown = repr(self.first)
        for secret in ("Привет", "Анна", "boris"):
            self.assertNotIn(secret, shown)

    def test_participant_identity_is_consistent(self):
        with self.assertRaises(ValueError):
            Participant(ANNA, GROUP, "Анна", IdentitySource.TELEGRAM_ID)

    def test_empty_raw_payload_rejected(self):
        with self.assertRaises(ValueError):
            RawRecord(SourceFormat.TELEGRAM_JSON, "")


class SerializationTests(unittest.TestCase):
    def test_round_trip_through_json(self):
        for message in build():
            wire = json.dumps(message_to_dict(message), ensure_ascii=False)
            self.assertEqual(message_from_dict(json.loads(wire)), message)

    def test_committed_examples_match_code(self):
        data = json.loads(EXAMPLES.read_text(encoding="utf-8"))
        self.assertEqual([message_from_dict(d) for d in data], build())


if __name__ == "__main__":
    unittest.main()
