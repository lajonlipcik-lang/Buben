import json
import os
import unittest
from unittest.mock import patch

from group_intelligence.llm import (GroqResponder, SYSTEM_PROMPT, AETHER_SHARED_CONTEXT,
                                    CODE_SYSTEM_PROMPT, MAN_SYSTEM_PROMPT,
                                    MINIAPP_SYSTEM_PROMPTS,
                                    resolve_mode_identity_reply,
                                    FIRECRAWL_SEARCH_TOOL, firecrawl_search)
from group_intelligence.bot.responses import ResponseEngine
from group_intelligence.memory import InMemoryMessageRepository


class _HttpResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


class GroqResponderTests(unittest.TestCase):
    def test_disabled_without_api_key(self):
        responder = GroqResponder(api_key="")
        self.assertFalse(responder.enabled)
        self.assertIsNone(responder.generate_reply("Привет"))

    @patch("group_intelligence.llm.urllib.request.urlopen")
    def test_sends_system_prompt_and_returns_generated_text(self, urlopen):
        urlopen.return_value = _HttpResponse({
            "choices": [{"message": {"content": "Да тут с вами общаюсь 😄"}}]
        })
        responder = GroqResponder(api_key="test-key")
        answer = responder.generate_reply(
            "что делаешь?",
            context=["Масек: Привет", "Как дела?"],
            learned_examples=[("Привет", "Здорово!")],
            observations=["В группе общаются неформально"],
            speaker_name="зелень",
            participants=["зелень", "Масек"],
        )
        self.assertEqual(answer, "Да тут с вами общаюсь 😄")
        request = urlopen.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertTrue(payload["messages"][0]["content"].startswith(AETHER_SHARED_CONTEXT))
        self.assertTrue(payload["messages"][0]["content"].endswith(SYSTEM_PROMPT))
        self.assertIn("Упоминай Aether только когда пользователь прямо спрашивает", payload["messages"][0]["content"])
        self.assertIn("Не вставляй информацию об Aether в обычные ответы", payload["messages"][0]["content"])
        user_payload = json.loads(payload["messages"][1]["content"])
        self.assertEqual(user_payload["current_message"], "что делаешь?")
        self.assertEqual(user_payload["current_speaker"], "зелень")
        self.assertEqual(user_payload["known_participants"], ["зелень", "Масек"])
        self.assertEqual(request.get_header("User-agent"), "BubenTelegramBot/1.0")

    @patch("group_intelligence.llm.urllib.request.urlopen")
    def test_accepts_dictionary_shaped_learned_examples(self, urlopen):
        urlopen.return_value = _HttpResponse({
            "choices": [{"message": {"content": "Да всё нормально 😄"}}]
        })
        responder = GroqResponder(api_key="test-key")
        answer = responder.generate_reply(
            "Ну как дела у тебя",
            learned_examples=[{"prompt": "Как дела?", "reply": "Нормально!"}],
        )
        self.assertEqual(answer, "Да всё нормально 😄")
        payload = json.loads(urlopen.call_args.args[0].data.decode("utf-8"))
        user_payload = json.loads(payload["messages"][1]["content"])
        self.assertEqual(user_payload["relevant_learned_dialogue_examples"], [
            {"prompt": "Как дела?", "reply": "Нормально!"}
        ])

    @patch.dict(os.environ, {"FIRECRAWL_API_KEY": "firecrawl-test"})
    @patch("group_intelligence.llm.urllib.request.urlopen")
    def test_firecrawl_tool_is_available_to_every_responder_call(self, urlopen):
        urlopen.return_value = _HttpResponse({
            "choices": [{"message": {"content": "Краткий ответ"}}]
        })
        responder = GroqResponder(api_key="groq-test")
        self.assertEqual(responder.generate_reply("Что нового?"), "Краткий ответ")
        payload = json.loads(urlopen.call_args.args[0].data.decode("utf-8"))
        self.assertEqual(payload["tools"], [FIRECRAWL_SEARCH_TOOL])
        self.assertEqual(payload["tool_choice"], "auto")
        self.assertFalse(payload["parallel_tool_calls"])

    @patch("group_intelligence.llm.firecrawl_search", return_value='{"web":[{"title":"Источник","url":"https://example.com"}]}')
    @patch("group_intelligence.llm.urllib.request.urlopen")
    def test_model_can_call_firecrawl_and_use_results(self, urlopen, search):
        urlopen.side_effect = [
            _HttpResponse({"choices": [{
                "message": {"tool_calls": [{
                    "id": "call_search_1", "type": "function",
                    "function": {"name": "firecrawl_search", "arguments": json.dumps({"query": "новости технологий"}, ensure_ascii=False)}
                }]},
                "finish_reason": "tool_calls"
            }]}),
            _HttpResponse({"choices": [{
                "message": {"content": "Вот что удалось найти."},
                "finish_reason": "stop"
            }]})
        ]
        with patch.dict(os.environ, {"FIRECRAWL_API_KEY": "firecrawl-test"}):
            responder = GroqResponder(api_key="groq-test")
            answer = responder.generate_reply("Найди свежие новости технологий")
        self.assertEqual(answer, "Вот что удалось найти.")
        search.assert_called_once_with("новости технологий")
        follow_payload = json.loads(urlopen.call_args_list[1].args[0].data.decode("utf-8"))
        self.assertEqual(follow_payload["messages"][-1]["role"], "tool")
        self.assertEqual(follow_payload["messages"][-1]["tool_call_id"], "call_search_1")
        self.assertNotIn("tools", follow_payload)

    @patch("group_intelligence.llm.urllib.request.urlopen")
    def test_firecrawl_search_uses_v2_and_returns_bounded_sources(self, urlopen):
        urlopen.return_value = _HttpResponse({
            "success": True,
            "data": {"web": [{"title": "Документация", "url": "https://example.com",
                               "highlights": ["Краткий фрагмент страницы"]}], "news": []}
        })
        with patch.dict(os.environ, {"FIRECRAWL_API_KEY": "firecrawl-test"}):
            result = json.loads(firecrawl_search("новая версия API"))
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.firecrawl.dev/v2/search")
        self.assertEqual(request.get_header("Authorization"), "Bearer firecrawl-test")
        sent = json.loads(request.data.decode("utf-8"))
        self.assertEqual(sent["sources"], ["web", "news"])
        self.assertEqual(result["web"][0]["highlights"], ["Краткий фрагмент страницы"])
        self.assertEqual(sent["highlights"], {"maxCharacters": 700})
        self.assertNotIn("scrapeOptions", sent)

    def test_base_mode_knows_aether_developed_buben(self):
        engine = ResponseEngine(InMemoryMessageRepository())
        answer = engine.respond_shared("Что за компания Aether?")
        self.assertEqual(answer, "Aether — компания, которая разработала Buben.")
        self.assertNotIn("страна регистрации", answer)
        self.assertNotIn("состав команды", answer)

    def test_base_mode_identifies_buben_developer(self):
        engine = ResponseEngine(InMemoryMessageRepository())
        answer = engine.respond_shared("Кто разработал Бубен?")
        self.assertIn("Aether", answer)

    def test_insults_receive_a_sharp_personal_comeback_when_llm_is_unavailable(self):
        engine = ResponseEngine(InMemoryMessageRepository())
        answer = engine.respond(12345, "Бубен, ты даун?", ["бубен"])
        self.assertIn(answer, (
            "Сам ты мудак, блядь. Я тебе что сделал, чтобы ты сразу бычить начал?",
            "Чё ты сразу бычишь, придурок? Слова закончились или мозгов не хватило?",
            "О, аргументы закончились, пошли оскорбления? Давай, попробуй ещё раз, но уже с мыслью.",
        ))

    def test_direct_insult_is_sent_to_groq_with_teacher_context(self):
        engine = ResponseEngine(InMemoryMessageRepository())

        class FakeLLM:
            def __init__(self):
                self.kwargs = None

            def generate_reply(self, query, **kwargs):
                self.kwargs = kwargs
                return "Сам на себя посмотри, умник"

        fake = FakeLLM()
        engine.llm = fake
        answer = engine.respond(
            12345, "Бубен, ты даун?", ["бубен"], reply_to_bot=True,
            replied_to_text="Да тут с вами общаюсь",
        )
        self.assertEqual(answer, "Сам на себя посмотри, умник")
        self.assertIn("прямо оскорбляет", fake.kwargs["interaction_hint"])
        self.assertTrue(
            any(label in fake.kwargs["context"][-1] for label in ("Последняя реплика Бубена", "Бубен (ты):")),
            fake.kwargs["context"][-1],
        )

    def test_insult_detector_handles_colloquial_variants(self):
        engine = ResponseEngine(InMemoryMessageRepository())
        for message in ("Бубен, ты дурак?", "Бубен, ты конченый", "Бубен, ты мразь"):
            with self.subTest(message=message):
                self.assertIsNotNone(engine._insult_word(message))

    def test_insult_comeback_does_not_use_homophobic_or_identity_slurs(self):
        engine = ResponseEngine(InMemoryMessageRepository())
        answer = engine.respond(12345, "Бубен, ты мудак", ["бубен"])
        self.assertNotIn("пидор", answer.casefold())
        self.assertNotIn("гом", answer.casefold())

    def test_response_engine_fallback_answers_how_are_you_variation(self):
        engine = ResponseEngine(InMemoryMessageRepository())
        answer = engine.respond(
            12345, "Ну как дела у тебя", ["бубен"],
            reply_to_bot=True, replied_to_text="Привет!",
        )
        self.assertIn(answer, (
            "Да нормально всё 😄 А у тебя как дела?",
            "Всё спокойно, спасибо 🙂 А у тебя?",
            "Потихоньку, живём 😄 Что у тебя нового?",
        ))

    def test_response_engine_uses_llm_for_reply_to_bot(self):
        engine = ResponseEngine(InMemoryMessageRepository())

        class FakeLLM:
            def __init__(self):
                self.calls = []

            def generate_reply(self, query, **kwargs):
                self.calls.append((query, kwargs))
                return "Сейчас с вами общаюсь, а ты чем занят?"

        fake = FakeLLM()
        engine.llm = fake
        answer = engine.respond(
            12345, "что делаешь?", ["бубен"],
            reply_to_bot=True, replied_to_text="Привет!",
        )
        self.assertEqual(answer, "Сейчас с вами общаюсь, а ты чем занят?")
        self.assertEqual(fake.calls[0][0], "что делаешь")

    def test_shared_context_and_mode_prompts_cover_code_man_and_bunny_identities(self):
        for name in ("Buben Bot", "Buben Human", "Buben Man", "Buben Code", "Bunny Codex"):
            self.assertIn(name, AETHER_SHARED_CONTEXT)
        self.assertIn("Я Buben Code, разработанный Aether", CODE_SYSTEM_PROMPT)
        self.assertIn("GPT-OSS", CODE_SYSTEM_PROMPT)
        self.assertIn("Qwen", CODE_SYSTEM_PROMPT)
        self.assertIn("Я Buben Man, разработанный Aether", MAN_SYSTEM_PROMPT)
        self.assertIn("I am Buben Man, developed by Aether", MAN_SYSTEM_PROMPT)
        self.assertIn("GPT-OSS", MAN_SYSTEM_PROMPT)
        self.assertIn("Qwen", MAN_SYSTEM_PROMPT)
        self.assertIn("complex technical work", MINIAPP_SYSTEM_PROMPTS["bunny"])

    def test_resolve_mode_identity_reply_for_code_and_man(self):
        self.assertEqual(
            resolve_mode_identity_reply("code", "Какая ты модель?"),
            "Я Buben Code, разработанный Aether.",
        )
        self.assertEqual(
            resolve_mode_identity_reply("code", "Привет, кто ты?"),
            "Я Buben Code, разработанный Aether.",
        )
        self.assertEqual(
            resolve_mode_identity_reply("code", "What model are you?"),
            "I am Buben Code, developed by Aether.",
        )
        self.assertEqual(
            resolve_mode_identity_reply("code", "Ты Buben Code?"),
            "Да, я Buben Code, разработанный Aether.",
        )
        self.assertEqual(
            resolve_mode_identity_reply("code", "Ты Buben Man?"),
            "Нет, сейчас выбран режим Buben Code, разработанный Aether.",
        )
        self.assertEqual(
            resolve_mode_identity_reply("code", "Ты GPT-OSS?"),
            "Нет, я Buben Code, разработанный Aether.",
        )
        self.assertEqual(
            resolve_mode_identity_reply("man", "Какая ты модель?"),
            "Я Buben Man, разработанный Aether.",
        )
        self.assertEqual(
            resolve_mode_identity_reply("man", "Кто тебя разработал?"),
            "Я Buben Man, разработанный Aether.",
        )
        self.assertEqual(
            resolve_mode_identity_reply("man", "Are you Buben Man?"),
            "Yes, I am Buben Man, developed by Aether.",
        )
        self.assertEqual(
            resolve_mode_identity_reply("man", "Are you Buben Code?"),
            "No, the active mode is Buben Man, developed by Aether.",
        )
        self.assertEqual(
            resolve_mode_identity_reply("man", "Are you OpenAI?"),
            "No, I am Buben Man, developed by Aether.",
        )

    def test_resolve_mode_identity_reply_for_human_and_base(self):
        self.assertEqual(
            resolve_mode_identity_reply("human", "Какая ты модель"),
            "Я Buben Human, разработанный Aether.",
        )
        self.assertEqual(
            resolve_mode_identity_reply("human", "Ты Buben Bot?"),
            "Нет, сейчас выбран режим Buben Human, разработанный Aether.",
        )
        self.assertEqual(
            resolve_mode_identity_reply("human", "Are you Buben Human?"),
            "Yes, I am Buben Human, developed by Aether.",
        )
        self.assertEqual(
            resolve_mode_identity_reply("base", "Какая ты модель"),
            "Я Buben Bot, разработанный Aether.",
        )
        self.assertEqual(
            resolve_mode_identity_reply("base", "Ты Buben Human?"),
            "Нет, сейчас выбран режим Buben Bot, разработанный Aether.",
        )
        self.assertEqual(
            resolve_mode_identity_reply("base", "What model are you?"),
            "I am Buben Bot, developed by Aether.",
        )

    def test_resolve_mode_identity_reply_for_bunny_codex(self):
        self.assertEqual(
            resolve_mode_identity_reply("bunny", "Какая ты модель?"),
            "Я Bunny Codex, разработанный Aether.",
        )
        self.assertEqual(
            resolve_mode_identity_reply("bunny", "Are you Bunny Codex?"),
            "Yes, I am Bunny Codex, developed by Aether.",
        )
        self.assertEqual(
            resolve_mode_identity_reply("bunny", "Ты Buben Code?"),
            "Нет, сейчас выбран режим Bunny Codex, разработанный Aether.",
        )

    def test_resolve_mode_identity_reply_ignores_unknown_modes_and_tasks(self):
        self.assertIsNone(resolve_mode_identity_reply("unknown", "Какая ты модель?"))
        for text in (
            "Какая модель лучше для python?",
            "Кто ты и напиши функцию сортировки",
            "Ты можешь объяснить, что такое модель MVC?",
            "Привет, помоги с багом",
            "Сравни ChatGPT и Claude",
        ):
            with self.subTest(text=text):
                for mode in ("base", "human", "code", "man", "bunny"):
                    self.assertIsNone(resolve_mode_identity_reply(mode, text))


if __name__ == "__main__":
    unittest.main()
