"""Логика бота: одно обновление Telegram на входе, вызовы API на выходе."""
import logging
import re
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime

from .api import ApiError
from .state import State

log = logging.getLogger(__name__)

DEFAULT_NAMES = ["бубен", "бубна", "бубну", "бубном", "бубне", "бубны"]
MAX_STORED = 20_000
STALE_SECONDS = 300
PLACEHOLDER = "Я тут, но ещё учусь 🥁"

COMMANDS = [
    ("help", "список команд"),
    ("status", "состояние бота"),
    ("stats", "активность группы"),
    ("search", "поиск: /search слово"),
    ("privacy", "что бот хранит"),
    ("forget_me", "не хранить мои сообщения"),
    ("remember_me", "снова хранить мои сообщения"),
    ("pause", "админ: не отзываться на имя"),
    ("resume", "админ: снова отзываться"),
    ("name", "админ: сменить имя: /name имя формы"),
]
ADMIN_COMMANDS = {"pause", "resume", "name"}


@dataclass
class Entry:
    user_id: int
    author: str
    text: str
    date: int


def normalize(text: str) -> str:
    return text.casefold().replace("ё", "е")


def mentions_name(text: str, names: list[str]) -> bool:
    forms = "|".join(re.escape(normalize(n)) for n in names)
    return re.search(rf"(?<!\w)(?:{forms})(?!\w)", normalize(text)) is not None


class Bot:
    def __init__(self, api, state: State, username: str, allowed_chats: set[int],
                 cooldown: float = 10, clock=time.monotonic, now=time.time) -> None:
        self.api, self.state = api, state
        self.username = username.casefold()
        self.allowed = allowed_chats
        self.cooldown, self.clock, self.now = cooldown, clock, now
        self.messages: OrderedDict[tuple[int, int], Entry] = OrderedDict()
        self.last_reply: dict[int, float] = {}

    def handle(self, update: dict) -> None:
        edited = "edited_message" in update
        message = update.get("edited_message" if edited else "message")
        if not message:
            return
        chat = message["chat"]["id"]
        user = message.get("from") or {}
        anonymous_admin = (message.get("sender_chat") or {}).get("id") == chat
        if user.get("is_bot") and not anonymous_admin:
            return
        text = message.get("text") or message.get("caption") or ""
        command = self._command(text)

        if chat not in self.allowed:
            if command and command[0] in ("help", "start") and not edited:
                self._send(message, f"Этот чат не разрешён. ID чата: {chat}\n"
                                    "Добавьте его в ALLOWED_CHAT_IDS.")
            return
        if command:
            if not edited:
                self._run(message, *command, anonymous_admin)
            return
        if not text:
            return
        self._store(message, user, text, edited)
        if not edited:
            self._react(message, text)

    def _command(self, text: str) -> tuple[str, str] | None:
        match = re.match(r"/(\w+)(?:@(\w+))?(?:\s+(.*))?$", text, re.DOTALL)
        if not match:
            return None
        name, target, argument = match.groups()
        if target and target.casefold() != self.username:
            return "", ""  # команда другому боту
        return name.casefold(), (argument or "").strip()

    def _store(self, message, user, text, edited) -> None:
        user_id = user.get("id", 0)
        key = (message["chat"]["id"], message["message_id"])
        if user_id in self.state.opted_out or (edited and key not in self.messages):
            return
        author = " ".join(filter(None, [user.get("first_name"), user.get("last_name")]))
        self.messages[key] = Entry(user_id, author or "Без имени", text, message["date"])
        while len(self.messages) > MAX_STORED:
            self.messages.popitem(last=False)

    def _react(self, message, text) -> None:
        chat = message["chat"]["id"]
        if chat in self.state.paused or self.now() - message["date"] > STALE_SECONDS:
            return
        if not mentions_name(text, self.state.names.get(chat, DEFAULT_NAMES)):
            return
        moment = self.clock()
        if moment - self.last_reply.get(chat, float("-inf")) < self.cooldown:
            return
        self.last_reply[chat] = moment
        self._send(message, PLACEHOLDER)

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
        here = [e for (c, _), e in self.messages.items() if c == chat]

        if name in ("help", "start"):
            names = self.state.names.get(chat, DEFAULT_NAMES)
            listing = "\n".join(f"/{c} — {d}" for c, d in COMMANDS)
            self._send(message, f"Напишите «{names[0]}», и я отвечу.\n\n{listing}")
        elif name == "status":
            since = (f" с {datetime.fromtimestamp(min(e.date for e in here), UTC):%d.%m.%Y %H:%M} UTC"
                     if here else "")
            mode = "на паузе" if chat in self.state.paused else "отвечаю"
            self._send(message, f"Режим: {mode}. Сообщений в памяти: {len(here)}{since}.")
        elif name == "stats":
            counts = Counter(e.user_id for e in here)
            authors = {e.user_id: e.author for e in here}
            top = "\n".join(f"{authors[u]}: {n}" for u, n in counts.most_common(5))
            self._send(message, f"С последнего запуска:\n{top}" if top
                       else "Пока нет сообщений.")
        elif name == "search":
            if len(argument) < 2:
                self._send(message, "Напишите так: /search слово")
                return
            needle = normalize(argument)
            found = [e for e in here if needle in normalize(e.text)][-5:]
            self._send(message, "\n\n".join(f"{e.author}: {e.text[:200]}" for e in found)
                       or "Ничего не нашёл (ищу только с последнего запуска).")
        elif name == "privacy":
            self._send(message, "Тексты сообщений и имена авторов держу в памяти до "
                       f"перезапуска (не больше {MAX_STORED}). На диске только настройки "
                       "и ID тех, кто отказался. /forget_me удаляет ваши сообщения.")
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

    def _consent(self, message, forget: bool) -> None:
        user = message.get("from") or {}
        if user.get("is_bot") or "id" not in user:
            self._send(message, "Отправьте команду от своего имени, не анонимно.")
            return
        if forget:
            self.state.opted_out.add(user["id"])
            for key in [k for k, e in self.messages.items() if e.user_id == user["id"]]:
                del self.messages[key]
        else:
            self.state.opted_out.discard(user["id"])
        self.state.save()
        self._send(message, "Удалил ваши сообщения и больше не храню новые."
                   if forget else "Снова храню ваши сообщения.")

    def _send(self, message, text: str) -> None:
        try:
            self.api.call("sendMessage", {
                "chat_id": message["chat"]["id"], "text": text[:4000],
                "reply_parameters": {"message_id": message["message_id"],
                                     "allow_sending_without_reply": True}})
        except ApiError as error:
            log.warning("%s", error)
