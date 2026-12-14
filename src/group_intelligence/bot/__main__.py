"""Запуск: python -m group_intelligence.bot (long polling)."""
import logging
import os
import sys
import time
from pathlib import Path

from .api import ApiError, BotApi
from .core import COMMANDS, Bot
from .state import State
from ..postgres import PostgresMessageRepository

log = logging.getLogger("group_intelligence.bot")


def poll(api, bot, offset: int) -> int:
    updates = api.call("getUpdates", {
        "offset": offset, "timeout": 50,
        "allowed_updates": ["message", "edited_message"]}, timeout=60)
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
    try:
        allowed = {int(x) for x in os.environ.get("ALLOWED_CHAT_IDS", "").split(",")
                   if x.strip()}
    except ValueError:
        sys.exit("ALLOWED_CHAT_IDS: числа через запятую")
    if not allowed:
        sys.exit("Задайте ALLOWED_CHAT_IDS: ID групп через запятую")
    if not os.environ.get("DATABASE_URL", "").strip():
        sys.exit("Задайте DATABASE_URL: Бубен хранит историю в PostgreSQL")
    try:
        PostgresMessageRepository.apply_migrations()
        repository = PostgresMessageRepository()
    except Exception as error:
        sys.exit(f"Не удалось подготовить PostgreSQL ({type(error).__name__}). Проверьте DATABASE_URL и миграции.")
    api = BotApi(token)
    state = State(Path(os.environ.get("STATE_PATH", "state/bot.json")))
    me = api.call("getMe")
    api.call("deleteWebhook")
    api.call("setMyCommands", {"commands": [
        {"command": c, "description": d} for c, d in COMMANDS]})
    bot = Bot(api, state, me["username"], allowed, repository=repository)
    log.info("запущен, разрешённых чатов: %d", len(allowed))
    offset, delay = 0, 1
    while True:
        try:
            offset, delay = poll(api, bot, offset), 1
        except ApiError as error:
            if error.code in (401, 404):
                sys.exit("Telegram отклонил токен")
            log.warning("%s", error)  # 409: запущена вторая копия бота
            time.sleep(error.retry_after or delay)
            delay = min(delay * 2, 60)


if __name__ == "__main__":
    main()
