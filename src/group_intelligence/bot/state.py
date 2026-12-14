"""Настройки, которые должны переживать перезапуск. Текстов сообщений здесь нет."""
import json
import os
from pathlib import Path


class State:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.paused: set[int] = set()
        self.opted_out: set[int] = set()
        self.names: dict[int, list[str]] = {}
        if path.exists():
            # повреждённый файл останавливает запуск: иначе пропали бы отказы /forget_me
            data = json.loads(path.read_text(encoding="utf-8"))
            self.paused = set(data["paused"])
            self.opted_out = set(data["opted_out"])
            self.names = {int(k): v for k, v in data["names"].items()}
        else:
            self.save()  # сразу проверяет, что каталог доступен для записи

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps({
            "paused": sorted(self.paused), "opted_out": sorted(self.opted_out),
            "names": self.names}, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, self.path)
