"""Внутренние границы импорта. Реализации появятся на этапах 2–4."""
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import UUID

from ..models import Message, RawRecord


class ExportParser(Protocol):
    def iter_records(self, path: Path) -> Iterator[RawRecord]:
        """Потоково отдаёт исходные записи, не изменяя их."""
        ...


@dataclass(frozen=True, slots=True)
class StoredRecord:
    record: RawRecord
    import_id: UUID
    source_order: int


class Normalizer(Protocol):
    version: int

    def normalize(self, group_id: UUID, stored: StoredRecord) -> Message:
        """Чистая функция от записи: позволяет повторную обработку без архива."""
        ...


class RawRecordStore(Protocol):
    def iter_raw(self, group_id: UUID) -> Iterator[StoredRecord]: ...
