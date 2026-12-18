import io
import json
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError

from group_intelligence.bot.__main__ import poll
from group_intelligence.bot.api import ApiError, BotApi
from group_intelligence.bot.core import COMMANDS, DEFAULT_NAMES, Bot, mentions_name, parse_moderation_request
from group_intelligence.bot.state import State
from group_intelligence.ids import make_group_id

CHAT = -1000000000123
HELLO = "О, привет 🙂 Что у вас нового?"
HELLO_RESPONSES = {HELLO, "О, здорово, привет! Как сам? 😄", "Привет-привет 🙂 Что происходит?"}


class FakeApi:
    def __init__(self):
        self.sent, self.sent_params, self.admins, self.updates = [], [], {1}, []
        self.actions = []
        self.file_content = b""

    def download_file(self, file_id, max_bytes=20 * 1024 * 1024):
        if len(self.file_content) > max_bytes:
            raise ValueError("too large")
        return self.file_content

    def call(self, method, params=None, timeout=20):
        if method in {"restrictChatMember", "banChatMember", "unbanChatMember"}:
            self.actions.append((method, params))
            return True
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
            status = "member" if params["user_id"] == 999 else (
                "administrator" if params["user_id"] in self.admins else "member")
            return {"status": status}
        if method == "getChatAdministrators":
            return [{"status": "creator", "user": {"id": 1}}]
        if method == "getMe":
            return {"id": 999, "username": "BubenBot"}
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

    def test_plain_language_moderation_parser(self):
        self.assertEqual(parse_moderation_request("Кто админ?"), ("admins", ""))
        self.assertEqual(parse_moderation_request("мут 30 минут"), ("mute", "30m"))
        self.assertEqual(parse_moderation_request("замути на 2 часа"), ("mute", "2h"))
        self.assertEqual(parse_moderation_request("размуть"), ("unmute", ""))
        self.assertEqual(parse_moderation_request("забань"), ("ban", ""))
        self.assertEqual(parse_moderation_request("разбань"), ("unban", ""))
        self.assertEqual(parse_moderation_request("повысить до 3"), ("promote", "3"))
        self.assertEqual(parse_moderation_request("повысить до 4"), ("promote", "4"))
        self.assertEqual(parse_moderation_request("назначь 2 уровень"), ("promote", "2"))
        self.assertEqual(parse_moderation_request("понизить до 1"), ("promote", "1"))
        self.assertEqual(parse_moderation_request("сними роль"), ("demote", ""))
        self.assertIsNone(parse_moderation_request("привет, как дела?"))
        self.assertIsNone(parse_moderation_request("Зачем мутить?"))
        self.assertIsNone(parse_moderation_request("Зачем банить?"))
        self.assertIsNone(parse_moderation_request("Какой движок?"))
        self.assertIsNone(parse_moderation_request("Не надо банить"))
        self.assertIsNone(parse_moderation_request("Я против мута"))
        self.assertIsNone(parse_moderation_request("Он сказал: забань"))
        self.assertEqual(parse_moderation_request("Бань"), ("ban", ""))
        self.assertEqual(parse_moderation_request("Мут 10 минут"), ("mute", "10m"))
        self.assertEqual(parse_moderation_request("мут 30 минут @target_user"), ("mute", "30m"))
        self.assertEqual(parse_moderation_request("забань @target_user"), ("ban", ""))
        self.assertEqual(parse_moderation_request("повысить до 3 @target_user"), ("promote", "3"))

    def test_plain_language_mute_and_unmute_target_replied_user(self):
        message = update("мут 30 минут", user=1, reply_to_message={
            "message_id": 77, "from": {"id": 2, "first_name": "Target"}
        })
        self.bot.handle(message)
        action, params = self.api.actions[-1]
        self.assertEqual(action, "restrictChatMember")
        self.assertEqual(params["user_id"], 2)
        self.assertEqual(params["until_date"], 2800)

        message = update("размуть", user=1, number=2, reply_to_message={
            "message_id": 77, "from": {"id": 2, "first_name": "Target"}
        })
        self.bot.handle(message)
        self.assertEqual(self.api.actions[-1][1]["user_id"], 2)
        self.assertTrue(self.api.sent[-1].startswith("Мут с Target снят"))

    def test_plain_language_ban_and_unban_by_replied_user(self):
        for number, phrase, expected in ((1, "забань", "banChatMember"),
                                         (2, "разбань", "unbanChatMember")):
            message = update(phrase, user=1, number=number, reply_to_message={
                "message_id": 77, "from": {"id": 2, "first_name": "Target"}
            })
            self.bot.handle(message)
            self.assertEqual(self.api.actions[-1][0], expected)
            self.assertEqual(self.api.actions[-1][1]["user_id"], 2)

    def test_plain_language_mute_resolves_persisted_username(self):
        seen = update("Привет", user=2, number=1)
        seen["message"]["from"]["username"] = "target_user"
        self.bot.handle(seen)

        self.assertEqual(self.bot._seen_usernames[CHAT]["target_user"]["id"], 2)
        restarted = Bot(self.api, State(self.path), "BubenBot", {CHAT},
                        clock=lambda: self.time, now=lambda: 1000)
        self.assertEqual(restarted._seen_usernames[CHAT]["target_user"]["id"], 2)
        request = update("мут 30 минут @target_user", user=1, number=2)
        restarted.handle(request)
        self.assertEqual(self.api.actions[-1][0], "restrictChatMember")
        self.assertEqual(self.api.actions[-1][1]["user_id"], 2)

    def private_say(self, text="", user=1, number=100, document=None):
        message = {
            "message_id": number, "date": 1000,
            "chat": {"id": user, "type": "private"},
            "from": {"id": user, "is_bot": False, "first_name": f"U{user}"},
            "text": text,
        }
        if document is not None:
            message.pop("text")
            message["document"] = document
        self.bot.handle({"update_id": number, "message": message})

    def bind_owner_group(self, owner=1):
        self.bot.handle({"update_id": 901, "my_chat_member": {
            "chat": {"id": CHAT, "type": "supergroup", "title": "Test group"},
            "old_chat_member": {"status": "left", "user": {"id": 999, "is_bot": True}},
            "new_chat_member": {"status": "member", "user": {"id": 999, "is_bot": True}},
            "from": {"id": owner, "is_bot": False},
        }})
        return self.bot._list_owned_groups(1)[0]

    def select_owner_group(self, group, owner=1, number=905):
        self.bot.handle({"update_id": number, "callback_query": {
            "id": f"pick-{number}", "data": "buben_pick:" + group["group_id"],
            "from": {"id": owner, "is_bot": False},
            "message": {"message_id": number, "chat": {"id": owner, "type": "private"}}
        }})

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

    def test_private_start_explains_add_to_group_and_only_shows_private_controls(self):
        incoming = update("/start", number=1)
        incoming["message"]["chat"]["type"] = "private"
        self.bot.handle(incoming)
        self.assertIn("добавьте меня", self.api.sent[0].lower())
        markup = self.api.sent_params[0]["reply_markup"]
        labels = [button["text"] for row in markup["inline_keyboard"] for button in row]
        self.assertEqual(labels, ["📂 Мои группы", "📥 Импорт JSON", "🧪 Проверить TXT"])
        sent_before_plain_dm = len(self.api.sent)
        self.bot.handle(update("просто личное сообщение", chat=5))
        self.assertEqual(len(self.api.sent), sent_before_plain_dm)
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
        self.assertNotIn("bindgroup", commands)
        from group_intelligence.bot.core import PRIVATE_COMMANDS
        self.assertNotIn("bindgroup", {command for command, _ in PRIVATE_COMMANDS})
        self.assertIn("groups", {command for command, _ in PRIVATE_COMMANDS})
        self.assertIn("groups", {command for command, _ in PRIVATE_COMMANDS})
        self.assertIn("import", {command for command, _ in PRIVATE_COMMANDS})
        self.assertIn("testbot", {command for command, _ in PRIVATE_COMMANDS})
        self.assertTrue({"import", "testbot"}.isdisjoint(commands))
        self.assertTrue({"pause", "resume", "name"}.isdisjoint(commands))
        self.say("/pause", user=1)
        self.say("/resume", user=1)
        self.say("/name Боб Боба", user=1)
        self.assertEqual(self.api.sent, [])
        self.assertNotIn(CHAT, self.bot.state.paused)
        self.assertEqual(self.bot.state.names, {})
        self.say("/start", number=4)
        start_text = self.api.sent[-1]
        self.say("/help", number=5)
        help_text = self.api.sent[-1]
        self.assertNotEqual(start_text, help_text)
        self.assertIn("/help", help_text)
        self.assertNotIn("/pause", help_text)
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

    def test_testbot_is_private_owner_only_and_does_not_persist_training(self):
        group = self.bind_owner_group()
        self.private_say("/groups", user=1)
        self.assertIn("Ваши группы", self.api.sent[-1])
        self.assertEqual(self.api.sent_params[-1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"],
                         "buben_pick:" + group["group_id"])
        self.select_owner_group(group)
        self.private_say("/testbot", user=1)
        self.api.file_content = "Привет\nЗдравствуй, дружище\nКак дела?\nВсё отлично".encode()
        self.private_say(user=1, number=902, document={
            "file_id": "txt-1", "file_name": "training.txt",
            "file_size": len(self.api.file_content)
        })
        self.assertIn("Тестовый файл не сохранён", self.api.sent[-1])
        self.assertEqual(self.bot.repository.get_learned_replies(make_group_id(CHAT)), [])
        self.assertEqual(self.stored(), [])


    def test_group_roles_and_admin_list(self):
        self.bind_owner_group(owner=1)
        target = {"id": 2, "is_bot": False, "first_name": "Макс"}
        msg = update("назначь 2 уровень", user=1, number=71, reply_to_message={"from": target})
        self.bot.handle(msg)
        role = self.bot.repository.get_group_role(make_group_id(CHAT), 2)
        self.assertEqual(role["role"], 2)
        self.assertIn("✅ (Макс) назначен(а) старшим модератором [2]", self.api.sent[-1])
        self.say("Кто админ?", user=1, number=72)
        self.assertIn("Создатель", self.api.sent[-1])
        self.assertIn("Макс", self.api.sent[-1])
        self.assertIn("⭐⭐⭐⭐⭐ Создатель", self.api.sent[-1])
        self.assertIn("⭐⭐ Старший модератор", self.api.sent[-1])
        self.assertIn("🏐 Макс", self.api.sent[-1])
        self.assertNotIn("@", self.api.sent[-1])
        roster_entities = self.api.sent_params[-1].get("entities", [])
        max_entity = next(entity for entity in roster_entities
                          if entity.get("user", {}).get("id") == 2)
        max_start = max_entity["offset"]
        max_end = max_start + max_entity["length"]
        encoded = self.api.sent[-1].encode("utf-16-le")
        shown_name = encoded[max_start * 2:max_end * 2].decode("utf-16-le")
        self.assertEqual(shown_name, "Макс")
        self.assertEqual(max_entity["type"], "text_mention")

    def test_plain_language_role_assignment_uses_replied_user(self):
        self.bind_owner_group(owner=1)
        target = {"id": 2, "is_bot": False, "first_name": "Макс", "username": "wh1tetr4sh"}
        msg = update("повысить до 3", user=1, number=75, reply_to_message={"from": target})
        self.bot.handle(msg)
        role = self.bot.repository.get_group_role(make_group_id(CHAT), 2)
        self.assertEqual(role["role"], 3)
        self.assertEqual(self.api.sent[-1], "✅ (wh1tetr4sh) назначен(а) младшим админом [3]")

        msg = update("сними роль", user=1, number=76, reply_to_message={"from": target})
        self.bot.handle(msg)
        self.assertIsNone(self.bot.repository.get_group_role(make_group_id(CHAT), 2))
        self.assertIn("Роль Макс снята", self.api.sent[-1])

    def test_mute_requires_role_and_calls_telegram(self):
        self.bind_owner_group(owner=1)
        self.bot.repository.set_group_role(make_group_id(CHAT), 2, 1, "Модератор", 1)
        target = {"id": 3, "is_bot": False, "first_name": "Участник"}
        msg = update("мут 5 минут", user=2, number=73, reply_to_message={"from": target})
        self.bot.handle(msg)
        self.assertEqual(self.api.actions[-1][0], "restrictChatMember")
        self.assertFalse(self.api.actions[-1][1]["permissions"]["can_send_messages"])

    def test_ban_is_not_available_to_basic_moderator(self):
        self.bind_owner_group(owner=1)
        self.bot.repository.set_group_role(make_group_id(CHAT), 2, 1, "Модератор", 1)
        target = {"id": 3, "is_bot": False, "first_name": "Участник"}
        msg = update("забань", user=2, number=74, reply_to_message={"from": target})
        self.bot.handle(msg)
        self.assertFalse(self.api.actions)
        self.assertIn("уровень 2", self.api.sent[-1])

    def test_group_is_registered_automatically_to_telegram_creator(self):
        group = self.bind_owner_group(owner=2)
        self.assertEqual(group["owner_user_id"], 1)
        self.assertEqual(group["title"], "Test group")
        self.assertEqual(self.bot._list_owned_groups(2), [])

    def test_testbot_requires_owner_bound_group_and_txt(self):
        self.private_say("/testbot", user=2)
        self.assertIn("Сначала выберите группу", self.api.sent[-2])
        group = self.bind_owner_group()
        self.private_say("/groups", user=1)
        self.select_owner_group(group)
        self.private_say("/testbot", user=1)
        self.private_say(user=1, number=903, document={
            "file_id": "json-1", "file_name": "training.json", "file_size": 20
        })
        self.assertIn("нужен файл .txt", self.api.sent[-1])
        self.assertEqual(self.api.file_content, b"")
        self.assertTrue(group["group_id"])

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

    def test_owner_can_import_matching_telegram_desktop_json_from_private_chat(self):
        group = self.bind_owner_group()
        self.api.file_content = json.dumps({
            "name": "test group", "type": "private_supergroup", "id": 123,
            "messages": [{
                "id": 77, "type": "message", "date": "2026-01-01T10:00:00Z",
                "from": "Archive User", "from_id": "user88", "text": "архивное сообщение"
            }]
        }).encode()
        self.private_say("/groups", user=1)
        self.select_owner_group(group)
        self.private_say("/import", user=1)
        self.private_say(user=1, number=904, document={
            "file_id": "file-1", "file_name": "result.json",
            "file_size": len(self.api.file_content)
        })
        self.assertIn("Импорт завершён", self.api.sent[-1])
        self.assertEqual(list(self.bot.repository.iter_messages(make_group_id(CHAT)))[0].text,
                         "архивное сообщение")

    def test_bad_update_does_not_stop_polling(self):
        self.api.updates = [{"update_id": 7, "message": {"bad": 1}},
                            update("Бубен, привет", number=8)]
        with self.assertLogs("group_intelligence.bot", "ERROR"):
            self.assertEqual(poll(self.api, self.bot, 0), 9)
        self.assertEqual(len(self.api.sent), 1)
        self.assertIn(self.api.sent[0], HELLO_RESPONSES)


    def test_unknown_slash_command_is_stored(self):
        self.say("/foo bar", number=1)
        stored = self.stored()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0].text, "/foo bar")
        self.assertEqual(self.api.sent, [])

    def test_command_for_other_bot_is_stored(self):
        self.say("/help@OtherBot", number=1)
        self.assertEqual(len(self.stored()), 1)
        self.assertEqual(self.api.sent, [])

    def test_edit_of_known_command_is_stored(self):
        self.say("/status", number=1)
        self.say("/analyze", number=1, kind="edited_message")
        stored = self.stored()
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0].text, "/analyze")

    def test_moderation_without_target_is_stored(self):
        self.say("Бань", number=1)
        self.assertEqual(len(self.stored()), 1)
        self.assertIn("Укажи участника", self.api.sent[-1])

    def test_admin_roster_strips_username_from_display_name(self):
        self.bind_owner_group(owner=1)
        group_id = make_group_id(CHAT)
        self.bot.repository.set_group_role(group_id, 2, 1, "Макс (@wh1tetr4sh)", 1)
        self.say("Кто админ?", user=1, number=72)
        text = self.api.sent[-1]
        self.assertNotIn("@", text)
        self.assertIn("Макс", text)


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
