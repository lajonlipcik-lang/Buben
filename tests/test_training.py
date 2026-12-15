import unittest

from group_intelligence.training import (choose_reply, extract_pairs, sanitize_shared_text, _decode_context_intent, _encode_context_intent)


class TrainingTests(unittest.TestCase):
    def test_extracts_adjacent_conversation_turns_and_speaker_labels(self):
        pairs = extract_pairs("Аня: Привет!\nБоб: Привет, рад тебя видеть.\nАня: Как дела?")
        self.assertEqual(len(pairs), 2)
        self.assertEqual(pairs[0][0], "Привет!")
        self.assertEqual(pairs[0][1], "Привет, рад тебя видеть.")

    def test_skips_consecutive_lines_from_same_labeled_speaker(self):
        pairs = extract_pairs("Аня: первая\nАня: вторая\nБоб: ответ")
        self.assertEqual(len(pairs), 1)
        self.assertEqual(pairs[0][:2], ("вторая", "ответ"))
        context, _ = _decode_context_intent(pairs[0][2])
        self.assertEqual(context, "первая")

    def test_ignores_training_headings_and_separator_lines(self):
        pairs = extract_pairs(
            "## Диалог 1\nТема: знакомство\nАня: Привет\nБоб: Здравствуй\n"
            "---\nДиалог 2\nАня: Как дела\nБоб: Хорошо"
        )
        self.assertEqual(pairs, [
            ("Привет", "Здравствуй", "greeting.hello"),
            ("Как дела", "Хорошо", "greeting.check_in"),
        ])

    def test_blank_lines_separate_independent_dialogues(self):
        pairs = extract_pairs(
            "Участник 1: хахах\n\n"
            "Участник 1: Всем здарова\nУчастник 2: привет"
        )
        # "Всем здарова" is not in the curated lexicon; do not invent an intent label.
        self.assertEqual(pairs, [("Всем здарова", "привет", "")])

    def test_spelling_corrections_are_boundaries_not_training_turns(self):
        pairs = extract_pairs(
            "Участник 1: Бывало и лчше, а у вас?\n"
            "Участник 1: *лучше\n"
            "Участник 2: живой, хоть и еле-еле"
        )
        self.assertEqual(pairs, [])

    def test_valid_turns_after_correction_still_train(self):
        pairs = extract_pairs(
            "Участник 1: привет\n"
            "Участник 1: *здравствуй\n"
            "Участник 2: Как дела?\n"
            "Участник 1: Хорошо"
        )
        self.assertEqual(pairs, [("Как дела?", "Хорошо", "greeting.check_in")])

    def test_extract_pairs_preserves_previous_turn_as_context(self):
        pairs = extract_pairs(
            "Аня: Что случилось?\n"
            "Боб: Просто ты как-то коротко написал.\n"
            "Аня: Да устал.\n"
            "Боб: Понимаю тебя."
        )
        self.assertEqual(pairs[0][0], "Что случилось?")
        context, _ = _decode_context_intent(pairs[1][2])
        self.assertEqual(context, "Что случилось?")
        context, _ = _decode_context_intent(pairs[2][2])
        self.assertEqual(context, "Просто ты как-то коротко написал.")

    def test_extract_pairs_default_limit_includes_more_than_5000(self):
        text = "\n".join(
            line
            for index in range(5200)
            for line in (f"Участник 1: вопрос номер {index}", f"Участник 2: ответ номер {index}")
        )
        self.assertEqual(len(extract_pairs(text)), 10399)

    def test_short_query_does_not_match_long_prompt_by_one_shared_word(self):
        examples = [
            {"prompt": "кофе можно и дорогой раз в месяц", "reply": "Согласен."},
            {"prompt": "нормально дела", "reply": "Кофе можно и дорогой."},
        ]
        self.assertIsNone(choose_reply("нормально", examples))

    def test_context_tagged_training_pair_requires_matching_previous_turn(self):
        examples = [{
            "prompt": "Какой фильм посмотреть",
            "reply": "Посмотри Интерстеллар",
            "intent": _encode_context_intent("", "Мы обсуждали фильм"),
        }]
        self.assertEqual(
            choose_reply("Какой фильм посмотреть", examples, context="Мы обсуждали фильм и кино"),
            "Посмотри Интерстеллар",
        )
        self.assertIsNone(
            choose_reply("Какой фильм посмотреть", examples, context="Мы обсуждали погоду"),
        )

    def test_max_pairs_must_be_positive(self):
        with self.assertRaises(ValueError):
            extract_pairs("Привет\nПока", max_pairs=0)

    def test_shared_text_masks_contact_identifiers(self):
        cleaned = sanitize_shared_text("Пиши @some_user, mail a@example.com, +7 999 123-45-67 https://t.me/test")
        self.assertNotIn("@some_user", cleaned)
        self.assertNotIn("a@example.com", cleaned)
        self.assertNotIn("+7 999", cleaned)
        self.assertNotIn("https://t.me/test", cleaned)

    def test_choose_reply_prefers_exact_prompt(self):
        examples = [
            {"prompt": "Как дела?", "reply": "Всё отлично", "occurrences": 1},
            {"prompt": "Привет, как дела?", "reply": "Здравствуй!", "occurrences": 2},
        ]
        self.assertEqual(choose_reply("Привет, как дела?", examples), "Здравствуй!")

    def test_generic_short_prompts_do_not_select_arbitrary_exact_examples(self):
        examples = [
            {"prompt": "Что?", "reply": "Кота, который ехал на самокате)))", "occurrences": 100},
            {"prompt": "Как дела?", "reply": "Жаль. Тогда без тебя, в шесть собираемся))", "occurrences": 100},
            {"prompt": "Привет", "reply": "Здравствуй!", "occurrences": 100},
        ]
        self.assertIsNone(choose_reply("что?", examples))
        self.assertIsNone(choose_reply("как дела?", examples))
        self.assertIsNone(choose_reply("привет", examples))

    def test_intent_alone_never_selects_an_unrelated_reply(self):
        examples = [
            {"prompt": "Как дела?", "reply": "Всё отлично", "intent": "greeting.check_in", "occurrences": 100},
        ]
        self.assertIsNone(choose_reply("Как поживаешь?", examples))

    def test_short_followup_uses_recent_conversation_context(self):
        examples = [
            {"prompt": "Какой фильм посмотреть", "reply": "Посмотри Интерстеллар", "occurrences": 1},
            {"prompt": "Где купить свежий хлеб", "reply": "В пекарне", "occurrences": 1},
        ]
        self.assertEqual(
            choose_reply("а этот?", examples, context="Мы обсуждали фильм и кино."),
            "Посмотри Интерстеллар",
        )

    def test_context_requires_a_strong_enough_topic_match(self):
        examples = [{"prompt": "Обсуждали фильм вчера", "reply": "Да, помню."}]
        self.assertIsNone(
            choose_reply("а этот?", examples, context="Обсуждали погоду и работу.")
        )

    def test_does_not_guess_when_no_close_match(self):
        examples = [{"prompt": "Где купить хлеб", "reply": "В магазине", "occurrences": 1}]
        self.assertIsNone(choose_reply("Расскажи анекдот", examples))


if __name__ == "__main__":
    unittest.main()
