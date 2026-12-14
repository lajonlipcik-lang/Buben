import json
import unittest
from dataclasses import replace
from datetime import timedelta

from group_intelligence.ids import make_import_id, make_message_id
from group_intelligence.interfaces import (ChainEnd, MessageReader, MessageRepository,
                                           SaveOutcome)
from group_intelligence.memory import InMemoryMessageRepository
from group_intelligence.models import (ChangeType, ImportInfo, RawRecord,
                                       SourceFormat)
from scripts.make_examples import ANNA, BORIS, GROUP, IMPORT, at, build, seed

JSON, HTML = SourceFormat.TELEGRAM_JSON, SourceFormat.TELEGRAM_HTML


def info(name, day, fmt=JSON):
    return ImportInfo(make_import_id(GROUP, name), GROUP, fmt, name,
                      at(0) + timedelta(days=day))


def variant(message, imported, text, edited=None):
    return replace(message, import_id=imported.id, text=text, edited_at=edited,
                   raw_data=RawRecord(imported.source_format,
                                      json.dumps([text, str(edited)])))


class Base(unittest.TestCase):
    def setUp(self):
        self.first, self.reply, self.service = self.messages = build()
        self.repo = InMemoryMessageRepository()
        seed(self.repo)
        for message in reversed(self.messages):
            self.repo.save_message(message)

    def save(self, imported, text, edited=None):
        self.repo.register_import(imported)
        return self.repo.save_message(variant(self.first, imported, text, edited))

    def text(self):
        return self.repo.get_message(self.first.id).text


class ReadTests(Base):
    def test_implements_protocols(self):
        self.assertIsInstance(self.repo, MessageRepository)
        self.assertIsInstance(self.repo, MessageReader)

    def test_order_and_reply_resolved_though_saved_before_target(self):
        self.assertEqual(list(self.repo.iter_messages(GROUP)), self.messages)

    def test_pagination(self):
        page = self.repo.get_messages(GROUP, limit=2)
        rest = self.repo.get_messages(GROUP, after=page.next_cursor, limit=2)
        self.assertEqual([*page.items, *rest.items], self.messages)
        self.assertIsNone(rest.next_cursor)
        self.assertIsNone(self.repo.get_messages(GROUP, limit=3).next_cursor)
        self.assertEqual(list(self.repo.iter_messages(GROUP, batch_size=1)), self.messages)

    def test_author_and_period_filters(self):
        by_author = self.repo.get_messages_by_author(GROUP, BORIS)
        self.assertEqual(by_author.items, (self.reply,))
        period = self.repo.get_messages_by_period(GROUP, at(0), at(2))
        self.assertEqual(period.items, (self.first, self.reply))
        both = self.repo.get_messages_by_period(GROUP, at(0), at(2), author_id=ANNA)
        self.assertEqual(both.items, (self.first,))

    def test_invalid_arguments(self):
        calls = (lambda: self.repo.get_messages(GROUP, limit=0),
                 lambda: self.repo.get_messages(GROUP, start=at(2), end=at(1)),
                 lambda: self.repo.get_message_context(self.first.id, before=-1),
                 lambda: self.repo.get_reply_chain(self.first.id, max_depth=0))
        for call in calls:
            with self.assertRaises(ValueError):
                call()

    def test_context(self):
        context = self.repo.get_message_context(self.reply.id, before=5, after=0)
        self.assertEqual((context.before, context.after), ((self.first,), ()))

    def test_reply_chain_ends(self):
        chain = self.repo.get_reply_chain(self.reply.id)
        self.assertEqual((chain.messages, chain.end),
                         ((self.first, self.reply), ChainEnd.ROOT))
        short = self.repo.get_reply_chain(self.reply.id, max_depth=1)
        self.assertEqual(short.end, ChainEnd.DEPTH_LIMIT)
        orphan = replace(self.service, telegram_message_id=9,
                         id=make_message_id(GROUP, 9),
                         reply_to_telegram_message_id=500)
        self.repo.save_message(orphan)
        self.assertEqual(self.repo.get_reply_chain(orphan.id).end,
                         ChainEnd.TARGET_UNAVAILABLE)


class VersionTests(Base):
    def test_reimport_is_idempotent(self):
        position = self.repo.get_latest_position(GROUP)
        for message in self.messages:
            self.assertEqual(self.repo.save_message(message), SaveOutcome.UNCHANGED)
        self.assertEqual(self.repo.get_latest_position(GROUP), position)
        self.assertEqual(len(self.repo.get_message_versions(self.first.id)), 1)

    def test_edit_keeps_both_versions(self):
        position = self.repo.get_latest_position(GROUP)
        self.assertEqual(self.save(info("new", 2), "v2", at(20)), SaveOutcome.UPDATED)
        versions = self.repo.get_message_versions(self.first.id)
        self.assertEqual([v.message.text for v in versions], [self.first.text, "v2"])
        self.assertEqual(versions[0].message.raw_data, self.first.raw_data)
        self.assertEqual(self.text(), "v2")
        event, = self.repo.get_changes(GROUP, after_position=position).events
        self.assertEqual((event.type, event.version_number), (ChangeType.MESSAGE_UPDATED, 2))

    def test_older_archive_does_not_roll_back(self):
        self.save(info("new", 2), "v2", at(20))
        self.assertEqual(self.save(info("old", 1), "v1-old"), SaveOutcome.HISTORY)
        self.assertEqual(self.text(), "v2")

    def test_html_does_not_replace_json(self):
        self.assertEqual(self.save(info("h", 9, HTML), "из HTML"), SaveOutcome.HISTORY)
        self.assertEqual(self.text(), self.first.text)

    def test_content_can_return_to_earlier_state(self):
        self.save(info("b", 40), "B")
        imported = info("c", 50)
        self.repo.register_import(imported)
        back = replace(self.first, import_id=imported.id)
        self.assertEqual(self.repo.save_message(back), SaveOutcome.UPDATED)
        self.assertEqual(self.text(), self.first.text)

    def test_renormalization_without_new_import(self):
        newer = replace(self.first, text="исправлено", normalizer_version=2)
        self.assertEqual(self.repo.save_message(newer), SaveOutcome.UPDATED)
        self.assertEqual(self.text(), "исправлено")

    def test_deletion_is_explicit_and_keeps_data(self):
        self.assertTrue(self.repo.mark_deleted(self.first.id, known_at=at(40),
                                               evidence="ручная отметка"))
        self.assertFalse(self.repo.mark_deleted(self.first.id, known_at=at(41),
                                                evidence="повтор"))
        self.assertIsNone(self.repo.get_message(self.first.id))
        self.assertEqual(len(self.repo.get_message_versions(self.first.id)), 1)
        self.assertEqual(self.repo.get_reply_chain(self.reply.id).end,
                         ChainEnd.TARGET_UNAVAILABLE)
        self.assertEqual(self.repo.get_changes(GROUP).events[-1].type, ChangeType.MESSAGE_DELETED)

    def test_change_feed_pages(self):
        batch = self.repo.get_changes(GROUP, limit=3)
        rest = self.repo.get_changes(GROUP, after_position=batch.next_position)
        self.assertEqual((batch.has_more, rest.has_more), (True, False))
        self.assertEqual([e.position for e in (*batch.events, *rest.events)],
                         [1, 2, 3, 4, 5])

