import unittest

from group_intelligence.bot.responses import ResponseEngine, retrieve_shared_knowledge


class SharedKnowledgeRepository:
    def __init__(self):
        self.examples = [
            {"prompt": "Где встреча?", "reply": "Встреча будет в библиотеке.",
             "intent": "question", "occurrences": 8},
            {"prompt": "Как подключить PostgreSQL?", "reply": "Укажи DATABASE_URL.",
             "intent": "question", "occurrences": 4},
        ]
        self.words = [
            {"word": "библиотека", "category": "работа и учёба",
             "occurrences": 17, "group_count": 3},
        ]

    def get_shared_learned_replies(self, limit=5000):
        return self.examples[:limit]

    def get_shared_word_knowledge(self, words, limit=20):
        return [item for item in self.words if item["word"] in words][:limit]

    def get_teacher_observations(self, *_args, **_kwargs):
        raise AssertionError("group-specific observations must not leak into private chats")


class SharedMiniAppKnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.repository = SharedKnowledgeRepository()

    def test_base_mode_recognizes_natural_greetings(self):
        engine = ResponseEngine(self.repository)
        expected = "Привет! Я на связи. Что обсудим?"
        self.assertEqual(engine.respond_shared("Привет"), expected)
        self.assertEqual(engine.respond_shared("Привет говорю"), expected)

    def test_base_mode_uses_shared_learned_replies_and_chat_context(self):
        engine = ResponseEngine(self.repository)
        answer = engine.respond_shared(
            "Где встреча?",
            [("user", "Мы обсуждали встречу"), ("assistant", "Да, помню")],
        )
        self.assertEqual(answer, "Встреча будет в библиотеке.")

    def test_base_mode_uses_shared_word_dictionary(self):
        engine = ResponseEngine(self.repository)
        answer = engine.respond_shared("Что значит слово библиотека?")
        self.assertIn("работа и учёба", answer)
        self.assertIn("17 раз", answer)
        self.assertIn("3 группах", answer)

    def test_human_and_code_retrieval_returns_relevant_shared_examples(self):
        examples, observations, context = retrieve_shared_knowledge(
            self.repository, "Как подключить PostgreSQL?",
            [("user", "Нужна база данных")],
        )
        self.assertEqual(examples[0]["reply"], "Укажи DATABASE_URL.")
        self.assertTrue(context)
        self.assertEqual(observations, [])

    def test_human_and_code_retrieval_includes_shared_word_statistics(self):
        _examples, observations, _context = retrieve_shared_knowledge(
            self.repository, "Расскажи про библиотека"
        )
        self.assertTrue(observations)
        self.assertIn("3 группах", observations[0])


if __name__ == "__main__":
    unittest.main()
