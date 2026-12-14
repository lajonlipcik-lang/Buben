from dataclasses import dataclass, field
from enum import StrEnum
from hashlib import sha256


class SourceFormat(StrEnum):
    TELEGRAM_JSON = "telegram_json"
    TELEGRAM_HTML = "telegram_html"


@dataclass(frozen=True, slots=True)
class RawRecord:
    """Исходный фрагмент экспорта для одного сообщения, дословно.

    Хранится строкой, чтобы нормализация не могла его изменить и чтобы
    сообщения можно было обработать повторно без архива.
    """
    source_format: SourceFormat
    payload: str = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.payload, str) or not self.payload:
            raise ValueError("payload должен быть непустой строкой")

    @property
    def checksum(self) -> str:
        return sha256(self.payload.encode("utf-8")).hexdigest()
