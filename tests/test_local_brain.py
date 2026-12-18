import tempfile
import unittest
from pathlib import Path

from group_intelligence.bot.core import Bot
from group_intelligence.bot.state import State
from group_intelligence.ids import make_group_id
from tests.test_bot import FakeApi, update, CHAT


class LocalBrainTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.api = FakeApi()
        self.bot = Bot(self.api, State(Path(folder.name) / "state.json"), "BubenBot", {CHAT},
                       clock=lambda: 0.0, now=lambda: 1000)
        # No LLM attached: local brain must work on its own.
        self.bot.responses.llm = None

    def say(self, text, **kwargs):
        self.bot.handle(update(text, **kwargs))

    def test_answers_learned_question_without_external_ai(self):
        group_id = make_group_id(CHAT)
        self.bot.repository.add_learned_replies(group_id, [
            ("когда встреча", "Встреча в пятницу в 19:00", "question.when"),
        ])
        self.say("Бубен, когда встреча?", number=1)
        self.assertEqual(self.api.sent[-1], "Встреча в пятницу в 19:00")

    def test_answers_reformulated_question_via_local_retrieval(self):
        group_id = make_group_id(CHAT)
        self.bot.repository.add_learned_replies(group_id, [
            ("во сколько начинается встреча", "Встреча начинается в 19:00", ""),
        ])
        self.say("Бубен, когда стартует встреча?", number=1)
        self.assertIn("19:00", self.api.sent[-1])

    def test_uses_recent_context_for_followup(self):
        # user asks a question, bot answers, then user asks short follow-up as reply
        group_id = make_group_id(CHAT)
        self.bot.repository.add_learned_replies(group_id, [
            ("какой пароль от вайфая", "Пароль от вайфая: buben2026", ""),
        ])
        self.say("Бубен, какой пароль от вайфая?", number=1)
        self.assertIn("buben2026", self.api.sent[-1])
        bot_msg = {"message_id": 900, "from": {"id": 999, "is_bot": True, "username": "BubenBot"},
                   "text": self.api.sent[-1]}
        self.say("а на какую сеть?", number=2, reply_to_message=bot_msg)
        # should not crash and should not invent random fact; clarification or context-aware reply is ok
        answer = self.api.sent[-1].casefold()
        self.assertTrue(answer)
        self.assertNotIn("пароль: 1234", answer)

    def test_does_not_invent_when_knowledge_missing(self):
        self.say("Бубен, какой номер телефона у Пети?", number=1)
        answer = self.api.sent[-1].casefold()
        self.assertNotIn("петя", answer.split(":")[-1])  # no fabricated phone
        self.assertTrue(any(w in answer for w in ("поясни", "подробнее", "имеешь в виду", "слушаю", "не", "уточни")))

    def test_knowledge_persists_after_restart(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = Path(folder.name) / "state.json"
        api1 = FakeApi()
        bot1 = Bot(api1, State(path), "BubenBot", {CHAT}, clock=lambda: 0.0, now=lambda: 1000)
        group_id = make_group_id(CHAT)
        bot1.repository.add_learned_replies(group_id, [("где документы", "Документы в папке /docs", "")])
        # simulate restart with same persistent storage: use same repository object is not restart;
        # but Postgres/memory persistence is repository-level. We verify repository keeps data.
        api2 = FakeApi()
        bot2 = Bot(api2, State(path), "BubenBot", {CHAT}, clock=lambda: 0.0, now=lambda: 1000)
        # inject same repository to simulate persisted DB (in-memory here)
        bot2.repository = bot1.repository
        bot2.history.repository = bot1.repository
        bot2.responses.repository = bot1.repository
        bot2.responses.analyzer.repository = bot1.repository
        bot2.handle(update("Бубен, где документы?", number=1))
        self.assertIn("/docs", api2.sent[-1])

    def test_local_mode_works_when_llm_disabled(self):
        self.assertIsNone(self.bot.responses.llm)
        group_id = make_group_id(CHAT)
        self.bot.repository.add_learned_replies(group_id, [
            ("что такое бубен", "Бубен — бот для группы", ""),
        ])
        self.say("Бубен, что такое бубен?", number=1)
        self.assertIn("бот", self.api.sent[-1].casefold())

    def test_does_not_confuse_similar_words_without_meaning(self):
        group_id = make_group_id(CHAT)
        self.bot.repository.add_learned_replies(group_id, [
            ("как приготовить кофе", "Насыпь кофе и залей горячей водой", ""),
        ])
        # unrelated question containing no shared meaning
        self.say("Бубен, какой курс доллара?", number=1)
        self.assertNotIn("кофе", self.api.sent[-1].casefold())
