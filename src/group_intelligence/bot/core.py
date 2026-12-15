"""Telegram group bot backed by the durable Buben message repository."""
import logging
import random
import re
import time
import tempfile
from pathlib import Path
from collections import Counter
from datetime import UTC, datetime

from ..ids import make_group_id, telegram_desktop_chat_id
from ..memory import InMemoryMessageRepository
from .api import ApiError
from .history import TelegramLiveHistory
from ..telegram_json import TelegramJsonImporter, TelegramJsonParser
from .responses import ResponseEngine
from ..analysis.lexicon import classify_phrase
from ..analysis.vocabulary import extract_word_observations
from ..training import sanitize_shared_text
from .state import State

log = logging.getLogger(__name__)

DEFAULT_NAMES = ["бубен", "бубна", "бубну", "бубном", "бубне", "бубны"]
STALE_SECONDS = 300

COMMANDS = [
    ("start", "инструкция по добавлению в группу"),
    ("help", "список команд"),
    ("status", "состояние бота"),
    ("stats", "активность группы"),
    ("analyze", "темы и активность переписки"),
    ("understoodwhat", "что я узнал и что хранится в этой группе"),
    ("teacherstatus", "статус фонового обучения Teacher"),
    ("testbot", "загрузить TXT с примерами диалогов для обучения ответам"),
    ("search", "поиск: /search слово"),
    ("word", "исследовать слово: /word слово"),
    ("words", "словарь слов этой группы: /words"),
    ("import", "админ: импортировать JSON-архив (прикрепите файл)"),
    ("privacy", "что бот хранит"),
    ("forget_me", "удалить мои сообщения"),
    ("remember_me", "снова сохранять мои сообщения"),
    ("pause", "админ: не отзываться на имя"),
    ("resume", "админ: снова отзываться"),
    ("name", "админ: сменить имя: /name имя формы"),
]
ADMIN_COMMANDS = {"pause", "resume", "name", "import", "testbot", "teacherstatus"}


def normalize(text: str) -> str:
    return text.casefold().replace("ё", "е")


def mentions_name(text: str, names: list[str]) -> bool:
    forms = "|".join(re.escape(normalize(n)) for n in names)
    return re.search(rf"(?<!\w)(?:{forms})(?!\w)", normalize(text)) is not None


def remove_quoted_text(message: dict, text: str) -> str:
    """Exclude quoted snippets so quoted bot names do not trigger a reply."""
    value = text
    quote = message.get("quote") or {}
    quoted = quote.get("text") if isinstance(quote, dict) else None
    if isinstance(quoted, str) and quoted.strip() and quoted in value:
        value = value.replace(quoted, " ", 1)
    value = re.sub(r"«[^»]*»|“[^”]*”|„[^“]*“|\"[^\"]*\"|`[^`]*`", " ", value)
    value = re.sub(r"(?m)^\s*>.*$", " ", value)
    return value


def mentions_username(text: str, username: str) -> bool:
    username = username.lstrip("@").strip()
    if not username:
        return False
    return re.search(rf"(?<![\w@])@{re.escape(username)}(?!\w)", text, re.IGNORECASE) is not None


class Bot:
    def __init__(self, api, state: State, username: str, allowed_chats: set[int] | None = None,
                 cooldown: float = 10, clock=time.monotonic, now=time.time,
                 repository=None) -> None:
        self.api, self.state = api, state
        self.username = username.casefold()
        # Бот открыт для любых групп; allowed_chats оставлен только для совместимости.
        self.allowed = None
        self.cooldown, self.clock, self.now = cooldown, clock, now
        self.repository = repository or InMemoryMessageRepository()
        self.history = TelegramLiveHistory(self.repository)
        self.responses = ResponseEngine(self.repository)
        self.last_reply: dict[int, float] = {}
        self.pending_txt: dict[tuple[int, int], float] = {}

    def handle(self, update: dict) -> None:
        if "callback_query" in update:
            self._handle_callback(update["callback_query"])
            return
        edited = "edited_message" in update
        message = update.get("edited_message" if edited else "message")
        if not message:
            return
        chat_info = message.get("chat")
        if not isinstance(chat_info, dict) or "id" not in chat_info:
            raise ValueError("Telegram message is missing chat metadata")
        chat_type = chat_info.get("type")
        text = message.get("text") or message.get("caption") or ""
        command = self._command(text)
        # В личке доступна только стартовая инструкция с кнопкой добавления.
        if chat_type == "private":
            if command and command[0] == "start" and not edited:
                self._send_private_start(message)
            return
        if chat_type not in ("group", "supergroup"):
            return
        chat = chat_info["id"]
        user = message.get("from") or {}
        anonymous_admin = (message.get("sender_chat") or {}).get("id") == chat
        if user.get("is_bot") and not anonymous_admin:
            return
        text = message.get("text") or message.get("caption") or ""
        command = self._command(text)

        if command:
            if not edited:
                self._run(message, *command, anonymous_admin)
            return
        if message.get("document") and not edited:
            user_id = user.get("id")
            pending_key = (chat, user_id)
            expires = self.pending_txt.get(pending_key, 0)
            if expires > self.clock():
                self._store(message, user, learn_words=not edited)
                self._receive_training_txt(message, pending_key)
                return
        # Сохраняем и сообщения без текста: фото, видео, документы и другие
        # вложения являются частью истории, даже если у них нет подписи.
        self._store(message, user, learn_words=not edited)
        if text and not edited:
            self._react(message, text)

    def _send_private_start(self, message) -> None:
        username = self.username.lstrip("@")
        url = f"https://t.me/{username}?startgroup=true"
        self._send(
            message,
            "Привет! Я Бубен. Меня можно добавить в любую группу Telegram.\n\n"
            "В группе я буду сохранять историю переписки и анализировать её. "
            "Если подключён Groq, текст обращения и недавний контекст группы могут отправляться внешнему ИИ Groq для подготовки ответа и обучения. Telegram ID и имена пользователей в запрос не включаются. "
            "Я отвечаю, когда ко мне обращаются по имени или отвечают на моё сообщение. "
            "Обычные разговоры участников не перебиваю. В личных сообщениях я не веду диалог.",
            reply_markup={"inline_keyboard": [[{
                "text": "Добавить Бубена в группу", "url": url
            }]]},
        )

    def _command(self, text: str) -> tuple[str, str] | None:
        match = re.match(r"/(\w+)(?:@(\w+))?(?:\s+(.*))?$", text, re.DOTALL)
        if not match:
            return None
        name, target, argument = match.groups()
        if target and target.casefold() != self.username:
            return "", ""
        return name.casefold(), (argument or "").strip()

    def _store(self, message, user, *, learn_words: bool = True) -> None:
        if user.get("id") in self.state.opted_out:
            return
        try:
            self.history.store(message)
            # Queue every opted-in human text message for asynchronous group study.
            # Groq runs in a separate worker and never delays this Telegram update.
            enqueue_teacher = getattr(self.repository, "enqueue_teacher_message", None)
            message_text = str(message.get("text") or message.get("caption") or "")
            if callable(enqueue_teacher) and message_text.strip() and message.get("message_id") is not None:
                parent = message.get("reply_to_message") or {}
                parent_user = parent.get("from") or {}
                parent_opted_out = parent_user.get("id") in self.state.opted_out
                prompt_text = "" if parent_opted_out else str(
                    parent.get("text") or parent.get("caption") or ""
                )
                try:
                    queued = enqueue_teacher(
                        make_group_id(message["chat"]["id"]), int(message["message_id"]),
                        int(user["id"]), prompt_text, message_text,
                        prompt_author_user_id=parent_user.get("id"),
                    )
                    log.info(
                        "teacher enqueue role=human group=%s message=%s queued=%s chars=%s",
                        str(make_group_id(message["chat"]["id"]))[:8],
                        message.get("message_id"), bool(queued), len(message_text),
                    )
                except Exception as error:
                    log.warning("не удалось поставить сообщение в очередь обучения: %s",
                                type(error).__name__)
            # Observe words from each new human message. Word memory is isolated
            # by group and never mixes the raw message history between chats.
            if learn_words and user.get("id") is not None:
                text = str(message.get("text") or message.get("caption") or "")
                observations = extract_word_observations(text)
                observe = getattr(self.repository, "observe_group_words", None)
                if callable(observe) and observations:
                    try:
                        observe(make_group_id(message["chat"]["id"]), int(user["id"]), observations)
                    except Exception as error:
                        # Word indexing must not block ordinary message/reply learning.
                        log.warning("не удалось обновить словарь группы: %s", type(error).__name__)
            # Learn only explicit human-to-human Telegram reply pairs. We do not
            # publish group history, names, IDs, or unrelated adjacent messages.
            parent = message.get("reply_to_message") or {}
            parent_user = parent.get("from") or {}
            prompt = sanitize_shared_text(str(parent.get("text") or parent.get("caption") or ""))
            reply = sanitize_shared_text(str(message.get("text") or message.get("caption") or ""))
            parent_id = parent_user.get("id")
            if (user.get("id") is not None and parent_id is not None and prompt and reply
                    and 2 <= len(prompt) <= 500 and 2 <= len(reply) <= 500
                    and not parent_user.get("is_bot")
                    and parent_id not in self.state.opted_out):
                prompt, reply = " ".join(prompt.split()), " ".join(reply.split())
                entry = classify_phrase(prompt)
                examples = [(prompt, reply, entry.intent if entry else "")]
                group_id = make_group_id(message["chat"]["id"])
                shared_add = getattr(self.repository, "add_shared_learned_replies", None)
                if callable(shared_add):
                    shared_add(group_id, int(user['id']), examples, prompt_user_id=int(parent_id or 0))
        except Exception as error:
            log.error("не удалось сохранить сообщение/пример %s: %s",
                      message.get("message_id"), type(error).__name__)

    def _is_reply_to_bot(self, message) -> bool:
        replied = message.get("reply_to_message") or {}
        author = replied.get("from") or {}
        username = str(author.get("username") or "").casefold()
        return bool(author.get("is_bot") and username == self.username)

    def _react(self, message, text) -> None:
        chat = message["chat"]["id"]
        if chat in self.state.paused or self.now() - message["date"] > STALE_SECONDS:
            return
        names = self.state.names.get(chat, DEFAULT_NAMES)
        replied_to = self._is_reply_to_bot(message)
        authored_text = remove_quoted_text(message, text)
        addressed_by_name = mentions_name(authored_text, names)
        direct_username = mentions_username(authored_text, self.username)
        forwarded = any(message.get(key) for key in (
            "forward_origin", "forward_from", "forward_from_chat", "forward_sender_name"
        ))
        # Forwarded content is material for group learning, not a request.
        # A direct reply to Buben remains an explicit trigger.
        if forwarded and not replied_to:
            addressed_by_name = False
            direct_username = False
        if not (addressed_by_name or direct_username or replied_to):
            return
        # _react is reached only for a name mention or a reply to Buben.
        # Never gate explicit user intent behind a chat cooldown.
        reply = self.responses.respond(
            chat, text, names,
            reply_to_bot=replied_to,
            replied_to_text=str((message.get("reply_to_message") or {}).get("text") or ""),
            use_llm=(message.get("from") or {}).get("id") not in self.state.opted_out,
        )
        user = message.get("from") or {}
        reply = self._occasionally_address_by_name(reply, user)
        sent = self._send(message, reply)
        # Persist the delivered assistant turn and queue it with its human prompt.
        # This keeps the transcript complete and lets the background teacher study
        # both sides of real conversations without delaying the Telegram reply.
        if (isinstance(sent, dict) and sent.get("message_id") is not None
                and user.get("id") not in self.state.opted_out):
            try:
                bot_message = dict(sent)
                bot_message.setdefault("chat", message["chat"])
                bot_message.setdefault("text", reply)
                bot_message.setdefault("date", int(self.now()))
                bot_message.setdefault("reply_to_message", message)
                self.history.store(bot_message)
                bot_author = bot_message.get("from") or {}
                enqueue_teacher = getattr(self.repository, "enqueue_teacher_message", None)
                if callable(enqueue_teacher) and bot_author.get("id") is not None:
                    queued = enqueue_teacher(
                        make_group_id(chat), int(bot_message["message_id"]),
                        int(bot_author["id"]),
                        str(message.get("text") or message.get("caption") or ""),
                        reply, prompt_author_user_id=int(user["id"]),
                    )
                    log.info(
                        "teacher enqueue role=assistant group=%s message=%s queued=%s chars=%s",
                        str(make_group_id(chat))[:8],
                        bot_message.get("message_id"), bool(queued), len(reply),
                    )
            except Exception as error:
                log.warning("не удалось сохранить ответ Бубена для обучения: %s",
                            type(error).__name__)

    @staticmethod
    def _occasionally_address_by_name(reply: str, user: dict) -> str:
        """Use a Telegram first name sparingly, without inventing or persisting it."""
        raw_name = str(user.get("first_name") or "").strip()
        name = "".join(char for char in raw_name if char.isalpha() or char in "-'’")
        # Ignore synthetic/initial-like Telegram labels such as "U2".
        if sum(char.isalpha() for char in name) < 2:
            return reply
        if len(name) > 32 or name.casefold() in reply.casefold():
            return reply
        if random.random() >= 0.22:
            return reply
        return f"{name}, {reply[0].lower() + reply[1:]}" if reply else reply

    def _is_admin(self, message, anonymous_admin) -> bool:
        if anonymous_admin:
            return True
        try:
            member = self.api.call("getChatMember", {
                "chat_id": message["chat"]["id"], "user_id": message["from"]["id"]})
        except ApiError as error:
            log.warning("%s", error)
            return False
        return member.get("status") in ("creator", "administrator")

    def _run(self, message, name, argument, anonymous_admin) -> None:
        if name not in {c for c, _ in COMMANDS} | {"start"}:
            return
        chat = message["chat"]["id"]
        if name in ADMIN_COMMANDS and not self._is_admin(message, anonymous_admin):
            self._send(message, "Эта команда только для админов.")
            return
        group_id = make_group_id(chat)

        if name in ("help", "start"):
            names = self.state.names.get(chat, DEFAULT_NAMES)
            listing = "\n".join(f"/{c} — {d}" for c, d in COMMANDS)
            self._send(message, f"Напишите «{names[0]}», и я отвечу.\n\n{listing}")
        elif name == "testbot":
            self.pending_txt.pop((chat, (message.get("from") or {}).get("id")), None)
            self._send(
                message,
                "🧩 Обучение ответам Бубена\n\n"
                "Пришли TXT-файл с примерами диалогов. Я прочитаю только файлы с расширением .txt, "
                "разделю текст на реплики, сохраню предыдущую реплику как контекст и соберу пары «контекст + сообщение → ответ».\n\n"
                "Загружу до 50 000 пар из файла в пределах лимита размера TXT. Ответы буду подбирать по совпадению фразы и контекста.",
                reply_markup={"inline_keyboard": [[{
                    "text": "📎 Прикрепить TXT", "callback_data": "buben_testbot_upload"
                }]]},
            )
        elif name == "status":
            here = list(self.repository.iter_messages(group_id))
            since = (f" с {min(m.timestamp for m in here):%d.%m.%Y %H:%M} UTC"
                     if here else "")
            mode = "на паузе" if chat in self.state.paused else "отвечаю"
            self._send(message, f"Режим: {mode}. В истории: {len(here)} сообщений{since}.")
        elif name == "stats":
            here = list(self.repository.iter_messages(group_id))
            counts = Counter(m.participant_id for m in here if m.participant_id is not None)
            authors = {p.id: p.display_name for p in self.repository.iter_participants(group_id)}
            top = "\n".join(
                f"{authors.get(user_id) or 'Без имени'}: {count}"
                for user_id, count in counts.most_common(5)
            )
            self._send(message, f"Всего сообщений: {len(here)}\n{top}" if here
                       else "Пока нет сохранённых сообщений.")
        elif name == "understoodwhat":
            messages = list(self.repository.iter_messages(group_id))
            participants = list(self.repository.iter_participants(group_id))
            if not messages:
                learned = self.repository.get_learned_replies(group_id) if hasattr(
                    self.repository, "get_learned_replies"
                ) else []
                shared = self.repository.get_shared_learned_replies() if hasattr(
                    self.repository, "get_shared_learned_replies"
                ) else []
                self._send(
                    message,
                    "В этой группе пока нет сохранённой истории.\n"
                    f"Примеров из TXT в памяти группы: {len(learned)}.\n"
                    f"Общих примеров для всех групп: {len(shared)}.\n"
                    "Когда появятся сообщения, я смогу дополнить отчёт темами и активностью."
                )
                return
            result = self.responses.analyzer.analyze_group(group_id)
            authors = {p.id: p.display_name for p in participants}
            top_people = "\n".join(
                f"• {authors.get(item.participant_id) or 'Без имени'} — {item.message_count}"
                for item in result.participants[:5]
            ) or "Пока не удалось выделить авторов."
            topics = "\n".join(
                f"• {topic.label} — {len(topic.message_ids)} сообщений"
                for topic in result.topics[:10]
            ) or "Пока мало повторений, чтобы выделить темы."
            learned = self.repository.get_learned_replies(group_id) if hasattr(
                self.repository, "get_learned_replies"
            ) else []
            learned_text = "\n".join(
                f"• «{item['prompt'][:90]}» → «{item['reply'][:120]}»"
                for item in learned[:8]
            ) or "Пока не добавлено примеров из TXT."
            shared = self.repository.get_shared_learned_replies() if hasattr(
                self.repository, "get_shared_learned_replies"
            ) else []
            teacher_notes = self.repository.get_teacher_observations(group_id) if hasattr(
                self.repository, "get_teacher_observations"
            ) else []
            teacher_text = "\\n".join(f"• {item}" for item in teacher_notes[-12:]) or (
                "Фоновый ИИ ещё не накопил выводов. Они появятся после обработки сообщений."
            )
            first = min(m.timestamp for m in messages)
            last = max(m.timestamp for m in messages)
            report = (
                f"Вот что я узнал из переписки этой группы.\n\n"
                f"Сейчас в моей базе: {len(messages)} сообщений и {len(participants)} участников.\n"
                f"Период: {first:%d.%m.%Y} — {last:%d.%m.%Y}.\n\n"
                f"Самые активные участники:\n{top_people}\n\n"
                f"Часто повторяющиеся темы и слова:\n{topics}\n\n"
                f"Примеры ответов этой группы: {len(learned)}.\n{learned_text}\n\n"
                f"Что фоновый ИИ понял и как советует отвечать:\n{teacher_text}\n\n"
                f"Общих обезличенных примеров для всех групп: {len(shared)}.\n\n"
                "История хранится отдельно по группам. В общую базу попадают только "
                "тексты пар реплик и примеры из TXT без Telegram ID и названия чата. Имена, написанные в тексте, "
                "автоматически не удаляются. Статистика и темы ниже рассчитаны "
                "по истории этой группы. Это реальные данные из базы. "
                "Я не буду утверждать, что знаю то, чего в переписке нет."
            )
            self._send(message, report)
        elif name == "teacherstatus":
            get_status = getattr(self.repository, "get_teacher_status", None)
            if not callable(get_status):
                self._send(message, "Это хранилище пока не предоставляет статистику Teacher.")
                return
            status = get_status(group_id)
            self._send(
                message,
                "Статус обучения Бубена в этой группе:\n"
                f"• Сообщений обработано Teacher: {status['processed_jobs']}\n"
                f"• Сообщений ожидает обработки: {status['pending_jobs']}\n"
                f"• Застрявших после повторных ошибок: {status['stalled_jobs']}\n"
                f"• Пакетов наблюдений сохранено: {status['observation_batches']}\n"
                f"• Сообщений использовано для наблюдений: {status['observed_source_messages']}\n"
                f"• Вариантов ответов создано: {status['learned_reply_variants']}\n"
                f"• Всего накоплено повторений примеров: {status['learned_reply_occurrences']}\n"
                f"• Заданий с ошибками: {status['jobs_with_errors']}\n\n"
                "Обработанное сообщение не обязательно стало примером ответа: для этого нужна явная пара реплик."
            )
        elif name == "analyze":
            result = self.responses.analyzer.analyze_group(group_id)
            if not result.message_count:
                self._send(message, "История пока пустая. Сначала импортируйте архив Telegram.")
                return
            themes = ("\n".join(
                f"• {topic.label} — {len(topic.message_ids)} сообщений"
                for topic in result.topics[:7]
            ) or "Повторяющихся тем пока недостаточно.")
            self._send(message, f"Проанализировано сообщений: {result.message_count}.\n"
                       f"Период: {result.period_start:%d.%m.%Y} — {result.period_end:%d.%m.%Y}.\n"
                       f"Темы, которые чаще всего встречались:\n{themes}\n"
                       "Вот какие темы чаще всего повторялись в переписке.")
        elif name == "search":
            if len(argument) < 2:
                self._send(message, "Напишите так: /search слово")
                return
            needle = normalize(argument)
            found = [m for m in self.repository.iter_messages(group_id)
                     if needle in normalize(m.text)][-5:]
            people = {p.id: p.display_name for p in self.repository.iter_participants(group_id)}
            self._send(message, "\n\n".join(
                f"{people.get(m.participant_id) or m.author_name or 'Без имени'}: {m.text[:200]}"
                for m in found
            ) or "Ничего не нашёл в сохранённой истории.")
        elif name == "word":
            if not argument:
                self._send(message, "Напиши так: /word слово")
                return
            self._send(message, self.responses.research_word(chat, argument))
        elif name == "words":
            # Build the displayed list from the full saved history, including
            # Telegram archives imported before word-learning was introduced.
            counts = Counter()
            categories = {}
            for stored_message in self.repository.iter_messages(group_id):
                for observed_word, category in extract_word_observations(stored_message.text):
                    counts[observed_word] += 1
                    if category != "прочее":
                        categories[observed_word] = category
            found = [
                {"word": word, "category": categories.get(word, "прочее"),
                 "occurrences": count}
                for word, count in counts.most_common(25)
            ]
            if not found:
                get_words = getattr(self.repository, "get_group_words", None)
                found = get_words(group_id, limit=25) if callable(get_words) else []
            if not found:
                self._send(message, "Пока в истории этой группы нет слов для словаря. Я начну собирать их из новых сообщений.")
                return
            listing = "\n".join(
                f"• {item['word']} — {item['category']} ({item['occurrences']} сообщ.)"
                for item in found
            )
            self._send(message, "Слова, которые я заметил в этой группе:\n" + listing)
        elif name == "import":
            self._import_archive(message, chat)
        elif name == "privacy":
            self._send(message, "История переписки хранится отдельно для каждой группы. "
                       "Если подключён GROQ_API_KEY, фрагменты сообщений этой группы отправляются Groq для фонового анализа; Telegram ID и имена пользователей не передаются. "
                       "Ссылки, телефоны, email и @username маскируются, но другие личные сведения, написанные в тексте, могут остаться. "
                       "/forget_me удаляет ваши сообщения и ваши вклады в общую базу; "
                       "/remember_me снова разрешает сохранять новые сообщения.")
        elif name in ("forget_me", "remember_me"):
            self._consent(message, name == "forget_me")
        elif name in ("pause", "resume"):
            (self.state.paused.add if name == "pause" else self.state.paused.discard)(chat)
            self.state.save()
            self._send(message, "Молчу." if name == "pause" else "Снова отвечаю.")
        elif name == "name":
            forms = argument.split()
            if not 1 <= len(forms) <= 10 or not all(
                    2 <= len(f) <= 32 and f.isalpha() for f in forms):
                self._send(message, "Так: /name бубен бубна бубну (только буквы).")
                return
            self.state.names[chat] = forms
            self.state.save()
            self._send(message, f"Теперь отзываюсь на: {', '.join(forms)}")

    def _handle_callback(self, query: dict) -> None:
        data = query.get("data")
        message = query.get("message") or {}
        user = query.get("from") or {}
        if data != "buben_testbot_upload" or not message.get("chat"):
            self.api.call("answerCallbackQuery", {"callback_query_id": query.get("id", "")})
            return
        chat = message["chat"].get("id")
        if message["chat"].get("type") not in ("group", "supergroup"):
            self.api.call("answerCallbackQuery", {
                "callback_query_id": query.get("id", ""), "text": "Открой команду в группе."
            })
            return
        if not self._is_admin(message | {"from": user}, False):
            self.api.call("answerCallbackQuery", {
                "callback_query_id": query.get("id", ""), "text": "Только для администраторов.",
                "show_alert": True
            })
            return
        self.pending_txt[(chat, user.get("id"))] = self.clock() + 600
        self.api.call("answerCallbackQuery", {"callback_query_id": query.get("id", "")})
        self._send(message, "Теперь прикрепи сюда файл .txt обычным документом. Другие форматы я не открываю.")

    def _receive_training_txt(self, message: dict, pending_key: tuple[int, int]) -> None:
        document = message.get("document") or {}
        filename = str(document.get("file_name") or "")
        file_id = document.get("file_id")
        size = document.get("file_size")
        if not filename.casefold().endswith(".txt"):
            self._send(message, "Мне нужен именно файл .txt. Другие форматы я не читаю. Прикрепи TXT.")
            return
        if not file_id or (isinstance(size, int) and size > 5 * 1024 * 1024):
            self._send(message, "Файл пустой или больше 5 МБ. Прикрепи TXT поменьше.")
            return
        try:
            raw = self.api.download_file(file_id, max_bytes=5 * 1024 * 1024)
            if b"\x00" in raw:
                raise ValueError("Похоже, это не текстовый TXT-файл.")
            try:
                content = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                content = raw.decode("cp1251")
            from ..training import extract_pairs
            import hashlib
            examples = extract_pairs(content)
            if not examples:
                self._send(message, "В TXT не нашёл подходящих пар реплик. Размести диалог построчно: "
                           "одна реплика на строку, следующая строка — ответ.")
                return
            add = getattr(self.repository, "add_learned_replies", None)
            if not callable(add):
                self._send(message, "Сейчас хранилище не поддерживает сохранение примеров ответов.")
                return
            group_id = make_group_id(message["chat"]["id"])
            from contextlib import nullcontext
            transaction_factory = getattr(self.repository, "transaction", None)
            transaction = transaction_factory() if callable(transaction_factory) else nullcontext()
            with transaction:
                import_txt = getattr(self.repository, "import_training_txt", None)
                if callable(import_txt):
                    result = import_txt(
                        group_id, int(pending_key[1]), hashlib.sha256(raw + b"context-v2").hexdigest(), examples
                    )
                    count, shared_count = result["local_count"], result["shared_count"]
                    if result["already_imported"]:
                        self.pending_txt.pop(pending_key, None)
                        self._send(message, "Этот TXT уже загружался в эту группу. Повторно примеры не добавлял.")
                        return
                else:
                    count = add(group_id, examples)
                    shared_add = getattr(self.repository, "add_shared_learned_replies", None)
                    shared_examples = [
                        (sanitize_shared_text(prompt), sanitize_shared_text(reply), intent)
                        for prompt, reply, intent in examples
                    ]
                    shared_examples = [
                        (prompt, reply, intent) for prompt, reply, intent in shared_examples
                        if len(prompt) >= 2 and len(reply) >= 2
                    ]
                    shared_count = (
                        shared_add(group_id, int(pending_key[1]), shared_examples)
                        if callable(shared_add) and shared_examples else 0
                    )
            self.pending_txt.pop(pending_key, None)
            self._send(message, f"Готово! Добавил {count} пар в память этой группы и "
                       f"{shared_count} пар в общую базу знаний. Повторная загрузка того же файла "
                       "не увеличит счётчики примеров.")
        except Exception as error:
            log.exception("не удалось обработать TXT для обучения")
            self._send(message, f"Не получилось обработать TXT: {type(error).__name__}. Попробуй другой файл.")

    def _import_archive(self, message, chat_id: int) -> None:
        document = message.get("document") or {}
        filename = str(document.get("file_name") or "")
        file_id = document.get("file_id")
        if not file_id or not filename.casefold().endswith(".json"):
            self._send(message, "Прикрепите Telegram Desktop JSON-файл и добавьте подпись /import.")
            return
        file_size = document.get("file_size")
        if isinstance(file_size, int) and file_size > 20 * 1024 * 1024:
            self._send(message, "Файл больше лимита Telegram Bot API (20 МБ).")
            return
        try:
            content = self.api.download_file(file_id)
            with tempfile.TemporaryDirectory(prefix="buben-import-") as folder:
                path = Path(folder) / "telegram-export.json"
                path.write_bytes(content)
                events = TelegramJsonParser().iter_export(path)
                try:
                    kind, metadata = next(events)
                finally:
                    events.close()
                if kind != "metadata":
                    raise ValueError("не распознаны метаданные Telegram-экспорта")
                archive = metadata.get("chat") if isinstance(metadata.get("chat"), dict) else metadata
                archive_chat_id = telegram_desktop_chat_id(
                    archive.get("type") or metadata.get("type"), archive.get("id")
                )
                if archive_chat_id != chat_id:
                    self._send(message, "Этот архив относится к другому чату. Импорт отменён.")
                    return
                result = TelegramJsonImporter().import_file(path, self.repository)
            self._send(message, f"Импорт завершён. Обработано сообщений: {result['messages_seen']}; "
                       f"участников: {result['participants_seen']}. История сохранена.")
        except Exception as error:
            detail = str(error) if isinstance(error, ValueError) else type(error).__name__
            self._send(message, f"Не удалось импортировать архив: {detail[:300]}")

    def _consent(self, message, forget: bool) -> None:
        user = message.get("from") or {}
        if user.get("is_bot") or "id" not in user:
            self._send(message, "Отправьте команду от своего имени, не анонимно.")
            return
        previous = set(self.state.opted_out)
        transaction_factory = getattr(self.repository, "transaction", None)
        transaction = transaction_factory() if callable(transaction_factory) else None
        try:
            if transaction is None:
                from contextlib import nullcontext
                transaction = nullcontext()
            with transaction:
                if forget:
                    self.state.opted_out.add(user["id"])
                    self.state.save()
                    self.history.forget_user(message["chat"]["id"], user["id"])
                else:
                    self.state.opted_out.discard(user["id"])
                    self.state.save()
        except Exception as error:
            self.state.opted_out = previous
            log.error("ошибка изменения приватности пользователя: %s", type(error).__name__)
            self._send(message, "Не удалось подтвердить изменение приватности. Повторите позже.")
            return
        self._send(message, "Удалил ваши сообщения и больше не сохраняю новые."
                   if forget else "Снова сохраняю ваши новые сообщения.")

    def _send(self, message, text: str, reply_markup: dict | None = None) -> None:
        try:
            params = {
                "chat_id": message["chat"]["id"], "text": text[:4000],
                "reply_parameters": {"message_id": message["message_id"],
                                     "allow_sending_without_reply": True}}
            if reply_markup:
                params["reply_markup"] = reply_markup
            return self.api.call("sendMessage", params)
        except ApiError as error:
            log.warning("%s", error)
            return None
