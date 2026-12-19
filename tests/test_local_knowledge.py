import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from group_intelligence.memory import InMemoryMessageRepository
from group_intelligence.bot.core import Bot
from group_intelligence.bot.state import State
from group_intelligence.bot.responses import ResponseEngine
from group_intelligence.ids import make_group_id
from group_intelligence.postgres import MIGRATIONS
from tests.test_bot import FakeApi, update, CHAT


class LocalKnowledgeTests(unittest.TestCase):
    def test_memory_knowledge_item_dedup_and_feedback(self):
        repo = InMemoryMessageRepository()
        group_id = make_group_id(CHAT)
        self.assertTrue(repo.add_knowledge_item(group_id, kind="fact", subject="встреча",
                                                content="Встреча в пятницу", confidence=0.6))
        self.assertFalse(repo.add_knowledge_item(group_id, kind="fact", subject="встреча",
                                                 content="Встреча в пятницу", confidence=0.8))
        items = repo.get_knowledge_items(group_id)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["confidence"], 0.8)
        repo.record_response_feedback(group_id, prompt_text="когда встреча?", reply_text="в пятницу",
                                      outcome="answered", confidence=0.8)
        self.assertEqual(len(repo._response_feedback), 1)

    def test_forget_user_removes_their_response_feedback(self):
        repo = InMemoryMessageRepository()
        group_id = make_group_id(CHAT)
        repo.record_response_feedback(group_id, prompt_text="вопрос 1", reply_text="ответ 1",
                                      outcome="local_answer", confidence=0.8, user_id=42)
        repo.record_response_feedback(group_id, prompt_text="вопрос 2", reply_text="ответ 2",
                                      outcome="local_answer", confidence=0.8, user_id=43)
        self.assertEqual(len(repo._response_feedback), 2)
        repo.forget_telegram_user(42, evidence="user_requested_forget_me")
        self.assertEqual(len(repo._response_feedback), 1)
        self.assertEqual(repo._response_feedback[0]["prompt_text"], "вопрос 2")

    def test_offline_does_not_confuse_named_person_identity(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        api = FakeApi()
        bot = Bot(api, State(Path(folder.name) / "state.json"), "BubenBot", {CHAT},
                  clock=lambda: 0.0, now=lambda: 1000)
        bot.responses.llm = None
        # Context: someone named Масек wrote something.
        msg = update("я пойду домой", number=1, user=5)
        msg["message"]["from"] = {"id": 5, "is_bot": False, "first_name": "Масек"}
        bot.handle(msg)
        # Bot is asked about Масек; offline must not invent identity facts.
        ask = update("Бубен, Масек это ты?", number=2, user=2)
        ask["message"]["from"] = {"id": 2, "is_bot": False, "first_name": "Друг"}
        bot.handle(ask)
        answer = api.sent[-1].casefold()
        self.assertIn("я бубен", answer)
        self.assertNotIn("да, я масек", answer)
        self.assertNotIn("масек это я", answer)

    def test_local_knowledge_feedback_migration_is_packaged(self):
        migration = MIGRATIONS / "010_local_knowledge_feedback.sql"
        self.assertTrue(migration.exists())
        sql = migration.read_text(encoding="utf-8")
        self.assertIn("bot_knowledge_items", sql)
        self.assertIn("bot_response_feedback", sql)
        local = MIGRATIONS / "011_local_learned_replies.sql"
        self.assertTrue(local.exists())
        self.assertIn("local_learned_replies", local.read_text(encoding="utf-8"))

    def test_offline_identity_question_about_unknown_name_is_safe(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        api = FakeApi()
        bot = Bot(api, State(Path(folder.name) / "state.json"), "BubenBot", {CHAT},
                  clock=lambda: 0.0, now=lambda: 1000)
        bot.responses.llm = None
        ask = update("Бубен, Масек это ты?", number=1, user=2)
        ask["message"]["from"] = {"id": 2, "is_bot": False, "first_name": "Друг"}
        bot.handle(ask)
        answer = api.sent[-1].casefold()
        self.assertIn("я бубен", answer)
        self.assertNotIn("да, я масек", answer)

    def test_offline_bot_identity_questions_are_answered_without_groq(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        api = FakeApi()
        bot = Bot(api, State(Path(folder.name) / "state.json"), "BubenBot", {CHAT},
                  clock=lambda: 0.0, now=lambda: 1000)
        bot.responses.llm = None
        cases = {
            "Бубен, это ты?": "Да, это я, Бубен.",
            "Бубен, ты Бубен?": "Да, я Бубен.",
            "Бубен, ты не Бубен?": "Нет, я Бубен.",
        }
        for number, (question, expected) in enumerate(cases.items(), 1):
            ask = update(question, number=number, user=2)
            ask["message"]["from"] = {"id": 2, "is_bot": False, "first_name": "Друг"}
            bot.handle(ask)
            self.assertTrue(api.sent[-1].casefold().endswith(expected.casefold()), api.sent[-1])

    def test_groq_identity_hallucination_is_blocked(self):
        engine = ResponseEngine(InMemoryMessageRepository())

        class FakeLLM:
            def __init__(self):
                self.kwargs = None

            def generate_reply(self, query, **kwargs):
                self.kwargs = kwargs
                return "зелень, масек - это ты, брат, наш кореш в чате"

        fake = FakeLLM()
        engine.llm = fake
        answer = engine.respond(
            12345, "Бубен, что скажешь насчёт масека?", ["бубен"], speaker_name="зелень",
        )
        self.assertNotIn("это ты", answer.casefold())
        self.assertIn("не уверен", answer.casefold())
        self.assertIn("зелень", fake.kwargs["participants"])

    def test_identity_filter_allows_normal_phrases_and_bot_identity(self):
        engine = ResponseEngine(InMemoryMessageRepository())
        for original, query in (
            ("Я думаю, это ты.", "Кто это сделал?"),
            ("Мне кажется, это ты.", "Кто это?"),
            ("Нет, это ты.", "Кто?"),
            ("Да, я Бубен.", "Бубен, это ты?"),
            ("Ты молодец.", "Как дела?"),
            ("Ты скажешь, что это он.", "Что скажешь насчёт масека?"),
            ("Блин, это ты?", "Кто это сделал?"),
            ("Ребята, это ты сделали?", "Кто это?"),
        ):
            with self.subTest(original=original):
                self.assertEqual(
                    engine._sanitize_identity_guess(
                        original, query=query, speaker_name="Друг",
                        known_names=["Друг", "Масек"], bot_names=["бубен"],
                    ),
                    original,
                )
        blocked = engine._sanitize_identity_guess(
            "Да, я Масек.", query="Масек это ты?", speaker_name="Друг",
            known_names=["Друг"], bot_names=["бубен"],
        )
        self.assertNotEqual(blocked, "Да, я Масек.")
        self.assertIn("не уверен", blocked.casefold())

    def test_groq_receives_participants_from_beyond_last_dozen_messages(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        api = FakeApi()
        bot = Bot(api, State(Path(folder.name) / "state.json"), "BubenBot", {CHAT},
                  clock=lambda: 0.0, now=lambda: 1000)

        class FakeLLM:
            def __init__(self):
                self.kwargs = None

            def generate_reply(self, query, **kwargs):
                self.kwargs = kwargs
                return "Нормально общаемся."

        fake = FakeLLM()
        bot.responses.llm = fake

        first = update("я тут", number=1, user=5)
        first["message"]["from"] = {"id": 5, "is_bot": False, "first_name": "Масек"}
        bot.handle(first)
        for number in range(2, 16):
            noise = update("обычное сообщение", number=number, user=6)
            noise["message"]["from"] = {"id": 6, "is_bot": False, "first_name": "Шум"}
            bot.handle(noise)
        ask = update("Бубен, что нового?", number=16, user=7)
        ask["message"]["from"] = {"id": 7, "is_bot": False, "first_name": "Друг"}
        bot.handle(ask)
        self.assertIn("Масек", fake.kwargs["participants"])
        self.assertIn("Друг", fake.kwargs["participants"])


class OfflineLearningTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.api = FakeApi()
        self.bot = Bot(self.api, State(Path(folder.name) / "state.json"),
                       "BubenBot", {CHAT}, clock=lambda: 0.0, now=lambda: 1000)
        self.bot.responses.llm = None
        self.group_id = make_group_id(CHAT)

    def human_question_answer(self):
        question = update("Когда встреча?", number=1, user=2)
        question["message"]["from"] = {"id": 2, "is_bot": False, "first_name": "Аня"}
        self.bot.handle(question)
        answer = update("В пятницу в 19:00", number=2, user=3, reply_to_message={
            "message_id": 1,
            "from": {"id": 2, "is_bot": False, "first_name": "Аня"},
            "text": "Когда встреча?",
        })
        answer["message"]["from"] = {"id": 3, "is_bot": False, "first_name": "Борис"}
        self.bot.handle(answer)

    def test_offline_learns_explicit_human_reply_and_answers_similar_question(self):
        self.human_question_answer()
        learned = self.bot.repository.get_learned_replies(self.group_id)
        self.assertEqual(len(learned), 1)
        self.assertEqual(learned[0]["reply"], "В пятницу в 19:00")

        ask = update("Бубен, когда встреча?", number=3, user=4)
        ask["message"]["from"] = {"id": 4, "is_bot": False, "first_name": "Вера"}
        with patch("group_intelligence.bot.core.random.random", return_value=0.99):
            self.bot.handle(ask)
        self.assertEqual(self.api.sent[-1], "В пятницу в 19:00")
        progress = self.bot.repository.get_learning_progress(self.group_id)
        self.assertEqual(progress["learned_replies"], 1)
        self.assertGreaterEqual(progress["local_answers"], 1)
        self.assertGreaterEqual(progress["unique_words"], 2)

    def test_forget_me_removes_offline_learned_reply_contribution(self):
        self.human_question_answer()
        self.assertNotEqual(self.bot.repository.get_learned_replies(self.group_id), [])
        forget = update("/forget_me", number=3, user=3)
        forget["message"]["from"] = {"id": 3, "is_bot": False, "first_name": "Борис"}
        self.bot.handle(forget)
        self.assertEqual(self.bot.repository.get_learned_replies(self.group_id), [])
        self.assertEqual(
            self.bot.repository.get_learning_progress(self.group_id)["learned_replies"], 0
        )

    def test_edited_message_replaces_its_word_contribution(self):
        first = update("Завтра кофе", number=1, user=5)
        self.bot.handle(first)
        edited = update("Завтра чай", number=1, user=5, kind="edited_message")
        self.bot.handle(edited)
        words = {item["word"]: item for item in
                 self.bot.repository.get_group_words(self.group_id)}
        self.assertNotIn("кофе", words)
        self.assertEqual(words["завтра"]["occurrences"], 1)
        self.assertEqual(words["чай"]["category"], "еда и напитки")

    def test_words_command_uses_durable_word_ledger_after_edit(self):
        self.bot.handle(update("Завтра кофе", number=1, user=5))
        self.bot.handle(update("Завтра чай", number=1, user=5, kind="edited_message"))
        self.bot.handle(update("/words", number=2, user=5))
        answer = self.api.sent[-1]
        self.assertIn("чай", answer)
        self.assertIn("завтра", answer)
        self.assertNotIn("кофе", answer)
        self.bot.handle(update("/word кофе", number=3, user=5))
        self.assertIn("пока не встречалось", self.api.sent[-1])

    def test_progress_command_reports_offline_learning_without_groq(self):
        self.human_question_answer()
        progress = update("/progress", number=3, user=4)
        progress["message"]["from"] = {"id": 4, "is_bot": False, "first_name": "Вера"}
        self.bot.handle(progress)
        answer = self.api.sent[-1]
        self.assertIn("Прогресс обучения", answer)
        self.assertIn("Выученные пары", answer)
        self.assertIn("работают без Groq", answer)
        self.assertIn("Словарь слов", answer)

    def test_teacher_queue_is_not_filled_when_groq_worker_is_disabled(self):
        queued = []
        self.bot.repository.enqueue_teacher_message = lambda *args, **kwargs: (
            queued.append(args) or True
        )
        self.bot.queue_for_teacher = False
        self.human_question_answer()
        ask = update("Бубен, привет", number=3, user=4)
        self.bot.handle(ask)
        self.assertEqual(queued, [])
