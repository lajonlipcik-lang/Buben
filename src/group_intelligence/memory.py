"""Эталонный репозиторий в памяти: для разработки движка и тестов.

Задаёт семантику, которую должна повторить PostgreSQL-реализация.
Не рассчитан на большие архивы.
"""
import json
import threading
from collections import Counter
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import wraps
from hashlib import sha256
from uuid import UUID

from .ids import make_message_id, make_participant_id
from .interfaces import (DEFAULT_LIMIT, MAX_LIMIT, ChainEnd, ChangeBatch,
                         MessageContext, MessageCursor, MessagePage, ReplyChain,
                         SaveOutcome)
from .models import (ChangeEvent, ChangeType, CorrectionType, Group,
                     IdentityCorrection, IdentitySource, ImportInfo,
                     Message, MessageVersion, Participant, SourceFormat,
                     VersionConflict)
from .serialization import message_to_dict

_SOURCE_RANK = {SourceFormat.TELEGRAM_HTML: 0, SourceFormat.TELEGRAM_JSON: 1}
_NOT_CONTENT = ("import_id", "source_order", "raw_data", "normalizer_version",
                "reply_to_message_id", "author_name")
_EARLIEST = datetime.min.replace(tzinfo=UTC)


def content_fingerprint(message: Message) -> str:
    """Что считается изменением сообщения.

    Имена людей и пути к файлам меняются от экспорта к экспорту, поэтому не входят.
    """
    data = message_to_dict(message)
    for key in _NOT_CONTENT:
        del data[key]
    if data["forwarded_from"]:
        del data["forwarded_from"]["sender_name"]
    for attachment in data["media_metadata"]:
        del attachment["file_path"]
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


@dataclass
class _Version:
    message: Message
    fingerprint: str
    recorded_at: datetime
    snapshots: set  # snapshot_at всех импортов, где встречалась версия


def _representatives(versions: list[_Version]) -> list[tuple]:
    """По одной трактовке на исходную запись: (индекс, приоритет, snapshot'ы).

    Не зависит от порядка добавления.
    """
    by_raw: dict = {}
    for index, version in enumerate(versions):
        by_raw.setdefault(version.message.raw_data, []).append(index)
    result = []
    for raw, indexes in by_raw.items():
        best = max(indexes, key=lambda i: (
            versions[i].message.normalizer_version,
            sha256(versions[i].fingerprint.encode()).hexdigest()))
        snapshots = set().union(*(versions[i].snapshots for i in indexes))
        priority = (versions[best].message.edited_at or _EARLIEST,
                    _SOURCE_RANK[raw.source_format], max(snapshots))
        result.append((best, priority, snapshots))
    return result


def _select_current(versions: list[_Version]) -> int:
    return max(_representatives(versions), key=lambda item: (
        item[1], versions[item[0]].message.raw_data.checksum))[0]


def _find_conflicts(message_id: UUID, versions: list[_Version]) -> list[VersionConflict]:
    reps = _representatives(versions)
    top = max(priority for _, priority, _ in reps)
    groups: dict = {}
    for index, (edited, rank, _), snapshots in reps:
        for snapshot in snapshots:
            groups.setdefault((edited, rank, snapshot), []).append(index)
    result = []
    for (edited, rank, snapshot), indexes in sorted(groups.items()):
        if len({versions[i].fingerprint for i in indexes}) < 2:
            continue
        source = versions[indexes[0]].message.raw_data.source_format
        result.append(VersionConflict(
            message_id, source, snapshot, None if edited == _EARLIEST else edited,
            tuple(sorted(i + 1 for i in indexes)), (edited, rank, snapshot) == top))
    return result


def _check_range(value: int, low: int, high: int, name: str) -> None:
    if not low <= value <= high:
        raise ValueError(f"{name} должен быть от {low} до {high}")


def _require(reason: str) -> None:
    if not reason.strip():
        raise ValueError("нужно указать основание")


def _locked(method):
    @wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return wrapper


class InMemoryMessageRepository:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._groups: dict[UUID, Group] = {}
        self._group_seen: dict[UUID, tuple] = {}
        self._participants: dict[UUID, Participant] = {}
        self._participant_seen: dict[UUID, tuple] = {}
        self._merged: dict[UUID, UUID] = {}
        self._imports: dict[UUID, ImportInfo] = {}
        self._versions: dict[UUID, list[_Version]] = {}
        self._current: dict[UUID, int] = {}
        self._authors: dict[UUID, UUID | None] = {}  # ручные исправления
        self._deleted: dict[UUID, tuple[datetime, str]] = {}
        self._events: dict[UUID, list[ChangeEvent]] = {}
        self._corrections: dict[UUID, list[IdentityCorrection]] = {}
        self._learned_replies: dict[UUID, dict[tuple[str, str], dict]] = {}
        self._local_learned_replies: dict[tuple, dict] = {}

    # --- запись ---
    @_locked
    def save_group(self, group: Group, *, observed_at: datetime) -> SaveOutcome:
        if observed_at.utcoffset() is None:
            raise ValueError("observed_at должен содержать часовой пояс")
        key, old = (observed_at, group.title), self._groups.get(group.id)
        if old is not None and key <= self._group_seen[group.id]:
            return SaveOutcome.UNCHANGED if group == old else SaveOutcome.HISTORY
        self._groups[group.id], self._group_seen[group.id] = group, key
        if old is None:
            return SaveOutcome.CREATED
        return SaveOutcome.UNCHANGED if group == old else SaveOutcome.UPDATED

    @_locked
    def register_import(self, info: ImportInfo) -> None:
        if info.group_id not in self._groups:
            raise ValueError("сначала сохраните группу")
        if self._imports.setdefault(info.id, info) != info:
            raise ValueError("этот импорт уже зарегистрирован с другими данными")

    @_locked
    def save_participant(self, participant: Participant, *,
                         import_id: UUID) -> SaveOutcome:
        info = self._imports.get(import_id)
        if info is None or info.group_id != participant.group_id:
            raise ValueError("импорт не зарегистрирован для этой группы")
        key = (info.snapshot_at, participant.display_name or "")
        old = self._participants.get(participant.id)
        if old is not None and key <= self._participant_seen[participant.id]:
            return SaveOutcome.UNCHANGED if participant == old else SaveOutcome.HISTORY
        self._participants[participant.id] = participant
        self._participant_seen[participant.id] = key
        if old is None:
            self._record(participant.group_id, ChangeType.PARTICIPANT_CREATED,
                         participant_id=participant.id)
            return SaveOutcome.CREATED
        if participant == old:
            return SaveOutcome.UNCHANGED
        if participant.id not in self._merged:
            self._record(participant.group_id, ChangeType.PARTICIPANT_UPDATED,
                         participant_id=participant.id)
        return SaveOutcome.UPDATED

    @_locked
    def save_message(self, message: Message) -> SaveOutcome:
        info = self._imports.get(message.import_id)
        if info is None or info.group_id != message.group_id:
            raise ValueError("импорт не зарегистрирован для этой группы")
        if info.source_format != message.raw_data.source_format:
            raise ValueError("формат записи не совпадает с форматом импорта")
        if message.participant_id is not None:
            author = self._participants.get(message.participant_id)
            if author is None or author.group_id != message.group_id:
                raise ValueError("участник не сохранён в этой группе")
        message = replace(message, reply_to_message_id=None)  # вычисляется при чтении
        fingerprint = content_fingerprint(message)
        versions = self._versions.setdefault(message.id, [])
        old = self._current.get(message.id)
        old_author = None if old is None else self._author_of(message.id)
        known = set(_find_conflicts(message.id, versions)) if versions else set()
        known_keys = {(c.source_format, c.snapshot_at, c.edited_at, c.version_numbers)
                      for c in known}

        for index, version in enumerate(versions):
            if (version.fingerprint == fingerprint
                    and version.message.raw_data == message.raw_data):
                version.snapshots.add(info.snapshot_at)
                break
        else:
            versions.append(_Version(message, fingerprint, datetime.now(UTC),
                                     {info.snapshot_at}))
            index = len(versions) - 1

        current = _select_current(versions)
        self._current[message.id] = current
        visible = message.id not in self._deleted
        new_conflict = any(
            (c.source_format, c.snapshot_at, c.edited_at, c.version_numbers)
            not in known_keys for c in _find_conflicts(message.id, versions))
        changed = old is not None and versions[current].fingerprint != versions[old].fingerprint
        ref = dict(message_id=message.id, version_number=current + 1)

        if old is None:
            self._record(message.group_id, ChangeType.MESSAGE_CREATED, **ref)
            return SaveOutcome.CREATED
        if changed and visible:
            self._record(message.group_id, ChangeType.MESSAGE_UPDATED, **ref)
        author = self._author_of(message.id)
        if author != old_author and visible:
            self._record(message.group_id, ChangeType.MESSAGE_REASSIGNED, **ref,
                         participant_id=author, related_participant_id=old_author)
        if new_conflict:
            if visible:
                self._record(message.group_id, ChangeType.MESSAGE_CONFLICT, **ref)
            return SaveOutcome.CONFLICT
        if changed:
            return SaveOutcome.UPDATED
        return SaveOutcome.UNCHANGED if current == index else SaveOutcome.HISTORY

    @_locked
    def mark_deleted(self, message_id: UUID, *, known_at: datetime,
                     evidence: str) -> bool:
        if message_id not in self._versions:
            raise KeyError(message_id)
        if known_at.utcoffset() is None:
            raise ValueError("нужно время с часовым поясом")
        _require(evidence)
        if message_id in self._deleted:
            return False
        self._deleted[message_id] = (known_at, evidence)
        current = self._current[message_id]
        self._record(self._versions[message_id][current].message.group_id,
                     ChangeType.MESSAGE_DELETED, message_id=message_id,
                     version_number=current + 1)
        return True

    @_locked
    def forget_participant_messages(self, group_id, participant_id, *, evidence):
        _require(evidence)
        message_ids = [
            message_id for message_id, versions in self._versions.items()
            if versions and versions[0].message.group_id == group_id
            and self._author_of(message_id) == participant_id
        ]
        for message_id in message_ids:
            self._versions.pop(message_id, None)
            self._current.pop(message_id, None)
            self._authors.pop(message_id, None)
            self._deleted.pop(message_id, None)
        self._participants.pop(participant_id, None)
        self._participant_seen.pop(participant_id, None)
        self._merged.pop(participant_id, None)
        self._events[group_id] = [
            event for event in self._events.get(group_id, ())
            if event.message_id not in message_ids
            and event.participant_id != participant_id
            and event.related_participant_id != participant_id
        ]
        self._corrections[group_id] = [
            event for event in self._corrections.get(group_id, ())
            if event.message_id not in message_ids
            and event.participant_id != participant_id
            and event.related_participant_id != participant_id
        ]
        return len(message_ids)

    @_locked
    def forget_telegram_user(self, user_id: int, *, evidence: str) -> int:
        peer_id = f"user{int(user_id)}"
        participants = [
            (p.group_id, p.id) for p in self._participants.values()
            if p.telegram_peer_id == peer_id
        ]
        removed_messages = sum(
            self.forget_participant_messages(group_id, participant_id, evidence=evidence)
            for group_id, participant_id in participants
        )
        # Shared examples must be removed when either the contributor or the
        # original prompt author opts out; otherwise deleted data remains reusable.
        shared = getattr(self, "_shared_learned_replies", {})
        shared_keys = [
            key for key in shared
            if key[1] == int(user_id) or key[2] == int(user_id)
        ]
        for key in shared_keys:
            del shared[key]
        local = self._local_learned_replies
        local_keys = [
            key for key in local
            if key[1] == int(user_id) or key[2] == int(user_id)
        ]
        for key in local_keys:
            del local[key]
        word_bucket = getattr(self, "_group_word_knowledge", {})
        word_keys = [key for key in word_bucket if key[1] == int(user_id)]
        for key in word_keys:
            del word_bucket[key]
        feedback_key = sha256(f"feedback-user:{int(user_id)}".encode("utf-8")).hexdigest()
        feedback = getattr(self, "_response_feedback", [])
        self._response_feedback = [
            item for item in feedback if item.get("contributor_key") != feedback_key
        ]
        return removed_messages

    # --- исправления ---
    @_locked
    def link_identity(self, participant_id: UUID, telegram_peer_id: str, *,
                      reason: str) -> UUID:
        _require(reason)
        source = self._participants[participant_id]
        if (source.identity_source is not IdentitySource.DISPLAY_NAME
                or participant_id in self._merged):
            raise ValueError("нужен необъединённый участник без Telegram ID")
        if not telegram_peer_id:
            raise ValueError("пустой telegram_peer_id")
        target_id = make_participant_id(source.group_id, telegram_peer_id)
        if target_id not in self._participants:
            self._participants[target_id] = Participant(
                target_id, source.group_id, source.display_name,
                IdentitySource.TELEGRAM_ID, telegram_peer_id)
            self._participant_seen[target_id] = (_EARLIEST, "")
            self._record(source.group_id, ChangeType.PARTICIPANT_CREATED,
                         participant_id=target_id)
        target_id = self._canonical(target_id)
        self._redirect(participant_id, target_id, reason,
                       ChangeType.PARTICIPANT_IDENTITY_CHANGED,
                       CorrectionType.LINK_IDENTITY)
        return target_id

    @_locked
    def merge_participants(self, source_id: UUID, target_id: UUID, *,
                           reason: str) -> None:
        _require(reason)
        source, target = self._participants[source_id], self._participants[target_id]
        if source.group_id != target.group_id:
            raise ValueError("участники из разных групп")
        source_id, target_id = self._canonical(source_id), self._canonical(target_id)
        if source_id == target_id:
            raise ValueError("участники уже объединены")
        self._redirect(source_id, target_id, reason, ChangeType.PARTICIPANT_MERGED,
                       CorrectionType.MERGE)

    @_locked
    def unmerge_participant(self, source_id: UUID, *, reason: str) -> None:
        _require(reason)
        if source_id not in self._merged:
            raise ValueError("участник не объединён")
        former = self._merged.pop(source_id)
        group_id = self._participants[source_id].group_id
        refs = dict(participant_id=source_id, related_participant_id=former)
        self._log_correction(group_id, CorrectionType.UNMERGE, reason, **refs)
        self._record(group_id, ChangeType.PARTICIPANT_UNMERGED, **refs)

    def _redirect(self, source_id, target_id, reason, kind, correction) -> None:
        group_id = self._participants[source_id].group_id
        self._merged[source_id] = target_id
        refs = dict(participant_id=source_id, related_participant_id=target_id)
        self._log_correction(group_id, correction, reason, **refs)
        self._record(group_id, kind, **refs)

    def _log_correction(self, group_id, kind, reason, **refs) -> None:
        log = self._corrections.setdefault(group_id, [])
        log.append(IdentityCorrection(
            number=len(log) + 1, type=kind, group_id=group_id, reason=reason,
            recorded_at=datetime.now(UTC), **refs))

    @_locked
    def reassign_message(self, message_id: UUID, participant_id: UUID | None, *,
                         reason: str) -> bool:
        _require(reason)
        versions = self._versions[message_id]
        group_id = versions[0].message.group_id
        if participant_id is not None:
            if self._participants[participant_id].group_id != group_id:
                raise ValueError("участник из другой группы")
        old = self._author_of(message_id)
        effective = self._canonical(participant_id)
        if old == effective:
            return False
        self._authors[message_id] = participant_id
        self._log_correction(group_id, CorrectionType.REASSIGN_MESSAGE, reason,
                             message_id=message_id, participant_id=participant_id,
                             related_participant_id=old)
        if message_id not in self._deleted:
            self._record(group_id, ChangeType.MESSAGE_REASSIGNED,
                         message_id=message_id,
                         version_number=self._current[message_id] + 1,
                         participant_id=effective, related_participant_id=old)
        return True

    def _record(self, group_id: UUID, kind: ChangeType, **fields) -> None:
        # под общей блокировкой: номера выдаются строго по порядку, без пропусков
        log = self._events.setdefault(group_id, [])
        log.append(ChangeEvent(position=len(log) + 1, type=kind, group_id=group_id,
                               recorded_at=datetime.now(UTC), **fields))

    # --- чтение ---
    def _canonical(self, participant_id: UUID | None) -> UUID | None:
        while participant_id in self._merged:
            participant_id = self._merged[participant_id]
        return participant_id

    def _author_of(self, message_id: UUID) -> UUID | None:
        stored = self._versions[message_id][self._current[message_id]].message
        return self._canonical(self._authors.get(message_id, stored.participant_id))

    def _resolve_reply(self, message: Message) -> Message:
        target = message.reply_to_telegram_message_id
        if target is None or message.reply_to_telegram_chat_id is not None:
            return message
        target_id = make_message_id(message.group_id, target)
        if target_id not in self._versions:
            return message
        return replace(message, reply_to_message_id=target_id)

    @_locked
    def get_group(self, group_id: UUID) -> Group | None:
        return self._groups.get(group_id)

    @_locked
    def iter_participants(self, group_id: UUID) -> Iterator[Participant]:
        return iter([p for p in self._participants.values()
                     if p.group_id == group_id and p.id not in self._merged])

    @_locked
    def get_participant(self, participant_id: UUID) -> Participant | None:
        return self._participants.get(self._canonical(participant_id))

    @_locked
    def find_participant_by_telegram_id(self, group_id: UUID,
                                        telegram_peer_id: str) -> Participant | None:
        return self.get_participant(make_participant_id(group_id, telegram_peer_id))

    @_locked
    def get_message(self, message_id: UUID) -> Message | None:
        if message_id in self._deleted or message_id not in self._current:
            return None
        version = self._versions[message_id][self._current[message_id]]
        return replace(self._resolve_reply(version.message),
                       participant_id=self._author_of(message_id))

    @_locked
    def get_corrections(self, group_id: UUID) -> tuple[IdentityCorrection, ...]:
        return tuple(self._corrections.get(group_id, ()))

    @_locked
    def get_conflicts(self, group_id: UUID, *,
                      active_only: bool = True) -> tuple[VersionConflict, ...]:
        return tuple(
            conflict
            for message_id, versions in sorted(self._versions.items())
            if message_id not in self._deleted
            and versions[0].message.group_id == group_id
            for conflict in _find_conflicts(message_id, versions)
            if conflict.is_active or not active_only)

    def _timeline(self, group_id: UUID) -> list[Message]:
        found = (self.get_message(i) for i in self._current)
        return sorted((m for m in found if m and m.group_id == group_id),
                      key=lambda m: m.sort_key)

    def _select(self, group_id, author_id=None, start=None, end=None,
                after=None) -> list[Message]:
        if any(t is not None and t.utcoffset() is None for t in (start, end)):
            raise ValueError("границы периода должны содержать часовой пояс")
        if start is not None and end is not None and start > end:
            raise ValueError("start позже end")
        if author_id is not None:
            author_id = self._canonical(author_id)
        position = None if after is None else (after.timestamp, after.telegram_message_id)
        return [m for m in self._timeline(group_id)
                if (author_id is None or m.participant_id == author_id)
                and (start is None or m.timestamp >= start)
                and (end is None or m.timestamp < end)
                and (position is None or m.sort_key > position)]

    @_locked
    def get_messages(self, group_id, *, author_id=None, start=None, end=None,
                     after=None, limit=DEFAULT_LIMIT) -> MessagePage:
        _check_range(limit, 1, MAX_LIMIT, "limit")
        found = self._select(group_id, author_id, start, end, after)
        items = tuple(found[:limit])
        more = len(found) > limit
        return MessagePage(items, MessageCursor.of(items[-1]) if more else None)

    def get_messages_by_author(self, group_id, participant_id, *, start=None,
                               end=None, after=None, limit=DEFAULT_LIMIT) -> MessagePage:
        if participant_id is None:
            raise ValueError("participant_id обязателен")
        return self.get_messages(group_id, author_id=participant_id, start=start,
                                 end=end, after=after, limit=limit)

    def get_messages_by_period(self, group_id, start, end, *, author_id=None,
                               after=None, limit=DEFAULT_LIMIT) -> MessagePage:
        if start is None or end is None:
            raise ValueError("start и end обязательны")
        return self.get_messages(group_id, author_id=author_id, start=start,
                                 end=end, after=after, limit=limit)

    def iter_messages(self, group_id, *, author_id=None, start=None, end=None,
                      after=None, batch_size=MAX_LIMIT) -> Iterator[Message]:
        while True:
            page = self.get_messages(group_id, author_id=author_id, start=start,
                                     end=end, after=after, limit=batch_size)
            yield from page.items
            after = page.next_cursor
            if after is None:
                return

    @_locked
    def iter_explicit_replies(self, message_id: UUID) -> Iterator[Message]:
        target = self._versions.get(message_id)
        if not target:
            return iter(())
        group_id = target[0].message.group_id
        return iter([m for m in self._timeline(group_id)
                     if m.reply_to_message_id == message_id])

    @_locked
    def get_message_context(self, message_id, before=10, after=10) -> MessageContext | None:
        _check_range(before, 0, MAX_LIMIT, "before")
        _check_range(after, 0, MAX_LIMIT, "after")
        target = self.get_message(message_id)
        if target is None:
            return None
        line = self._timeline(target.group_id)
        i = line.index(target)
        return MessageContext(tuple(line[max(0, i - before):i]), target,
                              tuple(line[i + 1:i + 1 + after]))

    @_locked
    def get_reply_chain(self, message_id, *, max_depth=100) -> ReplyChain | None:
        if max_depth < 1:
            raise ValueError("max_depth должен быть не меньше 1")
        message = self.get_message(message_id)
        if message is None:
            return None
        chain, seen = [message], {message.id}
        while True:
            oldest = chain[-1]
            if oldest.reply_to_telegram_message_id is None:
                end = ChainEnd.ROOT
                break
            parent_id = oldest.reply_to_message_id
            if parent_id in seen:
                end = ChainEnd.CYCLE
                break
            parent = None if parent_id is None else self.get_message(parent_id)
            if parent is None:
                end = ChainEnd.TARGET_UNAVAILABLE
                break
            if len(chain) == max_depth:
                end = ChainEnd.DEPTH_LIMIT
                break
            chain.append(parent)
            seen.add(parent.id)
        return ReplyChain(tuple(reversed(chain)), end)

    @_locked
    def get_message_versions(self, message_id: UUID) -> tuple[MessageVersion, ...]:
        current = self._current.get(message_id)
        return tuple(
            MessageVersion(i + 1, self._resolve_reply(v.message), v.recorded_at, i == current)
            for i, v in enumerate(self._versions.get(message_id, ())))

    @_locked
    def get_changes(self, group_id, *, after_position=0,
                    limit=DEFAULT_LIMIT) -> ChangeBatch:
        _check_range(limit, 1, MAX_LIMIT, "limit")
        log = self._events.get(group_id, [])
        # позиция «из будущего» молча пропустила бы события
        _check_range(after_position, 0, len(log), "after_position")
        events = tuple(log[after_position:after_position + limit])
        position = after_position + len(events)
        return ChangeBatch(events, position, position < len(log))

    @_locked
    def import_training_txt(self, group_id: UUID, contributor_user_id: int, checksum: str,
                            examples: list[tuple[str, str, str]]) -> dict:
        import re
        if not re.fullmatch(r"[0-9a-fA-F]{64}", str(checksum)):
            raise ValueError("некорректная контрольная сумма TXT")
        imports = getattr(self, "_training_txt_imports", {})
        key = (group_id, checksum.lower())
        if key in imports:
            return dict(imports[key]["result"], already_imported=True)
        import_id = str(__import__("uuid").uuid4())
        from .training import sanitize_shared_text
        local_counts = {}
        shared_counts = {}
        for prompt, reply, intent in examples:
            local_key = (prompt, reply)
            old_n, _ = local_counts.get(local_key, (0, intent))
            local_counts[local_key] = (old_n + 1, intent)
            sp, sr = sanitize_shared_text(prompt), sanitize_shared_text(reply)
            if len(sp) >= 2 and len(sr) >= 2:
                shared_key = (group_id, int(contributor_user_id), 0, sp, sr)
                old_n, _ = shared_counts.get(shared_key, (0, intent))
                shared_counts[shared_key] = (old_n + 1, intent)
        self.add_learned_replies(group_id, examples)
        shared_examples = [
            (prompt, reply, intent)
            for (group, contributor, prompt_user, prompt, reply), (amount, intent) in shared_counts.items()
            for _ in range(amount)
        ]
        self.add_shared_learned_replies(group_id, contributor_user_id, shared_examples)
        result = {"import_id": import_id, "local_count": len(examples),
                  "shared_count": sum(amount for amount, _ in shared_counts.values())}
        imports[key] = {"result": result, "local": local_counts, "shared": shared_counts}
        self._training_txt_imports = imports
        return dict(result, already_imported=False)

    @_locked
    def rollback_training_txt_import(self, import_id: str) -> dict:
        imports = getattr(self, "_training_txt_imports", {})
        found = next((key for key, value in imports.items()
                      if value["result"]["import_id"] == str(import_id)), None)
        if found is None:
            return {"local_removed": 0, "shared_removed": 0}
        record = imports.pop(found)
        group_id = found[0]
        local_bucket = self._learned_replies.get(group_id, {})
        for key, (amount, _) in record["local"].items():
            item = local_bucket.get(key)
            if item:
                item["occurrences"] -= amount
                if item["occurrences"] <= 0:
                    del local_bucket[key]
        shared_bucket = getattr(self, "_shared_learned_replies", {})
        for key, (amount, _) in record["shared"].items():
            item = shared_bucket.get(key)
            if item:
                item["occurrences"] -= amount
                if item["occurrences"] <= 0:
                    del shared_bucket[key]
        self._training_txt_imports = imports
        return {"local_removed": len(record["local"]),
                "shared_removed": len(record["shared"])}

    @_locked
    def observe_group_words(self, group_id: UUID, contributor_user_id: int,
                            words: list[tuple[str, str]]) -> int:
        """Keep per-author word contributions so /forget_me stays complete."""
        bucket = getattr(self, "_group_word_knowledge", {})
        from datetime import datetime, UTC
        now = datetime.now(UTC)
        for word, category in words:
            word = str(word).strip().casefold().replace("ё", "е")
            category = str(category).strip() or "прочее"
            if len(word) < 2:
                continue
            key = (group_id, int(contributor_user_id), word)
            item = bucket.setdefault(key, {
                "word": word, "category": category, "occurrences": 0,
                "first_seen": now, "last_seen": now,
            })
            item["occurrences"] += 1
            if category != "прочее":
                item["category"] = category
            item["last_seen"] = now
        self._group_word_knowledge = bucket
        return len(words)

    @_locked
    def remove_group_word_observations(self, group_id: UUID, contributor_user_id: int,
                                       words: list[str]) -> int:
        """Undo one message's word contribution, e.g. after a Telegram edit."""
        bucket = getattr(self, "_group_word_knowledge", {})
        removed = 0
        for word in words:
            normalized = str(word).strip().casefold().replace("ё", "е")
            key = (group_id, int(contributor_user_id), normalized)
            item = bucket.get(key)
            if item is None:
                continue
            item["occurrences"] -= 1
            removed += 1
            if item["occurrences"] <= 0:
                del bucket[key]
        return removed

    @_locked
    def get_group_words(self, group_id: UUID, word: str | None = None,
                        limit: int = 30) -> list[dict]:
        bucket = getattr(self, "_group_word_knowledge", {})
        combined = {}
        target = str(word).casefold().replace("ё", "е") if word else None
        for (stored_group, _author, stored_word), item in bucket.items():
            if stored_group != group_id or (target is not None and stored_word != target):
                continue
            aggregate = combined.setdefault(stored_word, {
                "word": stored_word, "category": item["category"], "occurrences": 0,
                "first_seen": item["first_seen"], "last_seen": item["last_seen"],
            })
            aggregate["occurrences"] += item["occurrences"]
            if item["category"] != "прочее":
                aggregate["category"] = item["category"]
            aggregate["first_seen"] = min(aggregate["first_seen"], item["first_seen"])
            aggregate["last_seen"] = max(aggregate["last_seen"], item["last_seen"])
        values = sorted(combined.values(),
                        key=lambda item: (-item["occurrences"], -item["last_seen"].timestamp(), item["word"]))
        return values[:1] if target is not None else values[:max(1, min(int(limit), 200))]

    @_locked
    def add_learned_replies(self, group_id: UUID, examples: list[tuple[str, str, str]]) -> int:
        bucket = self._learned_replies.setdefault(group_id, {})
        for prompt, reply, intent in examples:
            key = (prompt, reply)
            item = bucket.setdefault(key, {
                "prompt": prompt, "reply": reply, "intent": intent, "occurrences": 0
            })
            item["occurrences"] += 1
            if intent:
                item["intent"] = intent
        return len(examples)

    @_locked
    def add_local_learned_replies(
        self, group_id: UUID, contributor_user_id: int,
        examples: list[tuple[str, str, str]], prompt_user_id: int = 0,
    ) -> int:
        """Learn explicit human-to-human reply pairs inside the same group."""
        for prompt, reply, intent in examples:
            prompt_text = str(prompt or "").strip()
            reply_text = str(reply or "").strip()
            if not prompt_text or not reply_text:
                continue
            key = (group_id, int(contributor_user_id), int(prompt_user_id),
                   prompt_text, reply_text)
            item = self._local_learned_replies.setdefault(key, {
                "prompt": prompt_text, "reply": reply_text,
                "intent": intent, "occurrences": 0,
            })
            item["occurrences"] += 1
            if intent:
                item["intent"] = intent
        return len(examples)

    @_locked
    def get_learned_replies(self, group_id: UUID, limit: int = 50000) -> list[dict]:
        # Merge TXT-imported/local examples, offline dialogue pairs and
        # teacher-created variants by prompt+reply so retrieval sees one entry.
        combined: dict[tuple[str, str], dict] = {}
        for item in self._learned_replies.get(group_id, {}).values():
            combined[(item["prompt"], item["reply"])] = dict(item)
        for key, item in self._local_learned_replies.items():
            if key[0] != group_id:
                continue
            pair = (item["prompt"], item["reply"])
            aggregate = combined.setdefault(pair, {
                "prompt": item["prompt"], "reply": item["reply"],
                "intent": item["intent"], "occurrences": 0,
            })
            aggregate["occurrences"] += int(item.get("occurrences") or 0)
            if item.get("intent"):
                aggregate["intent"] = item["intent"]
        return sorted(combined.values(),
                      key=lambda item: (item["occurrences"], len(item["reply"])),
                      reverse=True)[:max(1, min(int(limit), 50000))]

    @_locked
    def add_shared_learned_replies(
        self, group_id: UUID, contributor_user_id: int,
        examples: list[tuple[str, str, str]], prompt_user_id: int = 0,
    ) -> int:
        if not hasattr(self, "_shared_learned_replies"):
            self._shared_learned_replies = {}
        for prompt, reply, intent in examples:
            key = (group_id, int(contributor_user_id), int(prompt_user_id), prompt, reply)
            item = self._shared_learned_replies.setdefault(key, {
                "prompt": prompt, "reply": reply, "intent": intent, "occurrences": 0
            })
            item["occurrences"] += 1
            if intent:
                item["intent"] = intent
        return len(examples)

    @_locked
    def get_shared_learned_replies(self, limit: int = 5000) -> list[dict]:
        bucket = getattr(self, "_shared_learned_replies", {})
        combined = {}
        for item in bucket.values():
            key = (item["prompt"], item["reply"])
            aggregate = combined.setdefault(key, {
                "prompt": item["prompt"], "reply": item["reply"],
                "intent": item["intent"], "occurrences": 0
            })
            aggregate["occurrences"] += item["occurrences"]
            if item["intent"]:
                aggregate["intent"] = item["intent"]
        return sorted(combined.values(),
                      key=lambda item: (item["occurrences"], len(item["reply"])),
                      reverse=True)[:max(1, min(int(limit), 10000))]

    @_locked
    def forget_shared_knowledge_user(self, user_id: int) -> int:
        bucket = getattr(self, "_shared_learned_replies", {})
        keys = [key for key in bucket if key[1] == int(user_id) or key[2] == int(user_id)]
        for key in keys:
            del bucket[key]
        local_keys = [key for key in self._local_learned_replies
                      if key[1] == int(user_id) or key[2] == int(user_id)]
        for key in local_keys:
            del self._local_learned_replies[key]
        word_bucket = getattr(self, "_group_word_knowledge", {})
        word_keys = [key for key in word_bucket if key[1] == int(user_id)]
        for key in word_keys:
            del word_bucket[key]
        feedback_key = sha256(f"feedback-user:{int(user_id)}".encode("utf-8")).hexdigest()
        feedback = getattr(self, "_response_feedback", [])
        before = len(feedback)
        self._response_feedback = [
            item for item in feedback if item.get("contributor_key") != feedback_key
        ]
        feedback_removed = before - len(self._response_feedback)
        return len(keys) + len(local_keys) + len(word_keys) + feedback_removed


    @_locked
    def set_group_role(self, group_id: UUID, user_id: int, role: int,
                       display_name: str, assigned_by: int) -> None:
        if int(role) not in (0, 1, 2, 3, 4, 5):
            raise ValueError("роль должна быть от 0 до 5")
        bucket = getattr(self, "_group_roles", None)
        if bucket is None:
            self._group_roles = bucket = {}
        key = (str(group_id), int(user_id))
        if role == 0:
            bucket.pop(key, None)
        else:
            bucket[key] = {"user_id": int(user_id), "role": int(role),
                           "display_name": str(display_name)[:120],
                           "assigned_by": int(assigned_by)}

    @_locked
    def get_group_role(self, group_id: UUID, user_id: int) -> dict | None:
        return getattr(self, "_group_roles", {}).get((str(group_id), int(user_id)))

    @_locked
    def list_group_roles(self, group_id: UUID) -> list[dict]:
        return [dict(item) for (gid, _uid), item in getattr(self, "_group_roles", {}).items()
                if gid == str(group_id)]

    @_locked
    def get_latest_position(self, group_id: UUID) -> int:
        return len(self._events.get(group_id, ()))

    # --- local knowledge / feedback (additive, safe) ---
    @_locked
    def add_knowledge_item(self, group_id: UUID, *, kind: str, subject: str, content: str,
                           source: str = "dialogue", confidence: float = 0.5) -> bool:
        content = " ".join(str(content or "").split()).strip()
        if not content:
            return False
        bucket = getattr(self, "_knowledge_items", None)
        if bucket is None:
            self._knowledge_items = bucket = {}
        fp = sha256(f"{group_id}|{kind}|{subject}|{content}".casefold().encode("utf-8")).hexdigest()
        key = (str(group_id), fp)
        now = datetime.now(UTC)
        item = bucket.get(key)
        if item:
            item["confidence"] = max(float(item.get("confidence", 0.5)), float(confidence))
            item["updated_at"] = now
            item["active"] = True
            return False
        bucket[key] = {
            "group_id": str(group_id), "kind": str(kind)[:40], "subject": str(subject)[:200],
            "content": content[:2000], "source": str(source)[:80], "confidence": float(confidence),
            "active": True, "created_at": now, "updated_at": now, "fingerprint": fp,
        }
        return True

    @_locked
    def get_knowledge_items(self, group_id: UUID, *, limit: int = 100) -> list[dict]:
        bucket = getattr(self, "_knowledge_items", {})
        items = [dict(v) for v in bucket.values() if v.get("group_id") == str(group_id) and v.get("active")]
        items.sort(key=lambda x: (float(x.get("confidence", 0)), x.get("updated_at", datetime.min.replace(tzinfo=UTC))), reverse=True)
        return items[:max(1, min(int(limit), 500))]

    @_locked
    def record_response_feedback(self, group_id: UUID, *, prompt_text: str, reply_text: str,
                                 outcome: str, confidence: float = 0.0,
                                 user_id: int | None = None) -> None:
        bucket = getattr(self, "_response_feedback", None)
        if bucket is None:
            self._response_feedback = bucket = []
        contributor_key = (
            sha256(f"feedback-user:{int(user_id)}".encode("utf-8")).hexdigest()
            if user_id is not None else ""
        )
        bucket.append({
            "group_id": str(group_id),
            "prompt_text": str(prompt_text or "")[:500],
            "reply_text": str(reply_text or "")[:1000],
            "outcome": str(outcome or "unknown")[:40],
            "confidence": float(confidence),
            "contributor_key": contributor_key,
            "created_at": datetime.now(UTC),
        })
        if len(bucket) > 5000:
            del bucket[:len(bucket) - 5000]

    @_locked
    def get_learning_progress(self, group_id: UUID) -> dict[str, int]:
        """Counts for offline learning progress without exposing message text."""
        messages = len(self._timeline(group_id))
        participants = sum(
            1 for p in self._participants.values()
            if p.group_id == group_id and p.id not in self._merged
        )
        words = {}
        word_observations = 0
        for (stored_group, _author, word), item in getattr(
            self, "_group_word_knowledge", {}
        ).items():
            if stored_group != group_id:
                continue
            word_observations += int(item.get("occurrences") or 0)
            words[word] = max(words.get(word, 0), int(item.get("occurrences") or 0))
        learned = self.get_learned_replies(group_id, limit=50000)
        learned_count = len(learned)
        learned_occurrences = sum(int(item.get("occurrences") or 0) for item in learned)
        knowledge_count = len(self.get_knowledge_items(group_id, limit=500))
        feedback = [
            item for item in getattr(self, "_response_feedback", [])
            if item.get("group_id") == str(group_id)
        ]
        outcomes = Counter(str(item.get("outcome") or "unknown") for item in feedback)
        return {
            "messages": messages,
            "participants": participants,
            "unique_words": len(words),
            "word_observations": word_observations,
            "learned_replies": learned_count,
            "learned_occurrences": learned_occurrences,
            "knowledge_items": knowledge_count,
            "feedback_total": len(feedback),
            "local_answers": outcomes.get("local_answer", 0),
            "clarifications": outcomes.get("clarify", 0),
            "fallbacks": outcomes.get("fallback", 0),
            "identity_guards": outcomes.get("identity_guard", 0),
        }
