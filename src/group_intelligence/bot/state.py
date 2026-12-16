"""Persistent chat settings and per-user privacy choices."""
import json
import os
from pathlib import Path


class State:
    def __init__(self, path: Path, repository=None) -> None:
        self.path = path
        self.repository = repository
        self.paused: set[int] = set()
        self.opted_out: set[int] = set()
        self.names: dict[int, list[str]] = {}
        self.seen_usernames: dict[int, dict[str, dict]] = {}
        if repository is not None:
            data = repository.load_bot_state()
            self.paused = set(data.get("paused", ()))
            self.opted_out = set(data.get("opted_out", ()))
            self.names = {int(k): v for k, v in data.get("names", {}).items()}
            self.seen_usernames = {int(chat): users for chat, users in data.get("seen_usernames", {}).items()}
        elif path.exists():
            # A broken local state file must stop startup; otherwise privacy opt-outs vanish.
            data = json.loads(path.read_text(encoding="utf-8"))
            self.paused = set(data["paused"])
            self.opted_out = set(data["opted_out"])
            self.names = {int(k): v for k, v in data["names"].items()}
            self.seen_usernames = {
                int(chat): users for chat, users in data.get("seen_usernames", {}).items()
            }
        else:
            self.save()

    def save(self) -> None:
        data = {
            "paused": sorted(self.paused),
            "opted_out": sorted(self.opted_out),
            "names": self.names,
            "seen_usernames": self.seen_usernames,
        }
        if self.repository is not None:
            self.repository.save_bot_state(data)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, self.path)
