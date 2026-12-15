import io
import json
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError

from group_intelligence.bot.__main__ import poll
from group_intelligence.bot.api import ApiError, BotApi
from group_intelligence.bot.core import COMMANDS, DEFAULT_NAMES, Bot, mentions_name
from group_intelligence.bot.state import State
from group_intelligence.ids import make_group_id

CHAT = -1000000000123
HELLO = "О, привет 🙂 Что у вас нового?"
HELLO_RESPONSES = {HELLO, "О, здорово, привет! Как сам? 😄", "Привет-привет 🙂 Что происходит?"}


class FakeApi:
    def __init__(self):
        self.sent, self.sent_params, self.admins, self.updates = [], [], {1}, []
        self.file_content = b""

    def download_file(self, file_id, max_bytes=20 * 1024 * 1024):
        if len(self.file_content) > max_bytes:
            raise ValueError("too large")
        return self.file_content

    def call(self, method, params=None, timeout=20):
        if method == "sendMessage":
            self.sent.append(params["text"])
            self.sent_params.append(params)
            return {
                "message_id": 800 + len(self.sent),
                "date": 1000,
                "chat": {"id": params["chat_id"], "type": "supergroup"},
                "from": {"id": 999, "is_bot": True, "username": "BubenBot"},
                "text": params["text"],
            }
        if method == "getChatMember":
            status = "administrator" if params["user_id"] in self.admins else "member"
            return {"status": status}
        return self.updates if method == "getUpdates" else {}


def update(text, user=2, number=1, chat=CHAT, date=1000, kind="message", **extra):
    payload = {
        "message_id": number, "date": date, "chat": {"id": chat, "type": "supergroup"}, "text": text,
        "from": {"id": user, "is_bot": False, "first_name": f"U{user}"}, **extra
    }
    if kind == "edited_message":
        payload["edit_date"] = date + 1
    return {"update_id": number, kind: payload}


class BotTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "state.json"
        self.api, self.time = FakeApi(), 0.0
        self.bot = Bot(self.api, State(self.path), "BubenBot", {CHAT},
                       clock=lambda: self.time, now=lambda: 1000)

    def say(self, text, **kwargs):
        self.bot.handle(update(text, **kwargs))
        self.time += 60

    def stored(self):
        return list(self.bot.repository.iter_messages(make_group_id(CHAT)))

    def test_name_forms_and_boundaries(self):
        for text in ("Бубен, привет", "эй БУБНА!", "скажи бубну"):
            self.assertTrue(mentions_name(text, DEFAULT_NAMES), text)
        for text in ("бубенчик", "забубен", "привет"):
            self.assertFalse(mentions_name(text, DEFAULT_NAMES), text)

    def test_replies_to_name_even_when_messages_are_sent_quickly(self):
        self.bot.handle(update("Бубен, привет"))
        self.bot.handle(update("Бубен, привет", number=2))
        normalized = {
            reply.removeprefix("U2, ").casefold() for reply in self.api.sent
        }
        self.assertTrue(normalized.issubset({reply.casefold() for reply in HELLO_RESPONSES}))

    def test_no_reply_to_old_or_edited_or_bot_messages(self):
        self.say("бубен", date=1)
        self.say("бубен", number=2, kind="edited_message")
        self.bot.handle({"update_id": 3, "message": {
            "message_id": 3, "date": 1000, "chat": {"id": CHAT, "type": "supergroup"}, "text": "бубен",
            "from": {"id": 9, "is_bot": True}}})
        self.assertEqual(self.api.sent, [])

    def test_private_start_shows_add_to_group_button_but_private_chat_is_not_analyzed(self):
        incoming = update("/start", number=1)
        incoming["message"]["chat"]["type"] = "private"
        self.bot.handle(incoming)
        self.assertIn("можно добавить в любую группу", self.api.sent[0])
        markup = self.api.sent_params[0]["reply_markup"]
        self.assertEqual(markup["inline_keyboard"][0][0]["text"], "Добавить Бубена в группу")
        self.assertEqual(markup["inline_keyboard"][0][0]["url"],
                         "https://t.me/bubenbot?startgroup=true")
        self.bot.handle(update("просто личное сообщение", chat=5))
        self.assertEqual(len(self.api.sent), 1)
        self.assertEqual(self.stored(), [])

    def test_any_group_is_accepted_without_allowlist(self):
        self.say("обычное сообщение", chat=5)
        self.assertEqual(self.api.sent, [])
        messages = list(self.bot.repository.iter_messages(make_group_id(5)))
        self.assertEqual(len(messages), 1)
        self.say("Бубен, привет", chat=5, number=2)
        self.assertIn(self.api.sent[-1], HELLO_RESPONSES)
        self.assertEqual(len(self.api.sent), 1)

    def test_help_and_commands_for_other_bots(self):
        self.say("/help@OtherBot")
        self.assertEqual(self.api.sent, [])
        self.say("/help@BubenBot")
        self.assertIn("/forget_me", self.api.sent[0])

    def test_start_and_help_remain_and_unused_commands_are_removed(self):
        commands = {command for command, _ in COMMANDS}
        self.assertIn("start", commands)
        self.assertIn("help", commands)
        self.assertTrue({"pause", "resume", "name"}.isdisjoint(commands))
        self.say("/pause", user=1)
        self.say("/resume", user=1)
        self.say("/name Боб Боба", user=1)
        self.assertEqual(self.api.sent, [])
        self.assertNotIn(CHAT, self.bot.state.paused)
        self.assertEqual(self.bot.state.names, {})
        self.say("/start", number=4)
        self.assertIn("/help", self.api.sent[-1])
        self.assertNotIn("/pause", self.api.sent[-1])
        self.assertNotIn("/resume", self.api.sent[-1])
        self.assertNotIn("/name", self.api.sent[-1])

    def test_search_stats_status_follow_edits(self):
        self.say("старое слово", number=1)
        self.say("новое слово", number=1, kind="edited_message")
        self.say("/search слово", number=2)
        self.assertEqual(self.api.sent[-1], "U2: новое слово")
        self.say("/stats", number=3)
        self.assertIn("U2: 1", self.api.sent[-1])
        self.say("/status", number=4)
        self.assertIn("В истории: 1", self.api.sent[-1])

    def test_forget_me(self):
        self.say("мои данные", number=1)
        self.say("/forget_me", number=2)
        self.say("ещё", number=3)
        self.assertEqual(self.stored(), [])
        self.assertIn(2, State(self.path).opted_out)
        self.say("/remember_me", number=4)
        self.say("снова", number=5)
        self.assertEqual(len(self.stored()), 1)

    def test_group_messages_are_copied_into_a_categorized_word_dictionary(self):
        self.say("Завтра куплю кофе и потом пойду гулять", number=1)
        words = self.bot.repository.get_group_words(make_group_id(CHAT))
        categories = {item["word"]: item["category"] for item in words}
        self.assertEqual(categories["завтра"], "время")
        self.assertEqual(categories["кофе"], "еда и напитки")
        self.assertEqual(categories["куплю"], "деньги и покупки")

    def test_forget_me_removes_only_the_users_word_contribution(self):
        self.say("Завтра кофе", user=2, number=1)
        self.say("Завтра работа", user=3, number=2)
        before = self.bot.repository.get_group_words(make_group_id(CHAT), word="завтра")
        self.assertEqual(before[0]["occurrences"], 2)
        self.say("/forget_me", user=2, number=3)
        after = self.bot.repository.get_group_words(make_group_id(CHAT), word="завтра")
        self.assertEqual(after[0]["occurrences"], 1)
        self.assertEqual(
            self.bot.repository.get_group_words(make_group_id(CHAT), word="кофе"),
            [],
        )

    def test_word_command_researches_the_current_group_history(self):
        self.say("Завтра куплю кофе", number=1)
        self.say("/word кофе", number=2)
        self.assertIn("Исследование слова «кофе»", self.api.sent[-1])
        self.assertIn("еда и напитки", self.api.sent[-1])
        self.assertIn("1 сообщениях", self.api.sent[-1])

    def test_unknown_direct_message_gets_a_word_anchored_reply_not_a_refusal(self):
        self.say("Бубен, космос", number=1)
        self.assertTrue(any(word in self.api.sent[-1].casefold() for word in ("поясни", "подробнее", "имеешь в виду", "слушаю")))
        self.assertNotIn("Не совсем понял", self.api.sent[-1])
        self.assertNotIn("не смогу ответить", self.api.sent[-1].casefold())

    def test_added_everyday_phrase_uses_its_own_intent(self):
        self.say("Бубен, го гулять", number=1)
        self.assertIn("Куда двигаемся", self.api.sent[-1])

    def test_bot_recognizes_curated_russian_chat_phrases(self):
        self.say("Бубен, че делаешь?")
        self.assertIn("общаюсь, наблюдаю за движухой", self.api.sent[-1])
        self.say("Бубен, ну че как дела?")
        self.assertTrue(any(word in self.api.sent[-1].casefold() for word in ("у тебя", "рад слышать", "спасибо", "как сам")))
        self.say("Бубен, что за дела?")
        self.assertIn("А что случилось", self.api.sent[-1])

    def test_bot_does_not_interrupt_ordinary_conversation(self):
        for number, text in enumerate(("Привет", "Как дела?", "как чувства?", "Кто сегодня придёт?"), 1):
            self.say(text, number=number)
        self.assertEqual(self.api.sent, [])
        # Silent observation must still save messages and learn vocabulary.
        self.assertEqual(len(self.stored()), 4)
        self.assertTrue(self.bot.repository.get_group_words(make_group_id(CHAT)))

    def test_quoted_bot_name_does_not_trigger_a_reply(self):
        self.say("Петя написал: «Бубен, ответь ему»", number=1)
        self.assertEqual(self.api.sent, [])
        # A forwarded post is read and learned from, but is not an address.
        forwarded = update("Бубен, посмотри сюда", number=2)
        forwarded["message"]["forward_origin"] = {
            "type": "user", "sender_user": {"id": 77, "is_bot": False}
        }
        self.bot.handle(forwarded)
        self.assertEqual(self.api.sent, [])
        self.assertEqual(len(self.stored()), 2)

    def test_direct_bot_username_mention_triggers_a_reply(self):
        self.say("@BubenBot, глянь сюда", number=1)
        self.assertEqual(len(self.api.sent), 1)

    def test_bot_sometimes_addresses_user_by_telegram_first_name(self):
        from unittest.mock import patch

        incoming = update("Бубен, привет", number=1)
        incoming["message"]["from"]["first_name"] = "Диля"
        with patch("group_intelligence.bot.core.random.random", return_value=0.0):
            self.bot.handle(incoming)
        self.assertTrue(self.api.sent[-1].startswith("Диля, "))

    def test_bot_does_not_force_name_into_every_reply(self):
        from unittest.mock import patch

        incoming = update("Бубен, привет", number=1)
        incoming["message"]["from"]["first_name"] = "Диля"
        with patch("group_intelligence.bot.core.random.random", return_value=0.99):
            self.bot.handle(incoming)
        self.assertFalse(self.api.sent[-1].startswith("Диля, "))

    def test_bot_ignores_invalid_or_missing_telegram_first_name(self):
        from unittest.mock import patch

        incoming = update("Бубен, привет", number=1)
        incoming["message"]["from"]["first_name"] = "   "
        with patch("group_intelligence.bot.core.random.random", return_value=0.0):
            self.bot.handle(incoming)
        self.assertFalse(self.api.sent[-1].startswith(", "))

    def test_delivered_bot_reply_is_saved_in_history(self):
        self.say("Бубен, привет", number=1)
        messages = self.stored()
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[0].text, "Бубен, привет")
        self.assertEqual(messages[1].text, self.api.sent[-1])
        self.assertEqual(messages[1].author_name, "")
        self.assertEqual(messages[1].reply_to_telegram_message_id, 1)

    def test_bot_answers_when_user_replies_to_its_message_without_waiting(self):
        self.bot.handle(update("Бубен, привет", number=1))
        sent_message = {"message_id": 900, "from": {
            "id": 999, "is_bot": True, "username": "BubenBot"
        }}
        self.bot.handle(update("А у тебя?", number=2, reply_to_message=sent_message))
        self.assertEqual(len(self.api.sent), 2)

    def test_reply_to_bot_uses_followup_context_instead_of_word_research(self):
        self.bot.handle(update("Бубен, привет", number=1))
        bot_message = {"message_id": 900, "from": {
            "id": 999, "is_bot": True, "username": "BubenBot"
        }, "text": "Да нормально всё 😁 А у вас как дела?"}
        self.bot.handle(update("Нормально", number=2, reply_to_message=bot_message))
        self.assertTrue(any(word in self.api.sent[-1].casefold() for word in ("рад", "хорошо", "понял", "ясно", "ладно")))
        self.assertNotIn("Зацепился за", self.api.sent[-1])
        self.assertNotIn("Исследование слова", self.api.sent[-1])

        followup = {"message_id": 901, "from": {
            "id": 999, "is_bot": True, "username": "BubenBot"
        }, "text": "Зацепился за слово. Расскажи подробнее"}
        self.bot.handle(update("Нормально дела", number=3, reply_to_message=followup))
        self.assertNotIn("Зацепился за", self.api.sent[-1])
        self.assertNotIn("Исследование слова", self.api.sent[-1])

    def test_reply_to_bot_does_not_repeat_generic_continue_fallback(self):
        parent = {"message_id": 920, "from": {
            "id": 999, "is_bot": True, "username": "BubenBot"
        }, "text": "Понял тебя 🙂 Продолжай."}
        self.bot.handle(update("Как дела?", number=1, reply_to_message=parent))
        first = self.api.sent[-1]
        self.assertTrue(any(word in first.casefold() for word in ("нормально", "спокойно", "потихоньку")))
        self.assertNotEqual(first, "Понял тебя 🙂 Продолжай.")

        parent = {"message_id": 921, "from": {
            "id": 999, "is_bot": True, "username": "BubenBot"
        }, "text": first}
        self.bot.handle(update("Че", number=2, reply_to_message=parent))
        second = self.api.sent[-1]
        self.assertNotEqual(second, first)
        self.assertNotIn("Продолжай.", second)

        parent = {"message_id": 922, "from": {
            "id": 999, "is_bot": True, "username": "BubenBot"
        }, "text": "Понял тебя 🙂 Продолжай."}
        self.bot.handle(update("Что продолжать?", number=3, reply_to_message=parent))
        self.assertIn("неудачно выразился", self.api.sent[-1].casefold())

    def test_reply_to_bot_short_answer_bypasses_lexicon_and_word_fallback(self):
        self.bot.handle(update("Бубен, привет", number=1))
        bot_message = {"message_id": 910, "from": {
            "id": 999, "is_bot": True, "username": "BubenBot"
        }, "text": "А у вас как дела?"}
        self.bot.handle(update("Нормально", number=2, reply_to_message=bot_message))
        answer = self.api.sent[-1]
        self.assertNotIn("Зацепился", answer)
        self.assertNotIn("Исследование слова", answer)
        self.assertTrue(any(word in answer.casefold() for word in ("отлично", "понял", "ясно", "ладно", "рад", "нормально")))

    def test_question_to_another_person_does_not_trigger_buben_even_as_reply(self):
        other_person_message = {"message_id": 700, "from": {
            "id": 77, "is_bot": False, "first_name": "Друг"
        }, "text": "Я сегодня устал"}
        self.bot.handle(update("Как чувства?", number=1, reply_to_message=other_person_message))
        self.assertEqual(self.api.sent, [])
        self.assertEqual(len(self.stored()), 1)

    def test_testbot_button_accepts_only_txt_and_learns_group_replies(self):
        self.say("/testbot", user=1)
        self.assertIn("Прикрепить TXT", self.api.sent_params[-1]["reply_markup"]["inline_keyboard"][0][0]["text"])
        self.bot.handle({"update_id": 20, "callback_query": {
            "id": "cb-1", "data": "buben_testbot_upload",
            "from": {"id": 1, "is_bot": False},
            "message": {"message_id": 20, "chat": {"id": CHAT, "type": "supergroup"}}
        }})
        self.assertIn((CHAT, 1), self.bot.pending_txt)
        self.api.file_content = "Привет\nЗдравствуй, дружище\nКак дела?\nВсё отлично".encode()
        incoming = update("", user=1, number=21)
        incoming["message"].pop("text")
        incoming["message"]["document"] = {
            "file_id": "txt-1", "file_name": "training.txt",
            "file_size": len(self.api.file_content)
        }
        self.bot.handle(incoming)
        examples = self.bot.repository.get_learned_replies(make_group_id(CHAT))
        self.assertEqual(len(examples), 3)
        self.assertIn(("Здравствуй, дружище", "Как дела?"), {
            (item["prompt"], item["reply"]) for item in examples
        })
        self.assertIn(("Как дела?", "Всё отлично"), {
            (item["prompt"], item["reply"]) for item in examples
        })
        # Generic one-word prompts are intentionally excluded from learned templates.
        self.assertIn(self.bot.responses.respond(CHAT, "Привет", DEFAULT_NAMES), HELLO_RESPONSES)
        self.assertNotIn((CHAT, 1), self.bot.pending_txt)

    def test_reuploading_same_training_txt_does_not_inflate_occurrences(self):
        self.say("/testbot", user=1)
        self.bot.handle({"update_id": 40, "callback_query": {
            "id": "cb-40", "data": "buben_testbot_upload",
            "from": {"id": 1, "is_bot": False},
            "message": {"message_id": 40, "chat": {"id": CHAT, "type": "supergroup"}}
        }})
        self.api.file_content = b"Prompt with detail" + bytes([10]) + b"A useful reply" + bytes([10])
        incoming = update("", user=1, number=41)
        incoming["message"].pop("text")
        incoming["message"]["document"] = {
            "file_id": "txt-repeat-1", "file_name": "repeat.txt",
            "file_size": len(self.api.file_content)
        }
        self.bot.handle(incoming)
        before = self.bot.repository.get_learned_replies(make_group_id(CHAT))
        self.say("/testbot", user=1, number=42)
        self.bot.handle({"update_id": 43, "callback_query": {
            "id": "cb-43", "data": "buben_testbot_upload",
            "from": {"id": 1, "is_bot": False},
            "message": {"message_id": 43, "chat": {"id": CHAT, "type": "supergroup"}}
        }})
        incoming = update("", user=1, number=44)
        incoming["message"].pop("text")
        incoming["message"]["document"] = {
            "file_id": "txt-repeat-2", "file_name": "repeat.txt",
            "file_size": len(self.api.file_content)
        }
        self.bot.handle(incoming)
        after = self.bot.repository.get_learned_replies(make_group_id(CHAT))
        self.assertEqual(
            {(x["prompt"], x["reply"], x["occurrences"]) for x in before},
            {(x["prompt"], x["reply"], x["occurrences"]) for x in after},
        )
        self.assertIn("уже загружался", self.api.sent[-1])

    def test_explicit_reply_is_not_used_as_a_cross_group_reply_template(self):
        self.say("Сегодня дождь", number=1, reply_to_message={
            "message_id": 77,
            "from": {"id": 8, "is_bot": False, "first_name": "Other"},
            "text": "Какая сегодня погода?"
        })
        other_group = CHAT - 100
        # Cross-group examples are stored for shared knowledge, but are not
        # exposed as direct reply templates in another chat.
        first = self.bot.responses.respond(other_group, "Какая сегодня погода?", DEFAULT_NAMES)
        self.assertNotEqual(first, "Сегодня дождь")
        self.assertNotIn("Здравствуй", first)
        self.bot.history.forget_user(CHAT, 2)
        second = self.bot.responses.respond(other_group, "Какая сегодня погода?", DEFAULT_NAMES)
        self.assertNotEqual(second, "Сегодня дождь")
        self.assertNotIn("Здравствуй", second)

    def test_testbot_does_not_read_non_txt_documents(self):
        self.say("/testbot", user=1)
        self.bot.handle({"update_id": 30, "callback_query": {
            "id": "cb-2", "data": "buben_testbot_upload",
            "from": {"id": 1, "is_bot": False},
            "message": {"message_id": 30, "chat": {"id": CHAT, "type": "supergroup"}}
        }})
        incoming = update("", user=1, number=31)
        incoming["message"].pop("text")
        incoming["message"]["document"] = {
            "file_id": "json-1", "file_name": "training.json", "file_size": 20
        }
        self.bot.handle(incoming)
        self.assertEqual(self.api.file_content, b"")
        self.assertIn("Другие форматы я не читаю", self.api.sent[-1])

    def test_understoodwhat_reports_group_knowledge(self):
        self.say("обычное сообщение", number=1)
        self.say("/Understoodwhat", number=2)
        self.assertIn("Вот что я узнал", self.api.sent[-1])
        self.assertIn("1 сообщений", self.api.sent[-1])
    def test_bot_answers_deterministic_history_questions(self):
        self.say("мы обсуждали погоду сегодня", number=1)
        self.say("завтра будет дождь и погода холодная", number=2)
        self.say("Бубен, сколько сообщений?", number=3)
        self.assertIn("В чате уже 3 сообщений", self.api.sent[-1])
        self.say("Бубен, найди погода", number=4)
        self.assertIn("Нашёл 2 совпадений", self.api.sent[-1])

    def test_service_events_are_stored_as_service_messages(self):
        incoming = update("", number=1)
        incoming["message"].pop("text")
        incoming["message"]["new_chat_members"] = [
            {"id": 3, "is_bot": False, "first_name": "New member"}
        ]
        self.bot.handle(incoming)

        messages = self.stored()
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].message_type.value, "service")
        self.assertEqual(messages[0].service_action, "new_chat_members")
        self.assertEqual(self.api.sent, [])

    def test_media_only_messages_are_stored_without_triggering_a_reply(self):
        incoming = update("", number=1)
        incoming["message"].pop("text")
        incoming["message"]["photo"] = [{"file_id": "photo-1", "file_unique_id": "unique-1"}]
        self.bot.handle(incoming)

        messages = self.stored()
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0].message_type.value, "media")
        self.assertEqual(messages[0].text, "")
        self.assertEqual(self.api.sent, [])

    def test_admin_can_import_matching_telegram_desktop_json(self):
        self.api.file_content = json.dumps({
            "name": "test group", "type": "private_supergroup", "id": 123,
            "messages": [{
                "id": 77, "type": "message", "date": "2026-01-01T10:00:00Z",
                "from": "Archive User", "from_id": "user88", "text": "архивное сообщение"
            }]
        }).encode()
        incoming = update("/import", user=1, number=9)
        incoming["message"]["caption"] = "/import"
        incoming["message"].pop("text")
        incoming["message"]["document"] = {
            "file_id": "file-1", "file_name": "result.json",
            "file_size": len(self.api.file_content)
        }
        self.bot.handle(incoming)
        self.assertIn("Импорт завершён", self.api.sent[-1])
        self.assertEqual(self.stored()[0].text, "архивное сообщение")

    def test_bad_update_does_not_stop_polling(self):
        self.api.updates = [{"update_id": 7, "message": {"bad": 1}},
                            update("Бубен, привет", number=8)]
        with self.assertLogs("group_intelligence.bot", "ERROR"):
            self.assertEqual(poll(self.api, self.bot, 0), 9)
        self.assertEqual(len(self.api.sent), 1)
        self.assertIn(self.api.sent[0], HELLO_RESPONSES)


class ApiTests(unittest.TestCase):
    def test_download_file_is_bounded(self):
        calls = []
        def opener(request, timeout):
            calls.append(request.full_url)
            if request.full_url.endswith("/getFile"):
                return io.BytesIO(json.dumps({
                    "ok": True, "result": {"file_path": "documents/export.json", "file_size": 3}
                }).encode())
            return io.BytesIO(b"abc")
        api = BotApi("TOKEN", opener)
        self.assertEqual(api.download_file("file-id", max_bytes=3), b"abc")
        self.assertIn("/file/botTOKEN/documents/export.json", calls[-1])
        with self.assertRaises(ValueError):
            api.download_file("file-id", max_bytes=2)

    def test_error_has_retry_and_no_token(self):
        def opener(request, timeout):
            body = io.BytesIO(json.dumps({"parameters": {"retry_after": 3}}).encode())
            raise HTTPError(request.full_url, 429, "limit", {}, body)
        with self.assertRaises(ApiError) as caught:
            BotApi("SECRET", opener).call("getMe")
        self.assertEqual((caught.exception.code, caught.exception.retry_after), (429, 3))
        self.assertNotIn("SECRET", str(caught.exception))
