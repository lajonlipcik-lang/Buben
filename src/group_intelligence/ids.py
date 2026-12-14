"""Детерминированные идентификаторы: повторный импорт даёт те же ID."""
from uuid import UUID, uuid5

# Фиксированное пространство имён. Изменение сломает все сохранённые связи.
_NAMESPACE = UUID("6f1c7a52-3b0e-4d8a-9c41-2e5a8b9d0f17")


def make_group_id(telegram_chat_id: int) -> UUID:
    return uuid5(_NAMESPACE, f"group:{telegram_chat_id}")


def make_message_id(group_id: UUID, telegram_message_id: int) -> UUID:
    return uuid5(_NAMESPACE, f"message:{group_id}:{telegram_message_id}")


def make_participant_id(group_id: UUID, telegram_peer_id: str) -> UUID:
    """telegram_peer_id — как в JSON-экспорте: 'user123', 'channel456'."""
    return uuid5(_NAMESPACE, f"participant:{group_id}:peer:{telegram_peer_id}")


def make_participant_id_from_name(group_id: UUID, display_name: str) -> UUID:
    """Запасной вариант (HTML). Тёзки получат один ID."""
    return uuid5(_NAMESPACE, f"participant:{group_id}:name:{display_name}")


def make_import_id(group_id: UUID, source_checksum: str) -> UUID:
    """Тот же файл той же группы даёт тот же import_id."""
    return uuid5(_NAMESPACE, f"import:{group_id}:{source_checksum}")

def telegram_desktop_chat_id(chat_type: str, export_chat_id: int) -> int:
    """Convert Telegram Desktop's MTProto peer ID to the Bot API dialog ID."""
    if not isinstance(export_chat_id, int) or isinstance(export_chat_id, bool) or export_chat_id <= 0:
        raise ValueError("в Telegram Desktop экспорте должен быть положительный числовой id чата")
    if chat_type in {"private_group", "public_group"}:
        return -export_chat_id
    if chat_type in {"private_supergroup", "public_supergroup", "private_channel", "public_channel"}:
        return -(1_000_000_000_000 + export_chat_id)
    if chat_type in {"personal_chat", "bot_chat"}:
        return export_chat_id
    raise ValueError(f"неподдерживаемый тип чата Telegram Desktop: {chat_type!r}")

