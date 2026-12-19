import tempfile
import unittest
from pathlib import Path

from group_intelligence.memory import InMemoryMessageRepository
from group_intelligence.bot.core import Bot
from group_intelligence.bot.state import State
from group_intelligence.ids import make_group_id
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
