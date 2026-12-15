import unittest

from group_intelligence.analysis.vocabulary import (
    classify_word, extract_word_observations, normalize_word,
)


class VocabularyTests(unittest.TestCase):
    def test_normalizes_yo_and_keeps_russian_words(self):
        self.assertEqual(normalize_word("Ёлка!"), "елка")

    def test_classifies_common_chat_topics(self):
        self.assertEqual(classify_word("завтра"), "время")
        self.assertEqual(classify_word("работаю"), "работа и учёба")
        self.assertEqual(classify_word("кофе"), "еда и напитки")
        self.assertEqual(classify_word("космос"), "прочее")

    def test_extracts_and_deduplicates_words_from_a_message(self):
        words = extract_word_observations("Завтра куплю кофе, кофе и потом домой!")
        self.assertEqual(len({word for word, _ in words}), len(words))
        categories = dict(words)
        self.assertEqual(categories["завтра"], "время")
        self.assertEqual(categories["куплю"], "деньги и покупки")
        self.assertEqual(categories["кофе"], "еда и напитки")
        self.assertNotIn("и", categories)


if __name__ == "__main__":
    unittest.main()
