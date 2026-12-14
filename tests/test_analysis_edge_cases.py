"""Behavioral edge cases for deterministic conversation analysis."""
import unittest
from dataclasses import replace

from group_intelligence.analysis import AnalysisConfig, ConversationAnalyzer
from group_intelligence.ids import make_message_id
from scripts.make_examples import ANNA, BORIS, GROUP, at, build


class AnalyzerEdgeCaseTests(unittest.TestCase):
    def setUp(self):
        self.first, self.reply, self.service = build()

    def make_message(self, number, author, minute, text, **extra):
        return replace(
            self.first,
            id=make_message_id(GROUP, number),
            telegram_message_id=number,
            participant_id=author,
            timestamp=at(minute),
            text=text,
            source_order=number,
            reactions=(),
            reply_to_message_id=None,
            reply_to_telegram_message_id=None,
            **extra,
        )

    def test_multiple_authors_and_unknown_author_are_not_conflated(self):
        messages = [
            self.make_message(i + 100, ANNA if i < 6 else BORIS,
                              i, "обычное сообщение")
            for i in range(10)
        ]
        messages.append(self.make_message(
            200, None, 11, "служебное событие",
            message_type=self.service.message_type,
        ))

        result = ConversationAnalyzer(
            None, AnalysisConfig(min_author_messages=1)
        ).analyze_messages(GROUP, messages)

        stats = {item.participant_id: item for item in result.participants}
        self.assertEqual(stats[ANNA].message_count, 6)
        self.assertEqual(stats[BORIS].message_count, 4)
        self.assertEqual(result.message_count, 11)
        self.assertEqual(sum(item.message_count for item in result.participants), 10)

    def test_short_replies_do_not_become_a_fake_shared_topic(self):
        messages = [
            self.make_message(300 + i, ANNA if i % 2 else BORIS,
                              i, text)
            for i, text in enumerate(("да", "нет", "ок", "угу", "ага", "ясно"))
        ]
        result = ConversationAnalyzer(
            None, AnalysisConfig(min_topic_messages=2)
        ).analyze_messages(GROUP, messages)
        self.assertEqual(result.topics, ())

    def test_input_order_does_not_override_message_chronology(self):
        later = self.make_message(402, BORIS, 2, "позднее сообщение")
        earlier = self.make_message(401, ANNA, 1, "раннее сообщение")
        result = ConversationAnalyzer(None).analyze_messages(
            GROUP, [later, earlier]
        )
        self.assertEqual(result.period_start, earlier.timestamp)
        self.assertEqual(result.period_end, later.timestamp)
        self.assertEqual(result.conversation_windows[0].message_count, 2)


    def test_single_generic_word_does_not_merge_unrelated_topics(self):
        texts = (
            "обсуждаем котов",
            "обсуждаем котов",
            "обсуждаем погоду",
            "обсуждаем погоду",
        )
        messages = [
            self.make_message(600 + i, ANNA if i % 2 else BORIS,
                              i, value)
            for i, value in enumerate(texts)
        ]
        result = ConversationAnalyzer(None).analyze_messages(GROUP, messages)
        self.assertEqual(len(result.topics), 2)
        topic_sets = {frozenset(topic.terms) for topic in result.topics}
        self.assertIn(frozenset(("обсуждаем", "котов")), topic_sets)
        self.assertIn(frozenset(("обсуждаем", "погоду")), topic_sets)

    def test_repeated_phrase_counts_once_per_message(self):
        messages = [
            self.make_message(501, ANNA, 1,
                              "встречаемся завтра встречаемся завтра"),
            self.make_message(502, BORIS, 2, "встречаемся завтра"),
        ]
        result = ConversationAnalyzer(
            None, AnalysisConfig(min_phrase_frequency=2)
        ).analyze_messages(GROUP, messages)
        phrase = next(
            item for item in result.recurring_phrases
            if item.phrase == "встречаемся завтра"
        )
        self.assertEqual(phrase.message_count, 2)


if __name__ == "__main__":
    unittest.main()
