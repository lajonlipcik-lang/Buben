"""Telegram group bot backed by the durable Buben message repository."""
import logging
import random
import re
import time
import tempfile
from pathlib import Path
from collections import Counter
from datetime import UTC, datetime

from ..ids import make_group_id, make_message_id, telegram_desktop_chat_id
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
    ("privacy", "политика конфиденциальности"),
    ("condition", "условия использования"),
    ("model", "доступные режимы Бубена"),
]
# Telegram command names must be lowercase ASCII.
PRIVATE_COMMANDS = COMMANDS
ADMIN_COMMANDS = set()

# Команды, которые бот обслуживает как команды. Неизвестные строки
# вида /foo или /foo@otherbot считаются обычным сообщением и сохраняются.
KNOWN_COMMANDS = frozenset(command for command, _ in COMMANDS)


def normalize(text: str) -> str:
    return text.casefold().replace("ё", "е")


def mentions_name(text: str, names: list[str]) -> bool:
    forms = "|".join(re.escape(normalize(n)) for n in names)
    return re.search(rf"(?<!\w)(?:{forms})(?!\w)", normalize(text)) is not None


def parse_moderation_request(text: str) -> tuple[str, str] | None:
    """Recognize explicit imperative moderation requests, never mere discussion."""
    value = normalize(text).strip().lower()
    value = re.sub(r"[.!?,;:]+$", "", value).strip()
    command_value = re.sub(
        r"\s+(?:@[a-z0-9_]{5,32}|(?:https?://)?t\.me/[a-z0-9_]{5,32}|tg://user\?id=\d{5,}|(?:user\s*)?#?\d{5,})$",
        "", value, flags=re.I,
    ).strip()
    if re.fullmatch(r"кто\s+(?:у\s+нас\s+)?админ(?:ы)?", command_value):
        return "admins", ""
    role_match = re.fullmatch(r"(?:повыс(?:ь|и|ить)|назнач(?:ь|и|ить))\s+(?:его\s+|ее\s+|её\s+)?(?:до\s*)?([1-4])(?:\s*уров(?:ень|ня|ню))?", command_value)
    if role_match:
        return "promote", role_match.group(1)
    role_match = re.fullmatch(r"пониз(?:ь|и|ить)\s+(?:его\s+|ее\s+|её\s+)?(?:до\s*)?([1-4])(?:\s*уров(?:ень|ня|ню))?", command_value)
    if role_match:
        return "promote", role_match.group(1)
    if re.fullmatch(r"(?:сним(?:и|ь|ите)\s+роль|убери\s+роль|разжалуй)", command_value):
        return "demote", ""
    # Imperative-only matching prevents questions and ordinary discussion from triggering moderation.
    if re.fullmatch(r"(?:размут(?:ь|и|ить)?)(?:\s+(?:его|ее|её|пользователя))?", command_value):
        return "unmute", ""
    if re.fullmatch(r"(?:разбан(?:ь|и|ить)?|сним(?:и|ь|ите)\s+бан)(?:\s+(?:его|ее|её|пользователя))?", command_value):
        return "unban", ""
    if re.fullmatch(r"(?:забань|забанить|бань|бан)(?:\s+(?:его|ее|её|пользователя))?", command_value):
        return "ban", ""
    if re.fullmatch(r"(?:замути(?:ть)?|мут(?:ни|нись|нуть|ь)?)(?:\s+(?:на\s+)?\d+\s*(?:минут(?:у|ы)?|мин|минута|час(?:а|ов)?|ч|дн(?:я|ей)?|день|д))?(?:\s+(?:его|ее|её|пользователя))?", command_value):
        duration = ""
        match = re.search(r"(\d+)\s*(минут(?:у|ы)?|мин|минута|час(?:а|ов)?|ч|дн(?:я|ей)?|день|д)\b", command_value)
        if match:
            unit = match.group(2)
            suffix = "m" if unit.startswith("мин") else ("h" if unit.startswith("час") or unit == "ч" else "d")
            duration = match.group(1) + suffix
        return "mute", duration
    return None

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
        # The production entrypoint disables this when GROQ_API_KEY is absent,
        # so the teacher queue does not grow forever without a worker.
        self.queue_for_teacher = True
        self.last_reply: dict[int, float] = {}
        self.pending_txt: dict[tuple[int, int], float] = {}
        self.pending_private_upload: dict[int, tuple[str, str, float]] = {}
        self.selected_groups: dict[int, str] = {}
        self._owner_groups: dict[int, dict[str, dict]] = {}
        # Usernames are indexed from real messages seen in this process. Telegram Bot API
        # does not provide a username-to-ID lookup method for arbitrary group members.
        self._seen_usernames = self.state.seen_usernames

    def handle(self, update: dict) -> None:
        if "my_chat_member" in update:
            self._handle_my_chat_member(update["my_chat_member"])
            return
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
        # В личке доступны только команды управления собственными группами.
        if chat_type == "private":
            user = message.get("from") or {}
            owner_id = user.get("id")
            if not owner_id or user.get("is_bot"):
                return
            # Игнорируем команды, адресованные другому боту (name == "").
            if command:
                if command[0] and command[0] in KNOWN_COMMANDS and not edited:
                    self._run_private(message, *command)
                return
            if message.get("document") and not edited:
                self._receive_private_upload(message, int(owner_id))
            return
        if chat_type not in ("group", "supergroup"):
            return
        chat = chat_info["id"]
        user = message.get("from") or {}
        anonymous_admin = (message.get("sender_chat") or {}).get("id") == chat
        if user.get("is_bot") and not anonymous_admin:
            return

        if command:
            # Все slash-команды, кроме трёх публичных, отключены и не попадают в историю.
            if command[0] and command[0] in KNOWN_COMMANDS and not edited:
                self._run(message, *command, anonymous_admin)
            return
        if not edited and text and self._handle_natural_moderation(message, text, anonymous_admin):
            return
        if not edited and user.get("id") and user.get("username"):
            usernames = self._seen_usernames.setdefault(int(chat), {})
            username = user["username"].casefold()
            if usernames.get(username) != dict(user):
                usernames[username] = dict(user)
                self.state.save()
        if message.get("document") and not edited:
            # Documents in groups remain ordinary chat history; training imports are private-only.
            pass
        # Сохраняем и сообщения без текста: фото, видео, документы и другие
        # вложения являются частью истории, даже если у них нет подписи.
        self._store(message, user)
        if text and not edited:
            self._react(message, text)

    def _handle_natural_moderation(self, message: dict, text: str, anonymous_admin: bool) -> bool:
        parsed = parse_moderation_request(text)
        if not parsed:
            return False
        name, duration = parsed
        if name == "admins":
            self._run_moderation(message, "admins", "", anonymous_admin,
                                 make_group_id(message["chat"]["id"]))
            return True

        target = (message.get("reply_to_message") or {}).get("from") or {}
        if not target:
            # Telegram's text_mention entity contains the actual user object and ID.
            entities = message.get("entities") or message.get("caption_entities") or []
            for entity in entities:
                if entity.get("type") == "text_mention" and isinstance(entity.get("user"), dict):
                    target = entity["user"]
                    break
        if not target:
            # Plain @username or t.me/username works for users already observed in this group.
            match = re.search(r"(?<![\w@])@([A-Za-z0-9_]{5,32})", text)
            if not match:
                match = re.search(r"(?:https?://)?t\.me/([A-Za-z0-9_]{5,32})(?![\w/])", text, re.I)
            if match:
                target = self._seen_usernames.get(int(message["chat"]["id"]), {}).get(match.group(1).casefold(), {})
        if not target:
            id_match = re.search(r"(?:tg://user\?id=|(?:user\s*)?#?)(\d{5,})", text, re.I)
            if id_match:
                target = {"id": int(id_match.group(1)), "first_name": id_match.group(1)}
        if not target:
            self._send(message, "Укажи участника: ответь на его сообщение, отметь его через Telegram или пришли его ID/ссылку. По одному имени я не буду выбирать человека наугад.")
            # Целевая модерация не выполнена (нет цели): сохраняем сообщение в истории
            # группы как обычное, но не запускаем реакцию/ответ бота на него.
            user = message.get("from") or {}
            chat = int(message["chat"]["id"])
            if user.get("id") and user.get("username"):
                usernames = self._seen_usernames.setdefault(chat, {})
                username = user["username"].casefold()
                if usernames.get(username) != dict(user):
                    usernames[username] = dict(user)
                    self.state.save()
            self._store(message, user, learn_words=False)
            return True
        if target:
            proxy = dict(message)
            proxy["reply_to_message"] = {"from": target}
            self._run_moderation(proxy, name, duration, anonymous_admin,
                                 make_group_id(message["chat"]["id"]))
        return True

    def _handle_my_chat_member(self, event: dict) -> None:
        """Automatically register a group when Telegram reports that the bot was added."""
        chat = event.get("chat") or {}
        if chat.get("type") not in ("group", "supergroup"):
            return
        new_member = event.get("new_chat_member") or {}
        old_member = event.get("old_chat_member") or {}
        new_status = new_member.get("status")
        old_status = old_member.get("status")
        if new_status not in ("member", "administrator", "creator") or new_status == old_status:
            return
        try:
            bot_id = self.api.call("getMe").get("id")
            if (new_member.get("user") or {}).get("id") != bot_id:
                return
            admins = self.api.call("getChatAdministrators", {"chat_id": chat["id"]})
        except (ApiError, AttributeError, TypeError) as error:
            log.warning("не удалось зарегистрировать добавленную группу: %s", error)
            return
        creator = next((item.get("user", {}) for item in admins if item.get("status") == "creator"), None)
        if not creator or not creator.get("id"):
            log.warning("Telegram не вернул создателя добавленной группы %s", chat["id"])
            return
        owner_id = int(creator["id"])
        group_id = make_group_id(chat["id"])
        title = str(chat.get("title") or chat["id"])
        save = getattr(self.repository, "save_group_owner", None)
        if callable(save):
            save(group_id, int(chat["id"]), owner_id, title)
        else:
            record = {"group_id": str(group_id), "chat_id": int(chat["id"]),
                      "owner_user_id": owner_id, "title": title}
            self._owner_groups.setdefault(owner_id, {})[record["group_id"]] = record
        set_role = getattr(self.repository, "set_group_role", None)
        if callable(set_role):
            set_role(group_id, owner_id, 5, str(creator.get("first_name") or "Создатель"), owner_id)
        log.info("группа %s автоматически добавлена в управление владельца %s", chat["id"], owner_id)

    def _send_command_info(self, message, name: str) -> None:
        if name == "privacy":
            self._send(message,
                "Политика конфиденциальности Бубена\n\n"
                "Для авторизации Mini App использует данные Telegram. "
                "Профиль и переписки Mini App сохраняются в базе данных сервиса "
                "и привязываются к вашему Telegram-аккаунту.\n\n"
                "Отдельный чат можно удалить в боковом меню Mini App. "
                "Очистка данных браузера сама по себе не удаляет серверную историю. "
                "Голосовой ввод может обрабатываться сервисом распознавания речи "
                "вашего браузера или телефона.")
        elif name == "condition":
            self._send(message,
                "Условия использования Бубена\n\n"
                "Бубен предоставляет ответы и инструменты для общения, обучения и работы с текстом. "
                "Ответы могут содержать ошибки и не заменяют консультацию профильного специалиста.\n\n"
                "Запрещено использовать сервис для незаконных, оскорбительных или вредоносных действий. "
                "Сервис предоставляется «как есть», без гарантии бесперебойной работы.")
        elif name == "model":
            self._send(message,
                "Режимы Бубена\n\n"
                "Buben Bot - отвечает на основе локальной базы знаний и собственного алгоритма.\n"
                "Buben Human - режим для естественного общения и ролевых диалогов.\n"
                "Buben Code - режим для написания, объяснения и разбора кода.\n\n"
                "Переключение режимов доступно в Mini App.")
    
    def _run_private(self, message, name: str, argument: str = "") -> None:
        if name in KNOWN_COMMANDS:
            self._send_command_info(message, name)
        if name == "start":
            self._send_private_start(message)
            return
        if name == "help":
            self._send(message,
                "Справка по управлению Бубеном в личке:\n"
                "/groups — мои группы и кнопки управления\n"
                "/import — импорт JSON-архива выбранной группы\n"
                "/testbot — проверить TXT без записи в постоянную базу.")
            return
        if name == "groups":
            self._show_owned_groups(message, int(message["from"]["id"]))
            return
        if name in ("import", "testbot"):
            owner_id = int(message["from"]["id"])
            group_key = self.selected_groups.get(owner_id)
            group = self._get_owned_group(owner_id, group_key) if group_key else None
            if not group:
                self._send(message, "Сначала выберите группу командой /groups.")
                self._show_owned_groups(message, owner_id)
                return
            if not self._verify_group_access(group):
                self._send(message, "Бубен больше не состоит в этой группе. Добавьте его обратно и повторите.")
                return
            self.pending_private_upload[owner_id] = (group_key, name, self.clock() + 600)
            self._send(message,
                "Прикрепите Telegram Desktop JSON-архив выбранной группы."
                if name == "import" else
                "Прикрепите TXT для проверки. Файл не будет сохранён в постоянную базу.")
            return
        self._send(message, "Неизвестная команда. Напишите /help.")

    def _show_owned_groups(self, message, owner_id: int) -> None:
        groups = self._list_owned_groups(owner_id)
        if not groups:
            self._send(message,
                "Пока нет групп, добавленных в управление. Сначала добавьте Бубена в нужную Telegram-группу. "
                "После добавления Telegram автоматически зарегистрирует группу в личке.")
            return
        keyboard = [[{"text": str(item.get("title") or item["chat_id"])[:60],
                      "callback_data": "buben_pick:" + str(item["group_id"])}]
                    for item in groups[:30]]
        self._send(message, "Ваши группы. Выберите, с какой работать:", {"inline_keyboard": keyboard})

    def _show_private_group_status(self, message, group: dict) -> None:
        group_id = make_group_id(int(group["chat_id"]))
        messages = list(self.repository.iter_messages(group_id))
        participants = list(self.repository.iter_participants(group_id))
        local_examples = self.repository.get_learned_replies(group_id) if hasattr(
            self.repository, "get_learned_replies") else []
        shared_examples = self.repository.get_shared_learned_replies() if hasattr(
            self.repository, "get_shared_learned_replies") else []
        get_sources = getattr(self.repository, "get_group_import_sources", None)
        imported = get_sources(group_id) if callable(get_sources) else []
        get_teacher = getattr(self.repository, "get_teacher_status", None)
        teacher = get_teacher(group_id) if callable(get_teacher) else None
        source_lines = ["• Новые сообщения из подключённой Telegram-группы (живая история)."]
        for source in imported[:8]:
            source_lines.append(
                f"• Архив Telegram Desktop: {source['source_format']}, снимок "
                f"{source['snapshot_at']:%d.%m.%Y %H:%M} UTC."
            )
        if not imported:
            source_lines.append("• Импортированных архивов в журнале пока нет.")
        teacher_line = (
            f"Teacher: обработано {teacher['processed_jobs']}, ожидает {teacher['pending_jobs']}, "
            f"ошибок/застрявших {teacher['jobs_with_errors']}/{teacher['stalled_jobs']}."
            if teacher else "Teacher: статистика недоступна."
        )
        self._send(message,
            f"Состояние синхронизации: {group.get('title') or group['chat_id']}\n"
            "• Владелец группы подтверждён через Telegram.\n"
            "• Бубен сейчас состоит в группе.\n"
            f"• В истории: {len(messages)} сообщений, участников: {len(participants)}.\n"
            f"• Примеров ответов этой группы: {len(local_examples)}.\n"
            f"• Общих примеров знаний: {len(shared_examples)}.\n"
            f"• {teacher_line}\n\n"
            "Источники синхронизации:\n" + "\n".join(source_lines) +
            "\n\nTXT через /testbot проверяется временно и в эти счётчики не добавляется."
        )

    def _list_owned_groups(self, owner_id: int) -> list[dict]:
        load = getattr(self.repository, "list_owned_groups", None)
        if callable(load):
            return load(owner_id)
        return list(self._owner_groups.get(owner_id, {}).values())

    def _get_owned_group(self, owner_id: int, group_key: str | None) -> dict | None:
        if not group_key:
            return None
        load = getattr(self.repository, "get_owned_group", None)
        if callable(load):
            return load(owner_id, group_key)
        return self._owner_groups.get(owner_id, {}).get(group_key)

    def _verify_bot_in_group(self, chat_id: int) -> bool:
        try:
            member = self.api.call("getChatMember", {
                "chat_id": chat_id, "user_id": self.api.call("getMe").get("id")})
        except (ApiError, AttributeError, TypeError):
            return False
        return member.get("status") in ("administrator", "member", "creator")

    def _verify_group_access(self, group: dict) -> bool:
        try:
            admins = self.api.call("getChatAdministrators", {"chat_id": group["chat_id"]})
        except ApiError as error:
            log.warning("не удалось перепроверить владельца группы: %s", error)
            return False
        creator = next((item.get("user", {}) for item in admins
                        if item.get("status") == "creator"), None)
        return bool(creator and creator.get("id") == group.get("owner_user_id")
                    and self._verify_bot_in_group(int(group["chat_id"])))

    def _receive_private_upload(self, message: dict, owner_id: int) -> None:
        pending = self.pending_private_upload.get(owner_id)
        if not pending or pending[2] <= self.clock():
            self.pending_private_upload.pop(owner_id, None)
            self._send(message, "Сначала выберите группу и действие через /groups.")
            return
        group_key, mode, _expires = pending
        group = self._get_owned_group(owner_id, group_key)
        if not group or not self._verify_group_access(group):
            self.pending_private_upload.pop(owner_id, None)
            self._send(message, "Не удалось подтвердить владельца или присутствие Бубена в группе.")
            return
        if mode == "import":
            document = message.get("document") or {}
            if not str(document.get("file_name") or "").casefold().endswith(".json"):
                self._send(message, "Для импорта нужен Telegram Desktop JSON-архив.")
                return
            self.pending_private_upload.pop(owner_id, None)
            self._import_archive(message, int(group["chat_id"]))
            return
        if mode == "testbot":
            self.pending_private_upload.pop(owner_id, None)
            self._preview_training_txt(message, int(group["chat_id"]))
            return

    def _preview_training_txt(self, message: dict, chat_id: int) -> None:
        document = message.get("document") or {}
        filename = str(document.get("file_name") or "")
        file_id = document.get("file_id")
        size = document.get("file_size")
        if not filename.casefold().endswith(".txt"):
            self._send(message, "Для тестирования нужен файл .txt.")
            return
        if not file_id or (isinstance(size, int) and size > 5 * 1024 * 1024):
            self._send(message, "Файл пустой или превышает 5 МБ.")
            return
        try:
            raw = self.api.download_file(file_id, max_bytes=5 * 1024 * 1024)
            if b"\x00" in raw:
                raise ValueError("Файл не похож на текстовый TXT.")
            try:
                content = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                content = raw.decode("cp1251")
            from ..training import extract_pairs
            examples = extract_pairs(content, max_pairs=50000)
            if not examples:
                self._send(message, "Не нашёл пар реплик. Нужен диалог построчно: вопрос, следующая строка — ответ.")
                return
            preview = []
            for prompt, expected, _intent in examples[:3]:
                actual = self.responses.respond(chat_id, prompt, DEFAULT_NAMES, use_llm=True)
                preview.append(f"Вопрос: {prompt[:180]}\nОжидаемый ответ: {expected[:180]}\nОтвет Бубена: {actual[:240]}")
            self._send(message,
                f"Проверка завершена. В TXT найдено {len(examples)} пар. Показаны первые {min(3, len(examples))} теста:\n\n"
                + "\n\n".join(preview)
                + "\n\nТестовый файл не сохранён. Он не изменил историю группы, общую базу знаний, словари или очередь Teacher.")
        except Exception as error:
            log.exception("не удалось проверить тестовый TXT")
            self._send(message, f"Не получилось проверить TXT: {type(error).__name__}.")

    def _send_private_start(self, message) -> None:
        self._send(
            message,
            "Привет! Я Бубен. Добавьте меня в группу — буду там общаться.",
            reply_markup={"inline_keyboard": [
                [{"text": "📂 Мои группы", "callback_data": "buben_show_groups"}],
                [{"text": "📥 Импорт JSON", "callback_data": "buben_mode:import"},
                 {"text": "🧪 Проверить TXT", "callback_data": "buben_mode:testbot"}],
            ]},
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
            group_id = make_group_id(message["chat"]["id"])
            previous_text = ""
            if (message.get("edit_date") and user.get("id") is not None
                    and message.get("message_id") is not None):
                get_message = getattr(self.repository, "get_message", None)
                if callable(get_message):
                    previous = get_message(make_message_id(
                        group_id, int(message["message_id"])
                    ))
                    previous_text = str(getattr(previous, "text", "") or "")
            self.history.store(message)
            # Queue every opted-in human text message for asynchronous group study.
            # Groq runs in a separate worker and never delays this Telegram update.
            enqueue_teacher = getattr(self.repository, "enqueue_teacher_message", None)
            message_text = str(message.get("text") or message.get("caption") or "")
            if (self.queue_for_teacher and callable(enqueue_teacher)
                    and message_text.strip() and message.get("message_id") is not None):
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
                remove_words = getattr(
                    self.repository, "remove_group_word_observations", None
                )
                if callable(observe) or callable(remove_words):
                    try:
                        old_words = (
                            {word for word, _ in extract_word_observations(previous_text)}
                            if previous_text else set()
                        )
                        new_words = {word for word, _ in observations}
                        removed = sorted(old_words - new_words)
                        added = [
                            (word, category) for word, category in observations
                            if word not in old_words
                        ]
                        if removed and callable(remove_words):
                            remove_words(group_id, int(user["id"]), removed)
                        if added and callable(observe):
                            observe(group_id, int(user["id"]), added)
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
                local_add = getattr(self.repository, "add_local_learned_replies", None)
                if callable(local_add):
                    local_add(group_id, int(user['id']), examples,
                              prompt_user_id=int(parent_id or 0))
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
        speaker = message.get("from") or {}
        speaker_name = " ".join(filter(None, (speaker.get("first_name"), speaker.get("last_name")))).strip()
        reply = self.responses.respond(
            chat, text, names,
            reply_to_bot=replied_to,
            replied_to_text=str((message.get("reply_to_message") or {}).get("text") or ""),
            use_llm=speaker.get("id") not in self.state.opted_out,
            speaker_name=speaker_name,
            user_id=speaker.get("id"),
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
                if (self.queue_for_teacher and callable(enqueue_teacher)
                        and bot_author.get("id") is not None):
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


    ROLE_NAMES = {
        1: "Младший модератор",
        2: "Старший модератор",
        3: "Младший админ",
        4: "Старший админ",
        5: "Создатель",
    }

    def _role_for(self, chat_id: int, group_id, user_id: int) -> int:
        getter = getattr(self.repository, "get_group_role", None)
        role = getter(group_id, user_id) if callable(getter) else None
        try:
            member = self.api.call("getChatMember", {"chat_id": chat_id, "user_id": user_id})
        except ApiError:
            return int(role.get("role", 0)) if role else 0
        # Telegram's actual creator status overrides stale role records from older versions.
        if member.get("status") == "creator":
            return 5
        if role:
            return int(role.get("role", 0))
        if member.get("status") == "administrator":
            return 4
        return 0

    @staticmethod
    def _member_name(user: dict) -> str:
        name = " ".join(str(user.get(key) or "").strip() for key in ("first_name", "last_name")).strip()
        if not name:
            name = ("@" + str(user["username"])) if user.get("username") else str(user.get("id", "Участник"))
        return name[:80]

    def _run_moderation(self, message, name: str, argument: str, anonymous_admin: bool, group_id) -> None:
        chat_id = int(message["chat"]["id"])
        actor = message.get("from") or {}
        actor_id = actor.get("id")
        if not actor_id:
            self._send(message, "Нужно отправить команду от своего аккаунта.")
            return
        actor_role = 4 if anonymous_admin else self._role_for(chat_id, group_id, int(actor_id))
        if name == "admins":
            try:
                telegram_admins = self.api.call("getChatAdministrators", {"chat_id": chat_id})
            except ApiError:
                telegram_admins = []
            roles = {}
            getter = getattr(self.repository, "list_group_roles", None)
            if callable(getter):
                for item in getter(group_id):
                    roles[int(item["user_id"])] = item
            for item in telegram_admins:
                user = item.get("user") or {}
                uid = user.get("id")
                if uid is None:
                    continue
                status = item.get("status")
                display = self._member_name(user)
                if user.get("username"):
                    display += f" (@{user['username']})"
                if status == "creator":
                    roles[int(uid)] = {"user_id": int(uid), "role": 5, "display_name": display}
                else:
                    roles.setdefault(int(uid), {
                        "user_id": int(uid), "role": 4,
                        "display_name": display,
                    })
            grouped = {level: [] for level in self.ROLE_NAMES}
            for uid, item in roles.items():
                level = int(item.get("role", 0))
                if level not in grouped:
                    continue
                user = item.get("user") or {}
                known = self._seen_usernames.get(chat_id, {})
                if not user:
                    user = next((record for record in known.values()
                                 if int(record.get("id", 0)) == int(uid)), {})
                # Always show the person's Telegram display name, never @username.
                label = self._member_name(user) if user else str(item.get("display_name") or "Участник")
                # Older role records may contain a username appended to display_name.
                label = re.sub(r"\s+\(@[A-Za-z0-9_]{5,32}\)$", "", label).strip()
                grouped[level].append((label[:80] or "Участник", int(uid)))

            lines = ["Кто админ в этой группе:", ""]
            entities = []
            offset = len("\n".join(lines).encode("utf-16-le")) // 2 + 1
            for level in sorted(self.ROLE_NAMES, reverse=True):
                members = sorted(grouped[level], key=lambda pair: pair[0].casefold())
                if not members:
                    continue
                lines.append(f"{'⭐' * level} {self.ROLE_NAMES[level]}")
                offset += len(lines[-1].encode("utf-16-le")) // 2 + 1
                for label, uid in members:
                    prefix = "🏐 "
                    lines.append(prefix + label)
                    label_offset = offset + len(prefix.encode("utf-16-le")) // 2
                    entities.append({
                        "type": "text_mention",
                        "offset": label_offset,
                        "length": len(label.encode("utf-16-le")) // 2,
                        "user": {"id": uid},
                    })
                    offset += len(lines[-1].encode("utf-16-le")) // 2 + 1
                lines.append("")
                offset += 1
            roster_text = "\n".join(lines).rstrip() if entities else "Кто админ в этой группе:\n\nПока никого нет."
            self._send(message, roster_text, entities=entities)
            return

        if name in {"promote", "demote"}:
            if actor_role < 5:
                self._send(message, "Повышать и снимать роли может только создатель группы.")
                return
        elif name in {"ban", "unban"}:
            if actor_role < 2:
                self._send(message, "Для бана нужен уровень 2 или выше.")
                return
        elif actor_role < 1:
            self._send(message, "У тебя нет прав модератора.")
            return

        replied = message.get("reply_to_message") or {}
        target = replied.get("from") or {}
        if name == "unban" and not target.get("id"):
            try:
                target_id = int(argument.strip())
            except (TypeError, ValueError):
                self._send(message, "Укажи участника ответом на его сообщение или пришли Telegram ID.")
                return
            target_name = str(target_id)
        else:
            target_id = target.get("id")
            target_name = self._member_name(target) if target else ""
            if not target_id:
                self._send(message, "Ответь командой на сообщение нужного участника.")
                return
            if target.get("is_bot") or int(target_id) == int(actor_id):
                self._send(message, "С этим участником так нельзя.")
                return
            target_role = self._role_for(chat_id, group_id, int(target_id))
            if target_role >= actor_role:
                self._send(message, "Нельзя менять роль или применять наказание к участнику с равным или более высоким уровнем.")
                return

        try:
            if name == "promote":
                try:
                    level = int(argument.strip())
                except (TypeError, ValueError):
                    level = 0
                if level not in (1, 2, 3, 4):
                    self._send(message, "Укажи уровень от 1 до 4. Пятый уровень закреплён за создателем группы.")
                    return
                setter = getattr(self.repository, "set_group_role", None)
                if not callable(setter):
                    self._send(message, "Хранилище ролей недоступно.")
                    return
                setter(group_id, int(target_id), level, target_name, int(actor_id))
                username = str(target.get("username") or "").strip().lstrip("@")
                display_label = username or target_name
                role_phrases = {
                    1: "младшим модератором",
                    2: "старшим модератором",
                    3: "младшим админом",
                    4: "старшим админом",
                }
                self._send(
                    message,
                    f"✅ ({display_label}) назначен(а) {role_phrases[level]} [{level}]",
                )
            elif name == "demote":
                setter = getattr(self.repository, "set_group_role", None)
                if callable(setter):
                    setter(group_id, int(target_id), 0, target_name, int(actor_id))
                self._send(message, f"Роль {target_name} снята.")
            elif name == "mute":
                duration = re.fullmatch(r"(?:(\d+)([mhd]))?", argument.strip().casefold())
                amount, unit = (int(duration.group(1)), duration.group(2)) if duration and duration.group(1) else (10, "m")
                seconds = amount * {"m": 60, "h": 3600, "d": 86400}[unit]
                if amount < 1 or seconds > 366 * 86400:
                    self._send(message, "Срок мута: от 1 минуты до 366 дней. Например /mute 10m.")
                    return
                self.api.call("restrictChatMember", {"chat_id": chat_id, "user_id": int(target_id),
                    "until_date": int(self.now()) + seconds, "use_independent_chat_permissions": True,
                    "permissions": {"can_send_messages": False, "can_send_audios": False,
                        "can_send_documents": False, "can_send_photos": False, "can_send_videos": False,
                        "can_send_video_notes": False, "can_send_voice_notes": False,
                        "can_send_polls": False, "can_send_other_messages": False,
                        "can_add_web_page_previews": False}})
                self._send(message, f"{target_name} получил мут на {amount}{unit}.")
            elif name == "unmute":
                self.api.call("restrictChatMember", {"chat_id": chat_id, "user_id": int(target_id),
                    "use_independent_chat_permissions": True,
                    "permissions": {"can_send_messages": True, "can_send_audios": True,
                        "can_send_documents": True, "can_send_photos": True, "can_send_videos": True,
                        "can_send_video_notes": True, "can_send_voice_notes": True,
                        "can_send_polls": True, "can_send_other_messages": True,
                        "can_add_web_page_previews": True}})
                self._send(message, f"Мут с {target_name} снят.")
            elif name == "ban":
                self.api.call("banChatMember", {"chat_id": chat_id, "user_id": int(target_id)})
                self._send(message, f"{target_name} забанен.")
            elif name == "unban":
                self.api.call("unbanChatMember", {"chat_id": chat_id, "user_id": int(target_id), "only_if_banned": True})
                self._send(message, f"Бан с {target_name} снят.")
        except ApiError as error:
            log.warning("не удалось выполнить действие модерации %s: %s", name, error)
            self._send(message, "Telegram не выполнил действие. Проверь, что Бубен — администратор группы и у него есть право блокировать участников.")

    def _run(self, message, name, argument, anonymous_admin) -> None:
        if name not in KNOWN_COMMANDS:
            return
        self._send_command_info(message, name)
        return
        chat = message["chat"]["id"]
        if name in ADMIN_COMMANDS and not self._is_admin(message, anonymous_admin):
            self._send(message, "Эта команда только для админов.")
            return
        group_id = make_group_id(chat)
        if name in {"admins", "promote", "demote", "mute", "unmute", "ban", "unban"}:
            self._run_moderation(message, name, argument, anonymous_admin, group_id)
            return

        if name == "start":
            names = self.state.names.get(chat, DEFAULT_NAMES)
            self._send(message,
                f"Я Бубен. Обращайтесь ко мне по имени «{names[0]}» — и я подключусь к разговору. "
                "Историю этой группы я изучаю автоматически.")
        elif name == "help":
            listing = "\n".join(f"/{c} — {d}" for c, d in COMMANDS if c != "start")
            self._send(message, "Команды этой группы:\n" + listing +
                       "\n\nУправление группами, импорт и проверка TXT доступны только в личке Бубена.")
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
        elif name == "progress":
            get_progress = getattr(self.repository, "get_learning_progress", None)
            if not callable(get_progress):
                self._send(message, "Статистика обучения недоступна в этом хранилище.")
                return
            progress = get_progress(group_id)
            get_teacher = getattr(self.repository, "get_teacher_status", None)
            teacher = get_teacher(group_id) if callable(get_teacher) else None
            lines = [
                "Прогресс обучения в этой группе:",
                f"• В истории: {progress['messages']} сообщений, "
                f"{progress['participants']} участников.",
                f"• Словарь слов: {progress['unique_words']} уникальных, "
                f"{progress['word_observations']} наблюдений.",
                f"• Выученные пары «вопрос → ответ»: {progress['learned_replies']} "
                f"({progress['learned_occurrences']} повторов). Они работают без Groq.",
                f"• Локальные заметки знаний: {progress['knowledge_items']}.",
                f"• Ответы без Groq: {progress['local_answers']}, уточнений: "
                f"{progress['clarifications']}, запасных ответов: {progress['fallbacks']}, "
                f"защита от путаницы личностей: {progress['identity_guards']}.",
            ]
            if teacher:
                lines.append(
                    f"• Фоновый Groq Teacher: обработано {teacher['processed_jobs']}, "
                    f"ожидает {teacher['pending_jobs']}, ошибок/застрявших "
                    f"{teacher['jobs_with_errors']}/{teacher['stalled_jobs']}."
                )
            else:
                lines.append(
                    "• Фоновый Groq Teacher: статистика недоступна "
                    "(локальное обучение работает без него)."
                )
            lines.append("")
            lines.append(
                "Без Groq бот запоминает слова, явные пары ответов из Telegram-ответов "
                "и историю группы; выученные пары используются при похожих вопросах."
            )
            self._send(message, "\n".join(lines))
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
            # Prefer the durable per-group word ledger so edits, removals and
            # progress counters share one source of truth. Fall back to saved
            # history for legacy archives imported before word learning existed.
            get_words = getattr(self.repository, "get_group_words", None)
            found = get_words(group_id, limit=25) if callable(get_words) else []
            if not found:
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
                self._send(message, "Пока в истории этой группы нет слов для словаря. Я начну собирать их из новых сообщений.")
                return
            listing = "\n".join(
                f"• {item['word']} — {item['category']} ({item['occurrences']} сообщ.)"
                for item in found
            )
            self._send(message, "Слова, которые я заметил в этой группе:\n" + listing)
        elif name == "privacy":
            self._send(message, "История переписки хранится отдельно для каждой группы. "
                       "Для анализа могут использоваться фрагменты сообщений этой группы; Telegram ID и имена пользователей не передаются. "
                       "Ссылки, телефоны, email и @username маскируются, но другие личные сведения, написанные в тексте, могут остаться. "
                       "/forget_me удаляет ваши сообщения и ваши вклады в общую базу; "
                       "/remember_me снова разрешает сохранять новые сообщения.")
        elif name in ("forget_me", "remember_me"):
            self._consent(message, name == "forget_me")

    def _handle_callback(self, query: dict) -> None:
        data = str(query.get("data") or "")
        message = query.get("message") or {}
        user = query.get("from") or {}
        chat_info = message.get("chat") or {}
        if data == "buben_show_groups":
            owner_id = user.get("id")
            if chat_info.get("type") != "private" or not owner_id or chat_info.get("id") != owner_id:
                self.api.call("answerCallbackQuery", {"callback_query_id": query.get("id", ""),
                    "text": "Откройте личный чат с Бубеном.", "show_alert": True})
                return
            self.api.call("answerCallbackQuery", {"callback_query_id": query.get("id", "")})
            self._show_owned_groups(message, int(owner_id))
            return
        if data.startswith(("buben_pick:", "buben_mode:")):
            owner_id = user.get("id")
            if chat_info.get("type") != "private" or not owner_id or chat_info.get("id") != owner_id:
                self.api.call("answerCallbackQuery", {
                    "callback_query_id": query.get("id", ""),
                    "text": "Управление доступно только в личном чате владельца.",
                    "show_alert": True,
                })
                return
            if data.startswith("buben_pick:"):
                group_key = data.split(":", 1)[1]
                group = self._get_owned_group(int(owner_id), group_key)
                if not group:
                    self.api.call("answerCallbackQuery", {
                        "callback_query_id": query.get("id", ""),
                        "text": "Группа не найдена среди ваших групп.",
                        "show_alert": True,
                    })
                    return
                self.selected_groups[int(owner_id)] = group_key
                self.api.call("answerCallbackQuery", {"callback_query_id": query.get("id", "")})
                self._send(message,
                    f"Выбрана группа: {group.get('title') or group['chat_id']}\n"
                    "Выберите действие. Перед загрузкой я повторно проверю, что Бубен состоит в группе.",
                    reply_markup={"inline_keyboard": [
                        [{"text": "📊 Состояние и источники", "callback_data": "buben_mode:status"}],
                        [
                            {"text": "📥 Импорт истории JSON", "callback_data": "buben_mode:import"},
                            {"text": "🧪 Проверить TXT", "callback_data": "buben_mode:testbot"},
                        ],
                    ]})
                return
            mode = data.split(":", 1)[1]
            group_key = self.selected_groups.get(int(owner_id))
            group = self._get_owned_group(int(owner_id), group_key) if group_key else None
            if mode not in ("import", "testbot", "status"):
                self.api.call("answerCallbackQuery", {
                    "callback_query_id": query.get("id", ""),
                    "text": "Неизвестное действие.",
                    "show_alert": True,
                })
                return
            if not group:
                self.api.call("answerCallbackQuery", {"callback_query_id": query.get("id", ""),
                    "text": "Сначала выберите группу.", "show_alert": True})
                self._show_owned_groups(message, int(owner_id))
                return
            if not self._verify_group_access(group):
                self.api.call("answerCallbackQuery", {
                    "callback_query_id": query.get("id", ""),
                    "text": "Не удалось подтвердить привязку или присутствие Бубена в группе.",
                    "show_alert": True,
                })
                return
            self.api.call("answerCallbackQuery", {"callback_query_id": query.get("id", "")})
            if mode == "status":
                self._show_private_group_status(message, group)
                return
            self.pending_private_upload[int(owner_id)] = (group_key, mode, self.clock() + 600)
            instruction = ("Прикрепите Telegram Desktop JSON-архив этой группы. "
                           "Импорт будет записан в историю выбранной группы."
                           if mode == "import" else
                           "Прикрепите TXT. Я проверю до 3 примеров ответов на текущем Бубене. "
                           "Файл и тестовые пары не будут сохранены в историю, словари или Teacher.")
            self._send(message, instruction)
            return
        if data != "buben_testbot_upload" or not message.get("chat"):
            self.api.call("answerCallbackQuery", {"callback_query_id": query.get("id", "")})
            return
        self.api.call("answerCallbackQuery", {"callback_query_id": query.get("id", "")})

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

    def _send(self, message, text: str, reply_markup: dict | None = None,
              entities: list[dict] | None = None) -> None:
        try:
            params = {
                "chat_id": message["chat"]["id"], "text": text[:4000],
                "reply_parameters": {"message_id": message["message_id"],
                                     "allow_sending_without_reply": True}}
            if reply_markup:
                params["reply_markup"] = reply_markup
            if entities:
                params["entities"] = entities
            return self.api.call("sendMessage", params)
        except ApiError as error:
            log.warning("%s", error)
            return None
