import unittest
from dataclasses import replace
from datetime import timedelta

from group_intelligence.analysis import AnalysisConfig, ConversationAnalyzer
from group_intelligence.memory import InMemoryMessageRepository
from group_intelligence.ids import make_message_id
from scripts.make_examples import ANNA, BORIS, GROUP, at, build, seed


class ConversationAnalyzerTests(unittest.TestCase):
    def setUp(self):
        self.first, self.reply, self.service = build()
        self.messages = [
            replace(self.first, id=make_message_id(GROUP, number),
                    telegram_message_id=number, timestamp=at(minute),
                    text="мы сегодня обсуждаем проект бубен",
                    source_order=number - 1, reactions=())
            for number, minute in ((10, 0), (11, 2), (12, 4), (13, 6), (14, 8))
        ]
        self.messages.append(replace(
            self.reply, timestamp=at(10), text="да, обсуждаем проект",
            reply_to_telegram_message_id=10,
            reply_to_message_id=self.messages[0].id, source_order=20))
        self.messages.append(replace(
            self.first, id=make_message_id(GROUP, 15), telegram_message_id=15,
            timestamp=at(50), text="совсем другая тема", source_order=21))

    def test_builds_chronology_topics_phrases_and_author_stats(self):
        analyzer = ConversationAnalyzer(None, AnalysisConfig(
            min_topic_messages=2, min_phrase_frequency=3,
            min_author_messages=5, min_pattern_frequency=3))
        result = analyzer.analyze_messages(GROUP, self.messages)

        self.assertEqual(result.message_count, 7)
        self.assertEqual(len(result.activity_by_day), 1)
        self.assertEqual(len(result.conversation_windows), 2)
        self.assertGreaterEqual(len(result.topics), 1)
        self.assertTrue(any("обсуждаем проект" in p.phrase
                            for p in result.recurring_phrases))
        anna = next(p for p in result.participants if p.participant_id == ANNA)
        self.assertEqual(anna.message_count, 6)
        self.assertEqual(anna.replies_received, 1)
        self.assertEqual(anna.reactions_received, 2)
        self.assertEqual(anna.top_received_reactions, (("👍", 2),))
        self.assertTrue(anna.stable_phrases)

    def test_analyze_group_reads_from_repository_interface(self):
        repository = InMemoryMessageRepository()
        seed(repository)
        for message in self.messages:
            repository.save_message(message)
        result = ConversationAnalyzer(repository).analyze_group(GROUP)
        self.assertEqual(result.message_count, len(self.messages))
        self.assertEqual(len(result.conversation_windows), 2)

    def test_topic_clusters_do_not_drift_through_bridge_messages(self):
        texts = (
            "яблоко груша",
            "яблоко груша банан",
            "банан апельсин",
            "банан апельсин лимон",
        )
        messages = [
            replace(self.first, id=make_message_id(GROUP, 100 + index),
                    telegram_message_id=100 + index, timestamp=at(index),
                    text=value, source_order=100 + index, reactions=())
            for index, value in enumerate(texts)
        ]
        analyzer = ConversationAnalyzer(None, AnalysisConfig(
            topic_similarity=0.25, min_topic_messages=2))
        result = analyzer.analyze_messages(GROUP, messages)

        self.assertEqual(len(result.topics), 2)
        first_ids = set(result.topics[0].message_ids)
        second_ids = set(result.topics[1].message_ids)
        self.assertEqual(first_ids | second_ids, {message.id for message in messages})
        self.assertFalse(first_ids & second_ids)

    def test_reactions_are_counted_on_authors_messages(self):
        messages = [self.first] * 5
        analyzer = ConversationAnalyzer(None, AnalysisConfig(min_author_messages=1))
        result = analyzer.analyze_messages(GROUP, messages)
        anna = next(p for p in result.participants if p.participant_id == ANNA)
        self.assertEqual(anna.reactions_received, 10)

    def test_empty_input_is_explicit(self):
        result = ConversationAnalyzer(None).analyze_messages(GROUP, [])
        self.assertEqual(result.message_count, 0)
        self.assertIsNone(result.period_start)
        self.assertTrue(result.limitations)

    def test_filters_messages_from_other_groups(self):
        from group_intelligence.ids import make_group_id
        other_group = make_group_id(999)
        other = replace(self.first, group_id=other_group,
                        id=make_message_id(other_group, self.first.telegram_message_id))
        result = ConversationAnalyzer(None).analyze_messages(GROUP, [self.first, other])
        self.assertEqual(result.message_count, 1)

    def test_config_rejects_invalid_thresholds(self):
        with self.assertRaises(ValueError):
            AnalysisConfig(topic_similarity=0)
        with self.assertRaises(ValueError):
            AnalysisConfig(inactivity_gap=timedelta(0))


if __name__ == "__main__":
    unittest.main()
