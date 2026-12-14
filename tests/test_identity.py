import itertools
import threading
import unittest
from dataclasses import replace
from datetime import timedelta

from group_intelligence.ids import (make_import_id, make_message_id,
                                    make_participant_id_from_name)
from group_intelligence.interfaces import IdentityCorrector, MessageWriter, SaveOutcome
from group_intelligence.memory import InMemoryMessageRepository
from group_intelligence.models import (ChangeType, Group, IdentitySource, ImportInfo,
                                       Participant, SourceFormat)
from scripts.make_examples import ANNA, BORIS, GROUP, at, build, seed
from tests.test_repository import info, variant

NAME_ID = make_participant_id_from_name(GROUP, "Аня")


class Base(unittest.TestCase):
    def setUp(self):
        self.first, self.reply, self.service = build()
        self.repo = self.fresh()

    def fresh(self):
        repo = InMemoryMessageRepository()
        seed(repo)
        repo.save_message(self.first)
        return repo

    def events(self, position):
        return self.repo.get_changes(GROUP, after_position=position).events

    def position(self):
        return self.repo.get_latest_position(GROUP)

    def add_name_only(self):
        imported = info("names", 1)
        self.repo.register_import(imported)
        self.repo.save_participant(
            Participant(NAME_ID, GROUP, "Аня", IdentitySource.DISPLAY_NAME),
            import_id=imported.id)
        message = replace(self.first, telegram_message_id=7,
                          id=make_message_id(GROUP, 7), participant_id=NAME_ID,
                          import_id=imported.id)
        self.repo.save_message(message)
        return message


class ConflictTests(Base):
    def test_result_does_not_depend_on_order(self):
        a, b, c = info("a", 5), info("b", 5), info("c", 5)
        variants = [(a, "A"), (b, "B"), (c, "C")]
        results = set()
        for order in itertools.permutations(variants):
            repo = self.fresh()
            for imported, text in order:
                repo.register_import(imported)
                repo.save_message(variant(self.first, imported, text))
            conflict, = repo.get_conflicts(GROUP)
            numbers = conflict.version_numbers
            versions = repo.get_message_versions(self.first.id)
            results.add((repo.get_message(self.first.id).text,
                         frozenset(versions[n - 1].message.text for n in numbers)))
        self.assertEqual(len(results), 1)

    def test_conflict_is_reported_once(self):
        a, b = info("a", 5), info("b", 5)
        for imported in (a, b):
            self.repo.register_import(imported)
        self.repo.save_message(variant(self.first, a, "A"))
        position = self.position()
        self.assertEqual(self.repo.save_message(variant(self.first, b, "B")),
                         SaveOutcome.CONFLICT)
        self.assertIn(ChangeType.MESSAGE_CONFLICT,
                      [e.type for e in self.events(position)])
        position = self.position()
        self.repo.save_message(variant(self.first, b, "B"))
        self.assertEqual(self.position(), position)

    def test_newer_data_deactivates_conflict(self):
        for name, day, text in (("a", 5, "A"), ("b", 5, "B"), ("c", 6, "C")):
            imported = info(name, day)
            self.repo.register_import(imported)
            self.repo.save_message(variant(self.first, imported, text))
        self.assertEqual(self.repo.get_conflicts(GROUP), ())
        old, = self.repo.get_conflicts(GROUP, active_only=False)
        self.assertFalse(old.is_active)

    def test_import_cannot_change_its_snapshot(self):
        imported = info("a", 5)
        self.repo.register_import(imported)
        with self.assertRaises(ValueError):
            self.repo.register_import(
                replace(imported, snapshot_at=imported.snapshot_at + timedelta(1)))


class EntityTests(Base):
    def participant(self, name):
        return Participant(ANNA, GROUP, name, IdentitySource.TELEGRAM_ID, "user1")

    def test_writer_protocols(self):
        self.assertIsInstance(self.repo, MessageWriter)
        self.assertIsInstance(self.repo, IdentityCorrector)

    def test_find_by_telegram_id(self):
        found = self.repo.find_participant_by_telegram_id(GROUP, "user1")
        self.assertEqual(found.id, ANNA)
        self.assertIsNone(self.repo.find_participant_by_telegram_id(GROUP, "user9"))

    def test_rename_is_one_participant_event(self):
        imported = info("later", 3)
        self.repo.register_import(imported)
        position = self.position()
        self.assertEqual(self.repo.save_participant(self.participant("Анна К."),
                         import_id=imported.id), SaveOutcome.UPDATED)
        renamed = replace(variant(self.first, imported, self.first.text),
                          author_name="Анна К.", mentions=self.first.mentions)
        self.repo.save_message(renamed)
        self.assertEqual([e.type for e in self.events(position)],
                         [ChangeType.PARTICIPANT_UPDATED])

    def test_old_export_does_not_roll_back_name(self):
        imported = info("old", -3)
        self.repo.register_import(imported)
        outcome = self.repo.save_participant(self.participant("Старое"),
                                             import_id=imported.id)
        self.assertEqual(outcome, SaveOutcome.HISTORY)
        self.assertEqual(self.repo.get_participant(ANNA).display_name, "Анна")

    def test_group_update(self):
        group = Group(GROUP, 1000000001, "Новое")
        self.assertEqual(self.repo.save_group(group, observed_at=at(50)),
                         SaveOutcome.UPDATED)
        stale = replace(group, title="Старое")
        self.assertEqual(self.repo.save_group(stale, observed_at=at(1)),
                         SaveOutcome.HISTORY)

    def test_unknown_author_rejected(self):
        with self.assertRaises(ValueError):
            self.repo.save_message(replace(self.service, participant_id=NAME_ID))


class CorrectionTests(Base):
    def test_merge_redirects_without_rewriting(self):
        message = self.add_name_only()
        position = self.position()
        self.repo.merge_participants(NAME_ID, ANNA, reason="один человек")
        event, = self.events(position)
        self.assertEqual((event.type, event.participant_id, event.related_participant_id),
                         (ChangeType.PARTICIPANT_MERGED, NAME_ID, ANNA))
        self.assertEqual(self.repo.get_message(message.id).participant_id, ANNA)
        original, = self.repo.get_message_versions(message.id)
        self.assertEqual(original.message.participant_id, NAME_ID)
        self.assertEqual(len(self.repo.get_messages_by_author(GROUP, ANNA).items), 2)
        with self.assertRaises(ValueError):
            self.repo.merge_participants(ANNA, NAME_ID, reason="цикл")

    def test_link_identity(self):
        message = self.add_name_only()
        position = self.position()
        target = self.repo.link_identity(NAME_ID, "user77", reason="проверено")
        self.assertEqual([e.type for e in self.events(position)],
                         [ChangeType.PARTICIPANT_CREATED,
                          ChangeType.PARTICIPANT_IDENTITY_CHANGED])
        self.assertEqual(self.repo.get_message(message.id).participant_id, target)
        self.assertEqual(
            self.repo.find_participant_by_telegram_id(GROUP, "user77").id, target)

    def test_reassignment_survives_reimport(self):
        position = self.position()
        self.assertTrue(self.repo.reassign_message(self.first.id, BORIS, reason="ошибка"))
        event, = self.events(position)
        self.assertEqual((event.type, event.participant_id, event.related_participant_id),
                         (ChangeType.MESSAGE_REASSIGNED, BORIS, ANNA))
        self.repo.save_message(self.first)
        self.assertEqual(self.repo.get_message(self.first.id).participant_id, BORIS)
        self.assertEqual(self.position(), position + 1)


class JournalTests(Base):
    def test_positions_are_gapless_per_group_under_threads(self):
        other = Group(make_message_id(GROUP, 1), 2, "Другая")
        self.repo.save_group(other, observed_at=at(0))
        messages = [replace(self.service, telegram_message_id=n,
                            id=make_message_id(GROUP, n)) for n in range(100, 300)]
        threads = [threading.Thread(target=lambda part: [
            self.repo.save_message(m) for m in part], args=(messages[i::4],))
            for i in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        batch = self.repo.get_changes(GROUP, limit=1000)
        self.assertEqual([e.position for e in batch.events],
                         list(range(1, len(batch.events) + 1)))
        self.assertEqual(len(batch.events), 203)
        self.assertEqual(self.repo.get_latest_position(other.id), 0)

    def test_future_position_is_rejected(self):
        with self.assertRaises(ValueError):
            self.repo.get_changes(GROUP, after_position=self.position() + 1)


class UnmergeTests(Base):
    def test_unmerge_restores_authors_and_keeps_history(self):
        message = self.add_name_only()
        self.repo.merge_participants(NAME_ID, ANNA, reason="ошибка")
        position = self.position()
        self.repo.unmerge_participant(NAME_ID, reason="разные люди")
        event, = self.events(position)
        self.assertEqual(event.type, ChangeType.PARTICIPANT_UNMERGED)
        self.assertEqual(self.repo.get_message(message.id).participant_id, NAME_ID)
        self.assertEqual([c.type.value for c in self.repo.get_corrections(GROUP)],
                         ["merge", "unmerge"])

    def test_unmerge_requires_merge_and_reason(self):
        with self.assertRaises(ValueError):
            self.repo.unmerge_participant(ANNA, reason="нечего отменять")
        self.add_name_only()
        self.repo.merge_participants(NAME_ID, ANNA, reason="x")
        with self.assertRaises(ValueError):
            self.repo.unmerge_participant(NAME_ID, reason=" ")

    def test_chain_unmerges_one_link(self):
        message = self.add_name_only()
        self.repo.merge_participants(NAME_ID, ANNA, reason="1")
        self.repo.merge_participants(ANNA, BORIS, reason="2")
        self.repo.unmerge_participant(ANNA, reason="3")
        self.assertEqual(self.repo.get_message(message.id).participant_id, ANNA)

    def test_reassignment_to_merged_participant_follows_unmerge(self):
        self.add_name_only()
        self.repo.merge_participants(NAME_ID, BORIS, reason="1")
        self.repo.reassign_message(self.first.id, NAME_ID, reason="2")
        self.assertEqual(self.repo.get_message(self.first.id).participant_id, BORIS)
        self.repo.unmerge_participant(NAME_ID, reason="3")
        self.assertEqual(self.repo.get_message(self.first.id).participant_id, NAME_ID)
