"""Запуск: python -m group_intelligence.bot (long polling)."""
import logging
import os
import sys
import time
from pathlib import Path

from .api import ApiError, BotApi
from .core import COMMANDS, PRIVATE_COMMANDS, Bot
from .state import State
from ..postgres import PostgresMessageRepository

log = logging.getLogger("group_intelligence.bot")


def poll(api, bot, offset: int) -> int:
    updates = api.call("getUpdates", {
        "offset": offset, "timeout": 50,
        "allowed_updates": ["message", "edited_message", "callback_query", "my_chat_member"]}, timeout=60)
    for update in updates:
        offset = update["update_id"] + 1
        try:
            bot.handle(update)
        except Exception as error:  # одно сообщение не должно ронять бота
            log.error("обновление %s: %s", update["update_id"], type(error).__name__)
    return offset


def main() -> None:
    logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                        format="%(levelname)s %(name)s: %(message)s")
    token = os.environ.get("BOT_TOKEN", "").strip()
    if not token:
        sys.exit("Задайте переменную BOT_TOKEN")
    if not os.environ.get("DATABASE_URL", "").strip():
        sys.exit("Задайте DATABASE_URL: Бубен хранит историю в PostgreSQL")
    try:
        PostgresMessageRepository.apply_migrations()
        repository = PostgresMessageRepository()
    except Exception as error:
        sys.exit(f"Не удалось подготовить PostgreSQL ({type(error).__name__}). Проверьте DATABASE_URL и миграции.")
    api = BotApi(token)
    state = State(Path(os.environ.get("STATE_PATH", "state/bot.json")), repository=repository)
    me = api.call("getMe")
    api.call("deleteWebhook")
    # Clear the global fallback so private-only commands never leak into group menus.
    api.call("setMyCommands", {"commands": [], "scope": {"type": "default"}})
    visible_commands = [{"command": c, "description": d} for c, d in COMMANDS]
    api.call("setMyCommands", {
        "commands": visible_commands,
        "scope": {"type": "all_group_chats"},
    })
    api.call("setMyCommands", {
        "commands": [{"command": c, "description": d} for c, d in PRIVATE_COMMANDS],
        "scope": {"type": "all_private_chats"},
    })
    bot = Bot(api, state, me["username"], repository=repository)
    # Groq handles explicit conversational turns in real time; the teacher
    # continues learning from the group asynchronously in the background.
    from ..llm import GroqResponder
    from ..teacher import GroqTeacher
    responder = GroqResponder()
    bot.responses.llm = responder if responder.enabled else None
    teacher = GroqTeacher(repository)
    # Without a Groq worker nobody would drain the queue, so do not let it grow.
    bot.queue_for_teacher = teacher.enabled
    if responder.enabled:
        log.info("Groq conversational responder enabled (model=%s)", responder.model)
    else:
        log.warning("GROQ_API_KEY missing: conversational replies use local fallback")
    if teacher.enabled:
        import threading
        threading.Thread(target=teacher.run_forever, name="buben-groq-teacher",
                         daemon=True).start()
    else:
        log.info("GROQ_API_KEY is not set; offline word/reply learning remains active")
    from .webapp import start_miniapp_server
    start_miniapp_server(repository, token, responder=responder)
    miniapp_url = os.environ.get("MINIAPP_URL", "").strip()
    if miniapp_url:
        if not miniapp_url.startswith("https://"):
            sys.exit("MINIAPP_URL должен начинаться с https://")
        api.call("setChatMenuButton", {"menu_button": {
            "type": "web_app", "text": "Открыть Бубен",
            "web_app": {"url": miniapp_url},
        }})
        log.info("кнопка Mini App настроена: %s", miniapp_url)
    else:
        log.warning("MINIAPP_URL не задан: кнопка Mini App в меню Telegram не включена")
    log.info("запущен; принимает любые группы и супергруппы")
    offset, delay = 0, 1
    while True:
        try:
            offset = poll(api, bot, offset)
            delay = 1  # успех polling: сбрасываем паузу
        except ApiError as error:
            if error.code in (401, 404):
                sys.exit("Telegram отклонил токен")
            log.warning("%s", error)  # 409: запущена вторая копия бота
            time.sleep(error.retry_after or delay)
            delay = min(delay * 2, 60)
        except Exception as error:
            # Сетевые/временные сбои не должны ронять процесс; растём паузу.
            log.warning("polling error: %s", error)
            time.sleep(delay)
            delay = min(delay * 2, 60)


if __name__ == "__main__":
    main()
