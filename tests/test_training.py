import unittest

from group_intelligence.training import choose_reply, extract_pairs, sanitize_shared_text


class TrainingTests(unittest.TestCase):
    def test_extracts_adjacent_conversation_turns_and_speaker_labels(self):
        pairs = extract_pairs("Аня: Привет!\nБоб: Привет, рад тебя видеть.\nАня: Как дела?")
        self.assertEqual(len(pairs), 2)
        self.assertEqual(pairs[0][0], "Привет!")
        self.assertEqual(pairs[0][1], "Привет, рад тебя видеть.")

    def test_skips_consecutive_lines_from_same_labeled_speaker(self):
        pairs = extract_pairs("Аня: первая\nАня: вторая\nБоб: ответ")
        self.assertEqual(pairs, [("вторая", "ответ", "")])

    def test_shared_text_masks_contact_identifiers(self):
        cleaned = sanitize_shared_text("Пиши @some_user, mail a@example.com, +7 999 123-45-67 https://t.me/test")
        self.assertNotIn("@some_user", cleaned)
        self.assertNotIn("a@example.com", cleaned)
        self.assertNotIn("+7 999", cleaned)
        self.assertNotIn("https://t.me/test", cleaned)

    def test_choose_reply_prefers_exact_prompt(self):
        examples = [
            {"prompt": "Как дела?", "reply": "Всё отлично", "occurrences": 1},
            {"prompt": "Привет", "reply": "Здравствуй!", "occurrences": 2},
        ]
        self.assertEqual(choose_reply("привет", examples), "Здравствуй!")

    def test_short_followup_uses_recent_conversation_context(self):
        examples = [
            {"prompt": "Какой фильм посмотреть", "reply": "Посмотри Интерстеллар", "occurrences": 1},
            {"prompt": "Где купить свежий хлеб", "reply": "В пекарне", "occurrences": 1},
        ]
        self.assertEqual(
            choose_reply("а этот?", examples, context="Мы обсуждали фильм и кино."),
            "Посмотри Интерстеллар",
        )

    def test_does_not_guess_when_no_close_match(self):
        examples = [{"prompt": "Где купить хлеб", "reply": "В магазине", "occurrences": 1}]
        self.assertIsNone(choose_reply("Расскажи анекдот", examples))


if __name__ == "__main__":
    unittest.main()
