"""Telegram group bot backed by the durable Buben message repository."""
import logging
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
    ("search", "поиск: /search слово"),
    ("import", "админ: импортировать JSON-архив (прикрепите файл)"),
    ("privacy", "что бот хранит"),
    ("forget_me", "удалить мои сообщения"),
    ("remember_me", "снова сохранять мои сообщения"),
    ("pause", "админ: не отзываться на имя"),
    ("resume", "админ: снова отзываться"),
    ("name", "админ: сменить имя: /name имя формы"),
]
ADMIN_COMMANDS = {"pause", "resume", "name", "import"}


def normalize(text: str) -> str:
    return text.casefold().replace("ё", "е")


def mentions_name(text: str, names: list[str]) -> bool:
    forms = "|".join(re.escape(normalize(n)) for n in names)
    return re.search(rf"(?<!\w)(?:{forms})(?!\w)", normalize(text)) is not None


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

    def handle(self, update: dict) -> None:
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
        # Сохраняем и сообщения без текста: фото, видео, документы и другие
        # вложения являются частью истории, даже если у них нет подписи.
        self._store(message, user)
        if text and not edited:
            self._react(message, text)

    def _send_private_start(self, message) -> None:
        username = self.username.lstrip("@")
        url = f"https://t.me/{username}?startgroup=true"
        self._send(
            message,
            "Привет! Я Бубен. Меня можно добавить в любую группу Telegram.\n\n"
            "В группе я буду сохранять историю переписки, анализировать её и отвечать, "
            "когда ко мне обращаются по имени. В личных сообщениях я не веду диалог.",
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

    def _store(self, message, user) -> None:
        if user.get("id") in self.state.opted_out:
            return
        try:
            self.history.store(message)
        except Exception as error:
            log.error("не удалось сохранить сообщение %s: %s",
                      message.get("message_id"), type(error).__name__)

    def _is_reply_to_bot(self, message) -> bool:
        replied = message.get("reply_to_message") or {}
        author = replied.get("from") or {}
        username = str(author.get("username") or "").casefold()
        return bool(author.get("is_bot") and username == self.username)

    def _is_natural_prompt(self, text: str) -> bool:
        # Бубен может вступить в разговор без упоминания имени,
        # но только на распознаваемую реплику/вопрос, а не на каждое сообщение.
        if classify_phrase(text) is not None:
            return True
        value = normalize(text).strip()
        return bool(re.search(
            r"(?:\?|\b(?:кто|что|где|когда|почему|зачем|как|сколько|какой|какая|
            r"какие|чего|че|чё|чем|куда|откуда)\\b)", value
        ))

    def _react(self, message, text) -> None:
        chat = message["chat"]["id"]
        if chat in self.state.paused or self.now() - message["date"] > STALE_SECONDS:
            return
        names = self.state.names.get(chat, DEFAULT_NAMES)
        addressed_by_name = mentions_name(text, names)
        replied_to = self._is_reply_to_bot(message)
        if not (addressed_by_name or replied_to or self._is_natural_prompt(text)):
            return
        moment = self.clock()
        if moment - self.last_reply.get(chat, float("-inf")) < self.cooldown:
            return
        reply = self.responses.respond(chat, text, names)
        self.last_reply[chat] = moment
        self._send(message, reply)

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
                self._send(message, "Пока мне нечего подвести в итог: в этой группе ещё нет сохранённых сообщений. "
                           "Когда появится переписка, я смогу показать период, участников и повторяющиеся темы.")
                return
            result = self.responses.analyzer.analyze_group(group_id)
            authors = {p.id: p.display_name for p in participants}
            top_people = "\\n".join(
                f"• {authors.get(item.participant_id) or 'Без имени'} — {item.message_count}"
                for item in result.participants[:5]
            ) or "Пока не удалось выделить авторов."
            topics = "\\n".join(
                f"• {topic.label} — {len(topic.message_ids)} сообщений"
                for topic in result.topics[:10]
            ) or "Пока мало повторений, чтобы выделить темы."
            first = min(m.timestamp for m in messages)
            last = max(m.timestamp for m in messages)
            report = (
                f"Вот что я узнал из переписки этой группы.\\n\\n"
                f"Сейчас в моей базе: {len(messages)} сообщений и {len(participants)} участников.\\n"
                f"Период: {first:%d.%m.%Y} — {last:%d.%m.%Y}.\\n\\n"
                f"Самые активные участники:\\n{top_people}\\n\\n"
                f"Часто повторяющиеся темы и слова:\\n{topics}\\n\\n"
                "Я сохраняю доступные сообщения этой группы и использую их для поиска, "
                "подсчёта активности и выделения повторяющихся тем. Это реальные данные из базы. "
                "Я не буду утверждать, что знаю то, чего в переписке нет."
            )
            self._send(message, report)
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
                       f"Темы по совпадениям слов:\n{themes}\n"
                       "Важно: это статистическая группировка, не понимание смысла.")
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
        elif name == "import":
            self._import_archive(message, chat)
        elif name == "privacy":
            self._send(message, "История переписки хранится в PostgreSQL и используется "
                       "для поиска и статистики группы. /forget_me безвозвратно удаляет "
                       "ваши сообщения и исходные записи; /remember_me снова разрешает "
                       "сохранять новые сообщения.")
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
            self.api.call("sendMessage", params)
        except ApiError as error:
            log.warning("%s", error)
