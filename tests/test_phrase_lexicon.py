"""Tests for the curated phrase lexicon."""
import unittest

from group_intelligence.analysis import ConversationAnalyzer
from group_intelligence.analysis.lexicon import (
    PHRASE_LEXICON, classify_phrase, normalize_phrase, phrase_variants,
)


class PhraseLexiconTests(unittest.TestCase):
    def test_many_variants_map_to_the_same_check_in_intent(self):
        examples = (
            "Ну чё, как делишки?",
            "ну че как дела",
            "Как делишки?!",
            "КАК ДЕЛА",
            "Ну как ты...",
            "что нового?",
        )
        for example in examples:
            with self.subTest(example=example):
                entry = classify_phrase(example)
                self.assertIsNotNone(entry)
                self.assertEqual(entry.intent, "greeting.check_in")

    def test_complaint_is_not_misclassified_as_check_in(self):
        entry = classify_phrase("Ну что за дела, а?")
        self.assertIsNotNone(entry)
        self.assertEqual(entry.intent, "complaint.what_is_this")

    def test_what_are_you_doing_is_separate_from_check_in(self):
        for phrase in ("Че делаешь?", "Чё делаешь", "Ну чем занимаешься?!"):
            with self.subTest(phrase=phrase):
                entry = classify_phrase(phrase)
                self.assertIsNotNone(entry)
                self.assertEqual(entry.intent, "question.what_are_you_doing")

        check_in = classify_phrase("Как дела?")
        self.assertIsNotNone(check_in)
        self.assertEqual(check_in.intent, "greeting.check_in")

    def test_normalization_handles_case_yo_punctuation_and_spaces(self):
        self.assertEqual(
            normalize_phrase("  ЧЁ?!   Как   дела... "),
            "че как дела",
        )

    def test_dictionary_is_substantial_and_intents_are_unique(self):
        self.assertGreaterEqual(sum(len(e.variants) for e in PHRASE_LEXICON), 80)
        self.assertEqual(
            len({e.intent for e in PHRASE_LEXICON}),
            len(PHRASE_LEXICON),
        )

    def test_analysis_engine_uses_the_curated_lexicon(self):
        check_in = ConversationAnalyzer.classify_phrase("Ну чё, как делишки?!")
        complaint = ConversationAnalyzer.classify_phrase("Ну что за дела, а?")

        self.assertIsNotNone(check_in)
        self.assertEqual(check_in.intent, "greeting.check_in")
        self.assertIsNotNone(complaint)
        self.assertEqual(complaint.intent, "complaint.what_is_this")

    def test_unknown_phrase_is_not_guessed(self):
        self.assertIsNone(classify_phrase("сегодня обсуждали ремонт подъезда"))

    def test_variants_can_be_read_by_intent(self):
        variants = phrase_variants("greeting.check_in")
        self.assertIn("как делишки", variants)
        self.assertEqual(phrase_variants("missing.intent"), ())


if __name__ == "__main__":
    unittest.main()
