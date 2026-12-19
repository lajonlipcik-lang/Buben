"""PostgreSQL storage for Buben.

Requires psycopg 3. PostgreSQL is the durable source of truth; the in-memory
repository remains the reference implementation for tests and small examples.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
from contextlib import contextmanager
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from .ids import make_message_id
from .interfaces import (ChainEnd, ChangeBatch, MessageContext, MessageCursor, MessagePage, ReplyChain, SaveOutcome)
from .models import (
    ChangeEvent, ChangeType, CorrectionType, Group, IdentityCorrection, IdentitySource,
    ImportInfo, Message, MessageVersion, Participant, RawRecord, SourceFormat, VersionConflict,
)
from .serialization import message_from_dict, message_to_dict


MIGRATIONS = Path(__file__).resolve().parent / "migrations"


def _json(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class PostgresMessageRepository:
    """PostgreSQL adapter.

    Implements MessageWriter plus the core MessageReader operations used by
    the analyzer. Every write is transactional. No database connection is
    kept open between calls, which is safe for short-lived Railway workers.
    """

    def __init__(self, dsn: str | None = None):
        self.dsn = dsn or os.environ.get("DATABASE_URL")
        self._local = threading.local()
        if not self.dsn:
            raise ValueError("задайте DATABASE_URL для PostgreSQL")
        try:
            import psycopg  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "Для PostgreSQL установите пакет: pip install 'psycopg[binary]>=3.2'"
            ) from exc

    def _connect(self):
        import psycopg
        return psycopg.connect(self.dsn)

    @contextmanager
    def _connection(self):
        active = getattr(self._local, "connection", None)
        if active is not None:
            yield active
        else:
            with self._connect() as conn:
                yield conn

    @contextmanager
    def transaction(self):
        """One atomic unit for an entire archive import."""
        if getattr(self._local, "connection", None) is not None:
            raise RuntimeError("вложенные транзакции импорта не поддерживаются")
        with self._connect() as conn:
            self._local.connection = conn
            try:
                yield self
            finally:
                del self._local.connection

    @staticmethod
    def apply_migrations(dsn: str | None = None) -> None:
        """Apply numbered SQL migrations exactly once, in lexical order."""
        target = dsn or os.environ.get("DATABASE_URL")
        if not target:
            raise ValueError("задайте DATABASE_URL для PostgreSQL")
        import psycopg
        with psycopg.connect(target) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version TEXT PRIMARY KEY,
                    checksum CHAR(64) NOT NULL,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
                )
            """)
            for path in sorted(MIGRATIONS.glob("[0-9][0-9][0-9]_*.sql")):
                import hashlib
                sql = path.read_text(encoding="utf-8")
                checksum = hashlib.sha256(sql.encode("utf-8")).hexdigest()
                row = conn.execute(
                    "SELECT checksum FROM schema_migrations WHERE version = %s",
                    (path.name,),
                ).fetchone()
                if row:
                    if row[0].strip() != checksum:
                        raise RuntimeError(
                            f"Миграция {path.name} уже применена с другим checksum"
                        )
                    continue
                # Execute the SQL file and record its checksum in the same transaction.
                conn.execute(sql, prepare=False)
                conn.execute(
                    "INSERT INTO schema_migrations(version, checksum) VALUES (%s, %s)",
                    (path.name, checksum),
                )

    def save_group(self, group: Group, *, observed_at: datetime) -> SaveOutcome:
        if observed_at.utcoffset() is None:
            raise ValueError("observed_at должен содержать часовой пояс")
        with self._connection() as conn:
            row = conn.execute(
                "SELECT title, observed_at FROM groups WHERE id = %s FOR UPDATE",
                (group.id,),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO groups(id, telegram_chat_id, title, observed_at) "
                    "VALUES (%s, %s, %s, %s)",
                    (group.id, group.telegram_chat_id, group.title, observed_at),
                )
                return SaveOutcome.CREATED
            old_title, old_seen = row
            if (observed_at, group.title) <= (old_seen, old_title):
                return SaveOutcome.UNCHANGED if group.title == old_title else SaveOutcome.HISTORY
            conn.execute(
                "UPDATE groups SET title = %s, observed_at = %s WHERE id = %s",
                (group.title, observed_at, group.id),
            )
            return SaveOutcome.UNCHANGED if group.title == old_title else SaveOutcome.UPDATED

    def save_group_owner(self, group_id: UUID, telegram_chat_id: int,
                         owner_user_id: int, title: str) -> None:
        """Persist a Telegram-verified group creator and the group it owns."""
        with self._connection() as conn:
            conn.execute(
                "INSERT INTO bot_group_owners(group_id, telegram_chat_id, owner_user_id, title, verified_at) "
                "VALUES (%s, %s, %s, %s, now()) "
                "ON CONFLICT (group_id) DO UPDATE SET "
                "telegram_chat_id = EXCLUDED.telegram_chat_id, "
                "owner_user_id = EXCLUDED.owner_user_id, title = EXCLUDED.title, verified_at = now()",
                (group_id, int(telegram_chat_id), int(owner_user_id), str(title)[:255]),
            )

    def list_owned_groups(self, owner_user_id: int) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT group_id::text, telegram_chat_id, title, owner_user_id "
                "FROM bot_group_owners WHERE owner_user_id = %s ORDER BY title, telegram_chat_id",
                (int(owner_user_id),),
            ).fetchall()
        return [{"group_id": row[0], "chat_id": int(row[1]), "title": row[2],
                 "owner_user_id": int(row[3])} for row in rows]

    def get_owned_group(self, owner_user_id: int, group_id: str) -> dict[str, Any] | None:
        try:
            key = UUID(str(group_id))
        except (TypeError, ValueError):
            return None
        with self._connection() as conn:
            row = conn.execute(
                "SELECT group_id::text, telegram_chat_id, title, owner_user_id "
                "FROM bot_group_owners WHERE owner_user_id = %s AND group_id = %s",
                (int(owner_user_id), key),
            ).fetchone()
        if row is None:
            return None
        return {"group_id": row[0], "chat_id": int(row[1]), "title": row[2],
                "owner_user_id": int(row[3])}


    def set_group_role(self, group_id: UUID, user_id: int, role: int,
                       display_name: str, assigned_by: int) -> None:
        if int(role) not in (0, 1, 2, 3, 4, 5):
            raise ValueError("роль должна быть от 0 до 5")
        with self._connection() as conn:
            if int(role) == 0:
                conn.execute("DELETE FROM bot_group_roles WHERE group_id = %s AND user_id = %s",
                             (group_id, int(user_id)))
            else:
                conn.execute(
                    "INSERT INTO bot_group_roles(group_id, user_id, role, display_name, assigned_by) "
                    "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (group_id, user_id) DO UPDATE SET "
                    "role = EXCLUDED.role, display_name = EXCLUDED.display_name, "
                    "assigned_by = EXCLUDED.assigned_by, updated_at = now()",
                    (group_id, int(user_id), int(role), str(display_name)[:120], int(assigned_by)),
                )

    def get_group_role(self, group_id: UUID, user_id: int) -> dict[str, Any] | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT user_id, role, display_name, assigned_by FROM bot_group_roles "
                "WHERE group_id = %s AND user_id = %s", (group_id, int(user_id))
            ).fetchone()
        return ({"user_id": int(row[0]), "role": int(row[1]), "display_name": row[2],
                 "assigned_by": int(row[3])} if row else None)

    def list_group_roles(self, group_id: UUID) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT user_id, role, display_name, assigned_by FROM bot_group_roles "
                "WHERE group_id = %s ORDER BY role DESC, display_name", (group_id,)
            ).fetchall()
        return [{"user_id": int(r[0]), "role": int(r[1]), "display_name": r[2],
                 "assigned_by": int(r[3])} for r in rows]

    def get_group_import_sources(self, group_id: UUID) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT source_format, snapshot_at FROM imports "
                "WHERE group_id = %s ORDER BY snapshot_at DESC LIMIT 20",
                (group_id,),
            ).fetchall()
        return [{"source_format": row[0], "snapshot_at": row[1]} for row in rows]

    def register_import(self, info: ImportInfo) -> None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT group_id, source_format, source_checksum, snapshot_at "
                "FROM imports WHERE id = %s",
                (info.id,),
            ).fetchone()
            expected = (info.group_id, info.source_format.value,
                        info.source_checksum, info.snapshot_at)
            if row is not None:
                actual = (row[0], row[1], row[2].strip(), row[3])
                if actual != expected:
                    raise ValueError("этот импорт уже зарегистрирован с другими данными")
                return
            conn.execute(
                "INSERT INTO imports(id, group_id, source_format, source_checksum, snapshot_at) "
                "VALUES (%s, %s, %s, %s, %s)",
                (info.id, info.group_id, info.source_format.value,
                 info.source_checksum, info.snapshot_at),
            )

    def save_participant(self, participant: Participant, *, import_id: UUID) -> SaveOutcome:
        with self._connection() as conn:
            imported = conn.execute(
                "SELECT group_id, snapshot_at FROM imports WHERE id = %s",
                (import_id,),
            ).fetchone()
            if imported is None or imported[0] != participant.group_id:
                raise ValueError("импорт не зарегистрирован для этой группы")
            row = conn.execute(
                "SELECT display_name, identity_source, telegram_peer_id, observed_at "
                "FROM participants WHERE id = %s FOR UPDATE",
                (participant.id,),
            ).fetchone()
            values = (participant.display_name, participant.identity_source.value,
                      participant.telegram_peer_id)
            if row is None:
                conn.execute(
                    "INSERT INTO participants(id, group_id, display_name, identity_source, telegram_peer_id, observed_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s)",
                    (participant.id, participant.group_id, *values, imported[1]),
                )
                self._append_change(conn, participant.group_id, ChangeType.PARTICIPANT_CREATED,
                                    participant_id=participant.id)
                return SaveOutcome.CREATED
            if imported[1] <= row[3]:
                return SaveOutcome.UNCHANGED if row[:3] == values else SaveOutcome.HISTORY
            if row[:3] == values:
                conn.execute(
                    "UPDATE participants SET observed_at = %s WHERE id = %s",
                    (imported[1], participant.id),
                )
                return SaveOutcome.UNCHANGED
            conn.execute(
                "UPDATE participants SET display_name = %s, observed_at = %s WHERE id = %s",
                (participant.display_name, imported[1], participant.id),
            )
            self._append_change(conn, participant.group_id, ChangeType.PARTICIPANT_UPDATED,
                                participant_id=participant.id)
            return SaveOutcome.UPDATED

    def save_message(self, message: Message) -> SaveOutcome:
        fingerprint_data = message_to_dict(message)
        for key in ("import_id", "source_order", "raw_data", "normalizer_version",
                    "reply_to_message_id", "author_name"):
            fingerprint_data.pop(key, None)
        if fingerprint_data.get("forwarded_from"):
            fingerprint_data["forwarded_from"].pop("sender_name", None)
        for attachment in fingerprint_data.get("media_metadata", []):
            attachment.pop("file_path", None)
        fingerprint = _json(fingerprint_data)

        with self._connection() as conn:
            imported = conn.execute(
                "SELECT group_id, source_format, snapshot_at FROM imports WHERE id = %s",
                (message.import_id,),
            ).fetchone()
            if imported is None or imported[0] != message.group_id:
                raise ValueError("импорт не зарегистрирован для этой группы")
            if imported[1] != message.raw_data.source_format.value:
                raise ValueError("формат записи не совпадает с форматом импорта")
            if message.participant_id is not None:
                author = conn.execute(
                    "SELECT 1 FROM participants WHERE id = %s AND group_id = %s",
                    (message.participant_id, message.group_id),
                ).fetchone()
                if author is None:
                    raise ValueError("участник не сохранён в этой группе")

            conn.execute(
                "INSERT INTO messages(id, group_id, telegram_message_id) VALUES (%s, %s, %s) "
                "ON CONFLICT (id) DO NOTHING",
                (message.id, message.group_id, message.telegram_message_id),
            )
            conn.execute(
                "SELECT id FROM messages WHERE id = %s FOR UPDATE",
                (message.id,),
            )
            conn.execute(
                "INSERT INTO raw_records(group_id, import_id, source_order, payload, checksum) "
                "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (import_id, source_order) DO NOTHING",
                (message.group_id, message.import_id, message.source_order,
                 message.raw_data.payload, message.raw_data.checksum),
            )
            raw_id = conn.execute(
                "SELECT id, checksum FROM raw_records WHERE import_id = %s AND source_order = %s",
                (message.import_id, message.source_order),
            ).fetchone()
            if raw_id is None or raw_id[1].strip() != message.raw_data.checksum:
                raise ValueError("source_order уже занят другой исходной записью")

            existing = conn.execute(
                "SELECT version_number, content_metadata, is_current, edited_at, "
                "message_type, timestamp, import_id FROM message_versions "
                "WHERE message_id = %s ORDER BY version_number",
                (message.id,),
            ).fetchall()
            for version in existing:
                metadata = version[1]
                if isinstance(metadata, str):
                    metadata = json.loads(metadata)
                if metadata.get("_fingerprint") == fingerprint and metadata.get("_raw_checksum") == message.raw_data.checksum and metadata.get("_normalizer_version") == message.normalizer_version:
                    return SaveOutcome.UNCHANGED

            old_current = next((v for v in existing if v[2]), None)
            version_number = max((v[0] for v in existing), default=0) + 1
            raw_payload = message_to_dict(message)
            metadata = {
                "message": raw_payload,
                "_fingerprint": fingerprint,
                "_raw_checksum": message.raw_data.checksum,
                "_normalizer_version": message.normalizer_version,
            }
            conn.execute(
                "INSERT INTO message_versions("
                "message_id, version_number, group_id, import_id, raw_record_id, participant_id, "
                "timestamp, edited_at, message_type, text, reply_to_telegram_message_id, "
                "reply_to_telegram_chat_id, content_metadata, normalizer_version, is_current) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, FALSE)",
                (message.id, version_number, message.group_id, message.import_id,
                 raw_id[0], message.participant_id, message.timestamp, message.edited_at,
                 message.message_type.value, message.text, message.reply_to_telegram_message_id,
                 message.reply_to_telegram_chat_id, _json(metadata), message.normalizer_version),
            )

            # Same deterministic precedence as the in-memory reference:
            # edited_at, source-format rank, snapshot_at, then raw checksum.
            rank = {SourceFormat.TELEGRAM_HTML.value: 0, SourceFormat.TELEGRAM_JSON.value: 1}
            candidates = []
            for version in existing:
                meta = version[1]
                if isinstance(meta, str):
                    meta = json.loads(meta)
                import_row = conn.execute(
                    "SELECT source_format, snapshot_at FROM imports WHERE id = %s",
                    (version[6],),
                ).fetchone()
                edited = version[3] or datetime.min.replace(tzinfo=UTC)
                candidates.append(((edited, rank[import_row[0]], import_row[1],
                                    meta.get("_raw_checksum", "")), version[0]))
            candidates.append(((message.edited_at or datetime.min.replace(tzinfo=UTC),
                                rank[message.raw_data.source_format.value],
                                imported[2], message.raw_data.checksum), version_number))
            winner = max(candidates, key=lambda item: item[0])[1]
            conn.execute(
                "UPDATE message_versions SET is_current = (version_number = %s) WHERE message_id = %s",
                (winner, message.id),
            )

            if old_current is None:
                self._append_change(conn, message.group_id, ChangeType.MESSAGE_CREATED,
                                    message_id=message.id, version_number=winner)
                return SaveOutcome.CREATED
            if winner != old_current[0]:
                old_meta = old_current[1]
                if isinstance(old_meta, str):
                    old_meta = json.loads(old_meta)
                old_fp = old_meta.get("_fingerprint")
                if old_fp != fingerprint:
                    self._append_change(conn, message.group_id, ChangeType.MESSAGE_UPDATED,
                                        message_id=message.id, version_number=winner)
                return SaveOutcome.UPDATED if old_fp != fingerprint else SaveOutcome.HISTORY
            return SaveOutcome.CONFLICT if any(
                candidate[0][:3] == candidates[-1][0][:3]
                and candidate[1] != winner
                and self._fingerprint_for(existing, candidate[1]) != fingerprint
                for candidate in candidates[:-1]
            ) else SaveOutcome.HISTORY

    @staticmethod
    def _fingerprint_for(existing, version_number):
        for version in existing:
            if version[0] == version_number:
                meta = version[1]
                if isinstance(meta, str):
                    meta = json.loads(meta)
                return meta.get("_fingerprint")
        return None

    def mark_deleted(self, message_id: UUID, *, known_at: datetime, evidence: str) -> bool:
        if known_at.utcoffset() is None:
            raise ValueError("нужно время с часовым поясом")
        if not evidence.strip():
            raise ValueError("нужно указать основание удаления")
        with self._connection() as conn:
            row = conn.execute(
                "SELECT group_id FROM messages WHERE id = %s FOR UPDATE",
                (message_id,),
            ).fetchone()
            if row is None:
                raise KeyError(message_id)
            updated = conn.execute(
                "UPDATE messages SET is_deleted = TRUE, deleted_at = %s, "
                "deleted_evidence = %s WHERE id = %s AND is_deleted = FALSE "
                "RETURNING group_id",
                (known_at, evidence, message_id),
            ).fetchone()
            if updated is None:
                return False
            current = conn.execute(
                "SELECT version_number FROM message_versions "
                "WHERE message_id = %s AND is_current",
                (message_id,),
            ).fetchone()
            self._append_change(
                conn, row[0], ChangeType.MESSAGE_DELETED,
                message_id=message_id,
                version_number=None if current is None else current[0],
            )
            return True

    def forget_telegram_user(self, user_id: int, *, evidence: str) -> int:
        peer_id = f"user{int(user_id)}"

        def erase():
            with self._connection() as conn:
                participants = conn.execute(
                    "SELECT group_id, id FROM participants WHERE telegram_peer_id = %s",
                    (peer_id,),
                ).fetchall()
                # Group observations are model summaries derived from batches that
                # may contain this user's messages and have no per-user provenance;
                # erase them for every affected group to keep /forget_me complete.
                affected_groups = list({row[0] for row in participants})
                if affected_groups:
                    conn.execute(
                        "DELETE FROM teacher_group_observations "
                        "WHERE group_id = ANY(%s)",
                        (affected_groups,),
                    )
                contributor_key = self._privacy_digest("user", int(user_id))
                conn.execute(
                    "DELETE FROM shared_learned_replies "
                    "WHERE contributor_key = %s OR prompt_author_key = %s",
                    (contributor_key, contributor_key),
                )
                conn.execute(
                    "DELETE FROM local_learned_replies "
                    "WHERE contributor_key = %s OR prompt_author_key = %s",
                    (contributor_key, contributor_key),
                )
                conn.execute(
                    "DELETE FROM group_word_knowledge WHERE contributor_key = %s",
                    (contributor_key,),
                )
                conn.execute(
                    "DELETE FROM bot_response_feedback WHERE contributor_key = %s",
                    (contributor_key,),
                )
                conn.execute(
                    "DELETE FROM teacher_message_queue "
                    "WHERE contributor_key = %s OR prompt_author_key = %s",
                    (contributor_key, contributor_key),
                )
                conn.execute(
                    "DELETE FROM teacher_learned_replies "
                    "WHERE contributor_key = %s OR prompt_author_key = %s",
                    (contributor_key, contributor_key),
                )
            return sum(
                self.forget_participant_messages(group_id, participant_id, evidence=evidence)
                for group_id, participant_id in participants
            )

        if getattr(self._local, "connection", None) is not None:
            return erase()
        with self.transaction():
            return erase()

    def forget_participant_messages(self, group_id: UUID, participant_id: UUID, *,
                                    evidence: str) -> int:
        """Permanently erase one participant's message content and raw source rows."""
        if not evidence.strip():
            raise ValueError("нужно указать основание удаления")
        with self._connection() as conn:
            participant = conn.execute(
                "SELECT id FROM participants WHERE id = %s AND group_id = %s FOR UPDATE",
                (participant_id, group_id),
            ).fetchone()
            if participant is None:
                return 0
            rows = conn.execute(
                "SELECT DISTINCT m.id, v.raw_record_id FROM messages m "
                "JOIN message_versions v ON v.message_id = m.id "
                "WHERE m.group_id = %s AND v.participant_id = %s",
                (group_id, participant_id),
            ).fetchall()
            message_ids = sorted({row[0] for row in rows})
            raw_ids = sorted({row[1] for row in rows})
            if message_ids:
                conn.execute(
                    "DELETE FROM message_changes WHERE group_id = %s AND "
                    "(message_id = ANY(%s) OR participant_id = %s OR related_participant_id = %s)",
                    (group_id, message_ids, participant_id, participant_id),
                )
                conn.execute(
                    "DELETE FROM identity_corrections WHERE group_id = %s AND "
                    "(message_id = ANY(%s) OR participant_id = %s OR related_participant_id = %s)",
                    (group_id, message_ids, participant_id, participant_id),
                )
                conn.execute("DELETE FROM messages WHERE id = ANY(%s)", (message_ids,))
                if raw_ids:
                    conn.execute("DELETE FROM raw_records WHERE id = ANY(%s)", (raw_ids,))
            conn.execute(
                "DELETE FROM message_changes WHERE group_id = %s AND "
                "(participant_id = %s OR related_participant_id = %s)",
                (group_id, participant_id, participant_id),
            )
            conn.execute(
                "DELETE FROM identity_corrections WHERE group_id = %s AND "
                "(participant_id = %s OR related_participant_id = %s)",
                (group_id, participant_id, participant_id),
            )
            conn.execute("UPDATE participants SET merged_into = NULL WHERE merged_into = %s",
                         (participant_id,))
            conn.execute("DELETE FROM participants WHERE id = %s", (participant_id,))
            return len(message_ids)

    @staticmethod
    def _append_change(conn, group_id: UUID, kind: ChangeType, **fields) -> None:
        # Lock the parent group so concurrent writers allocate gap-free positions.
        conn.execute("SELECT id FROM groups WHERE id = %s FOR UPDATE", (group_id,))
        position = conn.execute(
            "SELECT COALESCE(MAX(position), 0) + 1 FROM message_changes WHERE group_id = %s",
            (group_id,),
        ).fetchone()[0]
        conn.execute(
            "INSERT INTO message_changes(group_id, position, change_type, message_id, "
            "version_number, participant_id, related_participant_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s)",
            (group_id, position, kind.value, fields.get("message_id"),
             fields.get("version_number"), fields.get("participant_id"),
             fields.get("related_participant_id")),
        )

    def import_training_txt(
        self, group_id: UUID, contributor_user_id: int, checksum: str,
        examples: list[tuple[str, str, str]],
    ) -> dict[str, Any]:
        """Import one TXT exactly once and retain reversible per-import provenance."""
        checksum = str(checksum).lower()
        if len(checksum) != 64 or any(ch not in "0123456789abcdef" for ch in checksum):
            raise ValueError("некорректная контрольная сумма TXT")
        from .training import sanitize_shared_text
        with self._connection() as conn:
            existing = conn.execute(
                "SELECT id, local_pairs, shared_pairs FROM training_txt_imports "
                "WHERE group_id = %s AND source_checksum = %s",
                (group_id, checksum),
            ).fetchone()
            if existing:
                return {"import_id": str(existing[0]), "local_count": existing[1],
                        "shared_count": existing[2], "already_imported": True}

            import_id = uuid4()
            contributor_key = self._privacy_digest("user", int(contributor_user_id))
            group_key = self._privacy_digest("group", group_id)
            prompt_author_key = self._privacy_digest("user", 0)
            local_counts: dict[tuple[str, str, str], int] = {}
            shared_counts: dict[tuple[str, str, str], int] = {}
            for prompt, reply, intent in examples:
                local_key = (prompt, reply, intent)
                local_counts[local_key] = local_counts.get(local_key, 0) + 1
                shared_prompt = sanitize_shared_text(prompt)
                shared_reply = sanitize_shared_text(reply)
                if len(shared_prompt) >= 2 and len(shared_reply) >= 2:
                    shared_key = (shared_prompt, shared_reply, intent)
                    shared_counts[shared_key] = shared_counts.get(shared_key, 0) + 1

            conn.execute(
                "INSERT INTO training_txt_imports(id, group_id, source_checksum, contributor_key, "
                "local_pairs, shared_pairs) VALUES (%s, %s, %s, %s, %s, %s)",
                (import_id, group_id, checksum, contributor_key, len(examples),
                 sum(shared_counts.values())),
            )
            for (prompt, reply, intent), amount in local_counts.items():
                conn.execute(
                    "INSERT INTO learned_replies(group_id, prompt, reply, intent, occurrences) "
                    "VALUES (%s, %s, %s, %s, %s) "
                    "ON CONFLICT (group_id, prompt, reply) DO UPDATE SET "
                    "occurrences = learned_replies.occurrences + EXCLUDED.occurrences, "
                    "intent = CASE WHEN EXCLUDED.intent <> '' THEN EXCLUDED.intent "
                    "ELSE learned_replies.intent END, updated_at = now()",
                    (group_id, prompt, reply, intent, amount),
                )
            for (prompt, reply, intent), amount in shared_counts.items():
                conn.execute(
                    "INSERT INTO shared_learned_replies(source_group_key, contributor_key, "
                    "prompt_author_key, prompt, reply, intent, occurrences) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (source_group_key, contributor_key, prompt_author_key, prompt, reply) "
                    "DO UPDATE SET occurrences = shared_learned_replies.occurrences + EXCLUDED.occurrences, "
                    "intent = CASE WHEN EXCLUDED.intent <> '' THEN EXCLUDED.intent "
                    "ELSE shared_learned_replies.intent END, updated_at = now()",
                    (group_key, contributor_key, prompt_author_key, prompt, reply, intent, amount),
                )
            for (prompt, reply, intent), amount in local_counts.items():
                shared_prompt, shared_reply = sanitize_shared_text(prompt), sanitize_shared_text(reply)
                shared_amount = amount if len(shared_prompt) >= 2 and len(shared_reply) >= 2 else 0
                conn.execute(
                    "INSERT INTO training_txt_import_items(import_id, prompt, reply, intent, "
                    "local_occurrences, shared_prompt, shared_reply, shared_occurrences) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    (import_id, prompt, reply, intent, amount, shared_prompt, shared_reply, shared_amount),
                )
        return {"import_id": str(import_id), "local_count": len(examples),
                "shared_count": sum(shared_counts.values()), "already_imported": False}

    def rollback_training_txt_import(self, import_id: UUID) -> dict[str, int]:
        """Remove only the occurrence increments owned by one tracked TXT import."""
        with self._connection() as conn:
            imported = conn.execute(
                "SELECT group_id, contributor_key FROM training_txt_imports WHERE id = %s FOR UPDATE",
                (import_id,),
            ).fetchone()
            if imported is None:
                return {"local_removed": 0, "shared_removed": 0}
            group_id, contributor_key = imported
            group_key = self._privacy_digest("group", group_id)
            prompt_author_key = self._privacy_digest("user", 0)
            rows = conn.execute(
                "SELECT prompt, reply, local_occurrences, shared_prompt, shared_reply, shared_occurrences "
                "FROM training_txt_import_items WHERE import_id = %s",
                (import_id,),
            ).fetchall()
            for prompt, reply, local_n, shared_prompt, shared_reply, shared_n in rows:
                conn.execute(
                    "DELETE FROM learned_replies WHERE group_id = %s AND prompt = %s "
                    "AND reply = %s AND occurrences <= %s",
                    (group_id, prompt, reply, local_n),
                )
                conn.execute(
                    "UPDATE learned_replies SET occurrences = occurrences - %s "
                    "WHERE group_id = %s AND prompt = %s AND reply = %s AND occurrences > %s",
                    (local_n, group_id, prompt, reply, local_n),
                )
                if shared_n:
                    conn.execute(
                        "DELETE FROM shared_learned_replies WHERE source_group_key = %s "
                        "AND contributor_key = %s AND prompt_author_key = %s "
                        "AND prompt = %s AND reply = %s AND occurrences <= %s",
                        (group_key, contributor_key, prompt_author_key, shared_prompt, shared_reply, shared_n),
                    )
                    conn.execute(
                        "UPDATE shared_learned_replies SET occurrences = occurrences - %s "
                        "WHERE source_group_key = %s AND contributor_key = %s "
                        "AND prompt_author_key = %s AND prompt = %s AND reply = %s AND occurrences > %s",
                        (shared_n, group_key, contributor_key, prompt_author_key,
                         shared_prompt, shared_reply, shared_n),
                    )
            conn.execute("DELETE FROM training_txt_imports WHERE id = %s", (import_id,))
        return {"local_removed": len(rows), "shared_removed": sum(1 for r in rows if r[5])}

    def observe_group_words(self, group_id: UUID, contributor_user_id: int,
                            words: list[tuple[str, str]]) -> int:
        """Persist categorized words with a keyed author digest for /forget_me."""
        if not words:
            return 0
        contributor_key = self._privacy_digest("user", int(contributor_user_id))
        rows = [
            (group_id, contributor_key,
             str(word).strip().casefold().replace("ё", "е"),
             str(category).strip() or "прочее")
            for word, category in words
            if len(str(word).strip()) >= 2
        ]
        if not rows:
            return 0
        with self._connection() as conn:
            with conn.cursor() as cursor:
                cursor.executemany(
                    "INSERT INTO group_word_knowledge(group_id, contributor_key, word, category, occurrences) "
                    "VALUES (%s, %s, %s, %s, 1) "
                    "ON CONFLICT (group_id, contributor_key, word) DO UPDATE SET "
                    "occurrences = group_word_knowledge.occurrences + 1, "
                    "category = CASE WHEN EXCLUDED.category <> 'прочее' "
                    "THEN EXCLUDED.category ELSE group_word_knowledge.category END, "
                    "last_seen = now()",
                    rows,
                )
        return len(rows)

    def remove_group_word_observations(self, group_id: UUID, contributor_user_id: int,
                                       words: list[str]) -> int:
        """Undo one message's word contribution after an edit."""
        if not words:
            return 0
        contributor_key = self._privacy_digest("user", int(contributor_user_id))
        rows = [
            (group_id, contributor_key, str(word).strip().casefold().replace("ё", "е"))
            for word in words if len(str(word).strip()) >= 2
        ]
        if not rows:
            return 0
        with self._connection() as conn:
            with conn.cursor() as cursor:
                cursor.executemany(
                    "UPDATE group_word_knowledge SET occurrences = occurrences - 1 "
                    "WHERE group_id = %s AND contributor_key = %s AND word = %s "
                    "AND occurrences > 1",
                    rows,
                )
                cursor.executemany(
                    "DELETE FROM group_word_knowledge WHERE group_id = %s "
                    "AND contributor_key = %s AND word = %s AND occurrences <= 1",
                    rows,
                )
        return len(rows)

    def get_shared_word_knowledge(self, words: list[str], limit: int = 20) -> list[dict[str, Any]]:
        """Return anonymized word patterns aggregated across all groups."""
        normalized = list(dict.fromkeys(
            str(word).strip().casefold().replace("ё", "е")
            for word in words if len(str(word).strip()) >= 2
        ))[:40]
        if not normalized:
            return []
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT word, COALESCE(max(category) FILTER (WHERE category <> 'прочее'), "
                "'прочее'), sum(occurrences)::bigint, count(DISTINCT group_id)::integer "
                "FROM group_word_knowledge WHERE word = ANY(%s) GROUP BY word "
                "ORDER BY sum(occurrences) DESC, word LIMIT %s",
                (normalized, min(max(int(limit), 1), 50)),
            ).fetchall()
        return [
            {"word": row[0], "category": row[1], "occurrences": int(row[2]),
             "group_count": int(row[3])}
            for row in rows
        ]

    def get_group_words(self, group_id: UUID, word: str | None = None,
                        limit: int = 30) -> list[dict[str, Any]]:
        with self._connection() as conn:
            if word:
                rows = conn.execute(
                    "SELECT word, COALESCE(max(category) FILTER (WHERE category <> 'прочее'), "
                    "'прочее'), sum(occurrences)::bigint, "
                    "min(first_seen), max(last_seen) FROM group_word_knowledge "
                    "WHERE group_id = %s AND word = %s GROUP BY word",
                    (group_id, str(word).casefold().replace("ё", "е")),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT word, COALESCE(max(category) FILTER (WHERE category <> 'прочее'), "
                    "'прочее'), sum(occurrences)::bigint, "
                    "min(first_seen), max(last_seen) FROM group_word_knowledge "
                    "WHERE group_id = %s GROUP BY word "
                    "ORDER BY sum(occurrences) DESC, max(last_seen) DESC, word LIMIT %s",
                    (group_id, min(max(int(limit), 1), 200)),
                ).fetchall()
        return [
            {"word": row[0], "category": row[1], "occurrences": row[2],
             "first_seen": row[3], "last_seen": row[4]}
            for row in rows
        ]

    def add_learned_replies(self, group_id: UUID, examples: list[tuple[str, str, str]]) -> int:
        if not examples:
            return 0
        with self._connection() as conn:
            for prompt, reply, intent in examples:
                conn.execute(
                    "INSERT INTO learned_replies(group_id, prompt, reply, intent) "
                    "VALUES (%s, %s, %s, %s) "
                    "ON CONFLICT (group_id, prompt, reply) DO UPDATE SET "
                    "occurrences = learned_replies.occurrences + 1, "
                    "intent = CASE WHEN EXCLUDED.intent <> '' THEN EXCLUDED.intent "
                    "ELSE learned_replies.intent END, updated_at = now()",
                    (group_id, prompt, reply, intent),
                )
        return len(examples)

    def add_local_learned_replies(
        self, group_id: UUID, contributor_user_id: int,
        examples: list[tuple[str, str, str]], prompt_user_id: int = 0,
    ) -> int:
        """Persist explicit same-group human reply pairs with erasable provenance."""
        if not examples:
            return 0
        contributor_key = self._privacy_digest("user", int(contributor_user_id))
        prompt_author_key = (
            self._privacy_digest("user", int(prompt_user_id)) if prompt_user_id else ""
        )
        with self._connection() as conn:
            for prompt, reply, intent in examples:
                prompt_text = str(prompt or "").strip()
                reply_text = str(reply or "").strip()
                if not prompt_text or not reply_text:
                    continue
                conn.execute(
                    "INSERT INTO local_learned_replies(group_id, contributor_key, "
                    "prompt_author_key, prompt, reply, intent) VALUES (%s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (group_id, contributor_key, prompt_author_key, prompt, reply) "
                    "DO UPDATE SET occurrences = local_learned_replies.occurrences + 1, "
                    "intent = CASE WHEN EXCLUDED.intent <> '' THEN EXCLUDED.intent "
                    "ELSE local_learned_replies.intent END, updated_at = now()",
                    (group_id, contributor_key, prompt_author_key,
                     prompt_text, reply_text, intent),
                )
        return len(examples)

    def get_learned_replies(self, group_id: UUID, limit: int = 50000) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT prompt, reply, max(intent), sum(occurrences)::bigint "
                "FROM ("
                "SELECT prompt, reply, intent, occurrences, updated_at FROM learned_replies "
                "WHERE group_id = %s UNION ALL "
                "SELECT prompt, reply, intent, occurrences, updated_at FROM teacher_learned_replies "
                "WHERE group_id = %s UNION ALL "
                "SELECT prompt, reply, intent, occurrences, updated_at FROM local_learned_replies "
                "WHERE group_id = %s) learned "
                "GROUP BY prompt, reply "
                "ORDER BY sum(occurrences) DESC, max(updated_at) DESC LIMIT %s",
                (group_id, group_id, group_id, min(max(int(limit), 1), 50000)),
            ).fetchall()
        return [
            {"prompt": row[0], "reply": row[1], "intent": row[2], "occurrences": int(row[3])}
            for row in rows
        ]

    def _privacy_digest(self, namespace: str, value: object) -> str:
        """Return a stable keyed digest; raw Telegram identifiers never enter shared tables."""
        secret = (os.environ.get("BUBEN_PRIVACY_SECRET") or
                  os.environ.get("BOT_TOKEN") or "").strip()
        if not secret:
            raise RuntimeError("задайте BUBEN_PRIVACY_SECRET (или BOT_TOKEN) для общей памяти")
        payload = f"{namespace}:{value}".encode("utf-8")
        return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()

    def add_shared_learned_replies(
        self, group_id: UUID, contributor_user_id: int,
        examples: list[tuple[str, str, str]], prompt_user_id: int = 0,
    ) -> int:
        """Store shared examples with keyed, non-reversible provenance digests."""
        if not examples:
            return 0
        group_key = self._privacy_digest("group", group_id)
        contributor_key = self._privacy_digest("user", int(contributor_user_id))
        prompt_author_key = self._privacy_digest("user", int(prompt_user_id))
        with self._connection() as conn:
            for prompt, reply, intent in examples:
                conn.execute(
                    "INSERT INTO shared_learned_replies("
                    "source_group_key, contributor_key, prompt_author_key, prompt, reply, intent) "
                    "VALUES (%s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (source_group_key, contributor_key, prompt_author_key, prompt, reply) "
                    "DO UPDATE SET occurrences = shared_learned_replies.occurrences + 1, "
                    "intent = CASE WHEN EXCLUDED.intent <> '' THEN EXCLUDED.intent "
                    "ELSE shared_learned_replies.intent END, updated_at = now()",
                    (group_key, contributor_key, prompt_author_key, prompt, reply, intent),
                )
        return len(examples)

    def get_shared_learned_replies(self, limit: int = 5000) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT prompt, reply, max(intent), sum(occurrences)::integer "
                "FROM shared_learned_replies GROUP BY prompt, reply "
                "ORDER BY sum(occurrences) DESC, max(updated_at) DESC LIMIT %s",
                (min(max(int(limit), 1), 10000),),
            ).fetchall()
        return [
            {"prompt": row[0], "reply": row[1], "intent": row[2], "occurrences": row[3]}
            for row in rows
        ]

    def forget_shared_knowledge_user(self, user_id: int) -> int:
        user_key = self._privacy_digest("user", int(user_id))
        with self._connection() as conn:
            queued_groups = [
                row[0] for row in conn.execute(
                    "SELECT DISTINCT group_id FROM teacher_message_queue "
                    "WHERE contributor_key = %s OR prompt_author_key = %s",
                    (user_key, user_key),
                ).fetchall()
            ]
            if queued_groups:
                conn.execute(
                    "DELETE FROM teacher_group_observations WHERE group_id = ANY(%s)",
                    (queued_groups,),
                )
            result = conn.execute(
                "DELETE FROM shared_learned_replies "
                "WHERE contributor_key = %s OR prompt_author_key = %s",
                (user_key, user_key),
            )
            local = conn.execute(
                "DELETE FROM local_learned_replies "
                "WHERE contributor_key = %s OR prompt_author_key = %s",
                (user_key, user_key),
            )
            words = conn.execute(
                "DELETE FROM group_word_knowledge WHERE contributor_key = %s",
                (user_key,),
            )
            feedback = conn.execute(
                "DELETE FROM bot_response_feedback WHERE contributor_key = %s",
                (user_key,),
            )
            queued = conn.execute(
                "DELETE FROM teacher_message_queue WHERE contributor_key = %s "
                "OR prompt_author_key = %s", (user_key, user_key)
            )
            taught = conn.execute(
                "DELETE FROM teacher_learned_replies WHERE contributor_key = %s "
                "OR prompt_author_key = %s", (user_key, user_key)
            )
            return (result.rowcount + local.rowcount + words.rowcount +
                    feedback.rowcount + queued.rowcount + taught.rowcount)

    def load_bot_state(self) -> dict[str, Any]:
        with self._connection() as conn:
            chats = conn.execute(
                "SELECT chat_id, paused, names FROM bot_chat_settings"
            ).fetchall()
            opted_out = conn.execute("SELECT user_id FROM bot_user_privacy").fetchall()
        return {
            "paused": [row[0] for row in chats if row[1]],
            "names": {
                str(row[0]): (row[2] if isinstance(row[2], list) else json.loads(row[2]))
                for row in chats if row[2]
            },
            "opted_out": [row[0] for row in opted_out],
        }

    def save_bot_state(self, state: dict[str, Any]) -> None:
        with self._connection() as conn:
            conn.execute("DELETE FROM bot_chat_settings")
            conn.execute("DELETE FROM bot_user_privacy")
            paused = set(state.get("paused", ()))
            names = state.get("names", {})
            chat_ids = paused | {int(chat_id) for chat_id in names}
            for chat_id in sorted(chat_ids):
                conn.execute(
                    "INSERT INTO bot_chat_settings(chat_id, paused, names) "
                    "VALUES (%s, %s, %s::jsonb)",
                    (chat_id, chat_id in paused,
                     json.dumps(names.get(str(chat_id), names.get(chat_id, [])), ensure_ascii=False)),
                )
            for user_id in sorted(set(state.get("opted_out", ()))):
                conn.execute(
                    "INSERT INTO bot_user_privacy(user_id) VALUES (%s)", (user_id,)
                )

    def get_group(self, group_id: UUID) -> Group | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT id, telegram_chat_id, title FROM groups WHERE id = %s",
                (group_id,),
            ).fetchone()
        return None if row is None else Group(*row)

    def iter_participants(self, group_id: UUID) -> Iterator[Participant]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT id, group_id, display_name, identity_source, telegram_peer_id "
                "FROM participants WHERE group_id = %s AND merged_into IS NULL ORDER BY id",
                (group_id,),
            ).fetchall()
        from .models import IdentitySource
        return iter([Participant(r[0], r[1], r[2], IdentitySource(r[3]), r[4]) for r in rows])

    def _canonical_participant(self, conn, participant_id: UUID | None):
        seen = set()
        current = participant_id
        while current is not None and current not in seen:
            seen.add(current)
            row = conn.execute(
                "SELECT merged_into FROM participants WHERE id = %s", (current,)
            ).fetchone()
            if row is None or row[0] is None:
                return current
            current = row[0]
        return current

    def get_participant(self, participant_id: UUID) -> Participant | None:
        with self._connection() as conn:
            canonical = self._canonical_participant(conn, participant_id)
            if canonical is None:
                return None
            row = conn.execute(
                "SELECT id, group_id, display_name, identity_source, telegram_peer_id "
                "FROM participants WHERE id = %s", (canonical,)
            ).fetchone()
        return None if row is None else Participant(
            row[0], row[1], row[2], IdentitySource(row[3]), row[4]
        )

    def find_participant_by_telegram_id(self, group_id: UUID,
                                        telegram_peer_id: str) -> Participant | None:
        from .ids import make_participant_id
        return self.get_participant(make_participant_id(group_id, telegram_peer_id))

    def get_corrections(self, group_id: UUID) -> tuple[IdentityCorrection, ...]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT number, correction_type, participant_id, related_participant_id, "
                "message_id, reason, recorded_at FROM identity_corrections "
                "WHERE group_id = %s ORDER BY number", (group_id,)
            ).fetchall()
        return tuple(IdentityCorrection(
            number=r[0], type=CorrectionType(r[1]), group_id=group_id,
            participant_id=r[2], related_participant_id=r[3],
            message_id=r[4], reason=r[5], recorded_at=r[6],
        ) for r in rows)

    def get_conflicts(self, group_id: UUID, *, active_only: bool = True):
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT v.message_id, v.version_number, v.edited_at, i.source_format, "
                "i.snapshot_at, v.content_metadata FROM message_versions v "
                "JOIN imports i ON i.id = v.import_id "
                "WHERE v.group_id = %s ORDER BY v.message_id, v.version_number",
                (group_id,),
            ).fetchall()
        by_message = {}
        rank = {SourceFormat.TELEGRAM_HTML: 0, SourceFormat.TELEGRAM_JSON: 1}
        for message_id, version, edited, source, snapshot, metadata in rows:
            metadata = metadata if isinstance(metadata, dict) else json.loads(metadata)
            key = (edited, SourceFormat(source), snapshot)
            by_message.setdefault(message_id, []).append((version, key, metadata.get("_fingerprint", "")))
        conflicts = []
        for message_id, versions in by_message.items():
            if not versions:
                continue
            priorities = [(edited or datetime.min.replace(tzinfo=UTC),
                           rank[source], snapshot) for _, (edited, source, snapshot), _ in versions]
            best = max(priorities)
            buckets = {}
            for version, key, fingerprint in versions:
                edited, source, snapshot = key
                buckets.setdefault((edited, source, snapshot), []).append((version, fingerprint))
            for (edited, source, snapshot), values in buckets.items():
                if len({fingerprint for _, fingerprint in values}) < 2:
                    continue
                is_active = (edited or datetime.min.replace(tzinfo=UTC),
                             rank[source], snapshot) == best
                if active_only and not is_active:
                    continue
                conflicts.append(VersionConflict(
                    message_id, source, snapshot, edited,
                    tuple(sorted(version for version, _ in values)), is_active
                ))
        return tuple(sorted(conflicts, key=lambda item: (str(item.message_id), item.snapshot_at)))

    def get_message(self, message_id: UUID) -> Message | None:
        with self._connection() as conn:
            row = conn.execute(
                "SELECT v.content_metadata, v.participant_id, m.is_deleted "
                "FROM message_versions v JOIN messages m ON m.id = v.message_id "
                "WHERE v.message_id = %s AND v.is_current",
                (message_id,),
            ).fetchone()
        if row is None or row[2]:
            return None
        metadata = row[0] if isinstance(row[0], dict) else json.loads(row[0])
        message = message_from_dict(metadata["message"])
        from dataclasses import replace
        reply_id = (make_message_id(message.group_id, message.reply_to_telegram_message_id)
                    if message.reply_to_telegram_message_id is not None
                    and message.reply_to_telegram_chat_id is None else None)
        return replace(message, participant_id=row[1], reply_to_message_id=reply_id)

    def iter_messages(self, group_id: UUID, *, after: MessageCursor | None = None,
                      author_id: UUID | None = None, start: datetime | None = None,
                      end: datetime | None = None, batch_size: int = 1000) -> Iterator[Message]:
        if batch_size < 1 or batch_size > 1000:
            raise ValueError("batch_size должен быть от 1 до 1000")
        if any(t is not None and t.utcoffset() is None for t in (start, end)):
            raise ValueError("границы периода должны содержать часовой пояс")
        if start is not None and end is not None and start > end:
            raise ValueError("start позже end")
        cursor = after
        while True:
            clauses = ["v.group_id = %s", "v.is_current", "m.is_deleted = FALSE"]
            params: list[Any] = [group_id]
            if author_id is not None:
                clauses.append("v.participant_id = %s")
                params.append(author_id)
            if start is not None:
                clauses.append("v.timestamp >= %s")
                params.append(start)
            if end is not None:
                clauses.append("v.timestamp < %s")
                params.append(end)
            if cursor is not None:
                clauses.append("(v.timestamp, m.telegram_message_id) > (%s, %s)")
                params.extend([cursor.timestamp, cursor.telegram_message_id])
            query = (
                "SELECT v.content_metadata, v.participant_id, v.timestamp, m.telegram_message_id "
                "FROM message_versions v JOIN messages m ON m.id = v.message_id WHERE "
                + " AND ".join(clauses)
                + " ORDER BY v.timestamp, m.telegram_message_id LIMIT %s"
            )
            with self._connection() as conn:
                rows = conn.execute(query, (*params, batch_size)).fetchall()
            if not rows:
                return
            for metadata, participant_id, timestamp, telegram_id in rows:
                metadata = metadata if isinstance(metadata, dict) else json.loads(metadata)
                from dataclasses import replace
                message = message_from_dict(metadata["message"])
                reply_id = (make_message_id(message.group_id, message.reply_to_telegram_message_id)
                            if message.reply_to_telegram_message_id is not None
                            and message.reply_to_telegram_chat_id is None else None)
                yield replace(message, participant_id=participant_id,
                              reply_to_message_id=reply_id)
                cursor = MessageCursor(timestamp, telegram_id)
            if len(rows) < batch_size:
                return

    def get_messages(self, group_id: UUID, *, author_id: UUID | None = None,
                     start: datetime | None = None, end: datetime | None = None,
                     after: MessageCursor | None = None, limit: int = 100) -> MessagePage:
        if not 1 <= limit <= 1000:
            raise ValueError("limit должен быть от 1 до 1000")
        batch_size = min(limit + 1, 1000)
        items = list(self.iter_messages(
            group_id, author_id=author_id, start=start, end=end,
            after=after, batch_size=batch_size
        ))
        if limit == 1000 and len(items) == 1000:
            cursor = MessageCursor.of(items[-1])
            extra = next(self.iter_messages(
                group_id, author_id=author_id, start=start, end=end,
                after=cursor, batch_size=1
            ), None)
            if extra is not None:
                items.append(extra)
        page = tuple(items[:limit])
        return MessagePage(page, MessageCursor.of(page[-1]) if len(items) > limit else None)

    def get_messages_by_author(self, group_id: UUID, participant_id: UUID, *,
                               start: datetime | None = None, end: datetime | None = None,
                               after: MessageCursor | None = None, limit: int = 100):
        if participant_id is None:
            raise ValueError("participant_id обязателен")
        return self.get_messages(group_id, author_id=participant_id, start=start,
                                 end=end, after=after, limit=limit)

    def get_messages_by_period(self, group_id: UUID, start: datetime, end: datetime, *,
                               author_id: UUID | None = None,
                               after: MessageCursor | None = None, limit: int = 100):
        if start is None or end is None:
            raise ValueError("start и end обязательны")
        return self.get_messages(group_id, author_id=author_id, start=start,
                                 end=end, after=after, limit=limit)

    def get_message_context(self, message_id: UUID, before: int = 10,
                            after: int = 10) -> MessageContext | None:
        if not 0 <= before <= 1000 or not 0 <= after <= 1000:
            raise ValueError("before и after должны быть от 0 до 1000")
        target = self.get_message(message_id)
        if target is None:
            return None
        timeline = list(self.iter_messages(target.group_id, batch_size=1000))
        try:
            index = next(i for i, item in enumerate(timeline) if item.id == message_id)
        except StopIteration:
            return None
        return MessageContext(tuple(timeline[max(0, index-before):index]), target,
                              tuple(timeline[index+1:index+1+after]))

    def get_reply_chain(self, message_id: UUID, *, max_depth: int = 100):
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

    def get_message_versions(self, message_id: UUID) -> tuple[MessageVersion, ...]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT content_metadata, recorded_at, is_current FROM message_versions "
                "WHERE message_id = %s ORDER BY version_number", (message_id,)
            ).fetchall()
        return tuple(
            MessageVersion(
                index + 1,
                message_from_dict((row[0] if isinstance(row[0], dict) else json.loads(row[0]))["message"]),
                row[1], row[2],
            ) for index, row in enumerate(rows)
        )

    def iter_explicit_replies(self, message_id: UUID) -> Iterator[Message]:
        target = self.get_message(message_id)
        if target is None:
            return iter(())
        return iter(self._replies(message_id, target.group_id))

    def _replies(self, message_id: UUID, group_id: UUID):
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT v.content_metadata, v.participant_id FROM message_versions v "
                "JOIN messages m ON m.id = v.message_id WHERE v.group_id = %s AND v.is_current "
                "AND m.is_deleted = FALSE AND v.reply_to_telegram_message_id = "
                "(SELECT telegram_message_id FROM messages WHERE id = %s) "
                "AND v.reply_to_telegram_chat_id IS NULL ORDER BY v.timestamp, m.telegram_message_id",
                (group_id, message_id),
            ).fetchall()
        from dataclasses import replace
        for metadata, participant_id in rows:
            metadata = metadata if isinstance(metadata, dict) else json.loads(metadata)
            message = message_from_dict(metadata["message"])
            reply_id = (make_message_id(message.group_id, message.reply_to_telegram_message_id)
                        if message.reply_to_telegram_message_id is not None
                        and message.reply_to_telegram_chat_id is None else None)
            yield replace(message, participant_id=participant_id,
                          reply_to_message_id=reply_id)

    def get_changes(self, group_id: UUID, *, after_position: int = 0, limit: int = 100):
        from .interfaces import ChangeBatch
        if not 1 <= limit <= 1000 or after_position < 0:
            raise ValueError("некорректный диапазон")
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT position, change_type, recorded_at, message_id, version_number, "
                "participant_id, related_participant_id FROM message_changes "
                "WHERE group_id = %s AND position > %s ORDER BY position LIMIT %s",
                (group_id, after_position, limit + 1),
            ).fetchall()
        events = tuple(ChangeEvent(
            position=r[0], type=ChangeType(r[1]), group_id=group_id,
            recorded_at=r[2], message_id=r[3], version_number=r[4],
            participant_id=r[5], related_participant_id=r[6],
        ) for r in rows[:limit])
        position = events[-1].position if events else after_position
        return ChangeBatch(events, position, len(rows) > limit)

    def get_latest_position(self, group_id: UUID) -> int:
        with self._connection() as conn:
            return conn.execute(
                "SELECT COALESCE(MAX(position), 0) FROM message_changes WHERE group_id = %s",
                (group_id,),
            ).fetchone()[0]



    def enqueue_teacher_message(self, group_id: UUID, telegram_message_id: int,
                                 contributor_user_id: int, prompt: str, reply: str,
                                 prompt_author_user_id: int | None = None) -> bool:
        """Queue a sanitized message for background learning; never blocks bot replies."""
        from .training import sanitize_shared_text
        clean_reply = sanitize_shared_text(reply)[:500]
        clean_prompt = sanitize_shared_text(prompt)[:500]
        if len(clean_reply) < 2:
            return False
        contributor_key = self._privacy_digest("user", int(contributor_user_id))
        parent_id = int(prompt_author_user_id or 0)
        prompt_author_key = self._privacy_digest("user", parent_id) if parent_id else ""
        with self._connection() as conn:
            result = conn.execute(
                "INSERT INTO teacher_message_queue(group_id, telegram_message_id, "
                "contributor_key, prompt_author_key, prompt, reply) "
                "VALUES (%s, %s, %s, %s, %s, %s) "
                "ON CONFLICT (group_id, telegram_message_id) DO NOTHING",
                (group_id, int(telegram_message_id), contributor_key, prompt_author_key,
                 clean_prompt, clean_reply),
            )
        return result.rowcount == 1

    def claim_teacher_jobs(self, limit: int = 30) -> list[dict[str, Any]]:
        """Claim a bounded batch atomically; multiple workers won't process the same job."""
        with self._connection() as conn:
            rows = conn.execute(
                "WITH picked AS (SELECT id FROM teacher_message_queue "
                "WHERE processed_at IS NULL AND attempts < 8 "
                "ORDER BY id FOR UPDATE SKIP LOCKED LIMIT %s) "
                "UPDATE teacher_message_queue q SET attempts = q.attempts + 1 "
                "FROM picked WHERE q.id = picked.id "
                "RETURNING q.id, q.group_id, q.prompt, q.reply, q.contributor_key, q.prompt_author_key",
                (min(max(int(limit), 1), 100),),
            ).fetchall()
        return [{"id": row[0], "group_id": row[1], "prompt": row[2], "reply": row[3],
                 "contributor_key": row[4], "prompt_author_key": row[5]}
                for row in rows]

    def add_teacher_learned_replies(self, group_id: UUID, examples: list[tuple]) -> int:
        """Persist teacher-generated variants with erasable author provenance."""
        if not examples:
            return 0
        with self._connection() as conn:
            for prompt, reply, intent, contributor_key, prompt_author_key in examples:
                conn.execute(
                    "INSERT INTO teacher_learned_replies(group_id, contributor_key, "
                    "prompt_author_key, prompt, reply, intent) VALUES (%s, %s, %s, %s, %s, %s) "
                    "ON CONFLICT (group_id, contributor_key, prompt_author_key, prompt, reply) "
                    "DO UPDATE SET occurrences = teacher_learned_replies.occurrences + 1, "
                    "updated_at = now()",
                    (group_id, contributor_key, prompt_author_key, prompt, reply, intent),
                )
        return len(examples)

    def finish_teacher_jobs(self, job_ids: list[int]) -> None:
        if not job_ids:
            return
        with self._connection() as conn:
            conn.execute(
                "UPDATE teacher_message_queue SET processed_at = now(), last_error = NULL "
                "WHERE id = ANY(%s)", (job_ids,)
            )

    def fail_teacher_jobs(self, job_ids: list[int], error_code: str) -> None:
        if not job_ids:
            return
        with self._connection() as conn:
            conn.execute(
                "UPDATE teacher_message_queue SET last_error = %s "
                "WHERE id = ANY(%s)", (error_code[:80], job_ids)
            )

    def get_teacher_observations(self, group_id: UUID, limit: int = 12) -> list[str]:
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT observation FROM teacher_group_observations "
                "WHERE group_id = %s ORDER BY created_at DESC LIMIT %s",
                (group_id, min(max(int(limit), 1), 50)),
            ).fetchall()
        result: list[str] = []
        for row in reversed(rows):
            value = row[0]
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except (TypeError, ValueError):
                    value = [value]
            if isinstance(value, list):
                result.extend(str(item)[:500] for item in value if isinstance(item, str))
        return result[-100:]

    def save_teacher_observations(self, group_id: UUID, observations: list[str],
                                  source_count: int) -> None:
        if not observations:
            return
        payload = json.dumps(observations[:12], ensure_ascii=False)
        with self._connection() as conn:
            conn.execute(
                "INSERT INTO teacher_group_observations(group_id, observation, source_count) "
                "VALUES (%s, %s::jsonb, %s)",
                (group_id, payload, max(0, int(source_count))),
            )

    def get_teacher_status(self, group_id: UUID) -> dict[str, int]:
        """Return durable learning counters for one group, without exposing message text or IDs."""
        with self._connection() as conn:
            queue = conn.execute(
                "SELECT COUNT(*) FILTER (WHERE processed_at IS NULL AND attempts < 8), "
                "COUNT(*) FILTER (WHERE processed_at IS NOT NULL), "
                "COUNT(*) FILTER (WHERE processed_at IS NULL AND attempts >= 8), "
                "COUNT(*) FILTER (WHERE last_error IS NOT NULL) "
                "FROM teacher_message_queue WHERE group_id = %s",
                (group_id,),
            ).fetchone()
            observations = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(source_count), 0) "
                "FROM teacher_group_observations WHERE group_id = %s",
                (group_id,),
            ).fetchone()
            learned = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(occurrences), 0) "
                "FROM teacher_learned_replies WHERE group_id = %s",
                (group_id,),
            ).fetchone()
        return {
            "pending_jobs": int(queue[0] or 0),
            "processed_jobs": int(queue[1] or 0),
            "stalled_jobs": int(queue[2] or 0),
            "jobs_with_errors": int(queue[3] or 0),
            "observation_batches": int(observations[0] or 0),
            "observed_source_messages": int(observations[1] or 0),
            "learned_reply_variants": int(learned[0] or 0),
            "learned_reply_occurrences": int(learned[1] or 0),
        }


    # --- local knowledge / feedback (additive, safe) ---
    def add_knowledge_item(self, group_id: UUID, *, kind: str, subject: str, content: str,
                           source: str = "dialogue", confidence: float = 0.5) -> bool:
        content = " ".join(str(content or "").split()).strip()
        if not content:
            return False
        fp = hashlib.sha256(f"{group_id}|{kind}|{subject}|{content}".casefold().encode("utf-8")).hexdigest()
        with self._connection() as conn:
            row = conn.execute(
                """
                INSERT INTO bot_knowledge_items(group_id, kind, subject, content, source, confidence, fingerprint)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (group_id, fingerprint) DO UPDATE SET
                    confidence = GREATEST(bot_knowledge_items.confidence, EXCLUDED.confidence),
                    updated_at = now(),
                    active = TRUE
                RETURNING (xmax = 0) AS inserted
                """,
                (group_id, str(kind)[:40], str(subject)[:200], content[:2000], str(source)[:80], float(confidence), fp),
            ).fetchone()
        return bool(row and row[0])

    def get_knowledge_items(self, group_id: UUID, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._connection() as conn:
            rows = conn.execute(
                """
                SELECT kind, subject, content, source, confidence, created_at, updated_at
                FROM bot_knowledge_items
                WHERE group_id = %s AND active = TRUE
                ORDER BY confidence DESC, updated_at DESC
                LIMIT %s
                """,
                (group_id, min(max(int(limit), 1), 500)),
            ).fetchall()
        return [
            {"kind": r[0], "subject": r[1], "content": r[2], "source": r[3],
             "confidence": float(r[4]), "created_at": r[5], "updated_at": r[6]}
            for r in rows
        ]

    def record_response_feedback(self, group_id: UUID, *, prompt_text: str, reply_text: str,
                                 outcome: str, confidence: float = 0.0,
                                 user_id: int | None = None) -> None:
        contributor_key = (
            self._privacy_digest("user", int(user_id)) if user_id is not None else ""
        )
        with self._connection() as conn:
            conn.execute(
                """
                INSERT INTO bot_response_feedback(
                    group_id, prompt_text, reply_text, outcome, confidence, contributor_key
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (group_id, str(prompt_text or "")[:500], str(reply_text or "")[:1000],
                 str(outcome or "unknown")[:40], float(confidence), contributor_key),
            )

    def get_learning_progress(self, group_id: UUID) -> dict[str, int]:
        """Counts for offline learning progress without exposing message text."""
        with self._connection() as conn:
            messages = conn.execute(
                "SELECT COUNT(*) FROM message_versions v JOIN messages m "
                "ON m.id = v.message_id WHERE v.group_id = %s AND v.is_current "
                "AND m.is_deleted = FALSE", (group_id,),
            ).fetchone()[0]
            participants = conn.execute(
                "SELECT COUNT(*) FROM participants WHERE group_id = %s "
                "AND merged_into IS NULL", (group_id,),
            ).fetchone()[0]
            words = conn.execute(
                "SELECT COUNT(DISTINCT word), COALESCE(SUM(occurrences), 0) "
                "FROM group_word_knowledge WHERE group_id = %s", (group_id,),
            ).fetchone()
            learned = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(occurrences), 0) FROM ("
                "SELECT prompt, reply, SUM(occurrences)::bigint AS occurrences FROM ("
                "SELECT prompt, reply, occurrences FROM learned_replies WHERE group_id = %s "
                "UNION ALL SELECT prompt, reply, occurrences FROM teacher_learned_replies "
                "WHERE group_id = %s "
                "UNION ALL SELECT prompt, reply, occurrences FROM local_learned_replies "
                "WHERE group_id = %s) all_learned GROUP BY prompt, reply) grouped",
                (group_id, group_id, group_id),
            ).fetchone()
            knowledge = conn.execute(
                "SELECT COUNT(*) FROM bot_knowledge_items WHERE group_id = %s AND active = TRUE",
                (group_id,),
            ).fetchone()[0]
            feedback = conn.execute(
                "SELECT COUNT(*), "
                "COUNT(*) FILTER (WHERE outcome = 'local_answer'), "
                "COUNT(*) FILTER (WHERE outcome = 'clarify'), "
                "COUNT(*) FILTER (WHERE outcome = 'fallback'), "
                "COUNT(*) FILTER (WHERE outcome = 'identity_guard') "
                "FROM bot_response_feedback WHERE group_id = %s", (group_id,),
            ).fetchone()
        return {
            "messages": int(messages),
            "participants": int(participants),
            "unique_words": int(words[0] or 0),
            "word_observations": int(words[1] or 0),
            "learned_replies": int(learned[0] or 0),
            "learned_occurrences": int(learned[1] or 0),
            "knowledge_items": int(knowledge),
            "feedback_total": int(feedback[0] or 0),
            "local_answers": int(feedback[1] or 0),
            "clarifications": int(feedback[2] or 0),
            "fallbacks": int(feedback[3] or 0),
            "identity_guards": int(feedback[4] or 0),
        }


def main() -> None:
    """CLI: python -m group_intelligence.postgres --migrate."""
    import argparse
    parser = argparse.ArgumentParser(description="Buben PostgreSQL maintenance")
    parser.add_argument("--migrate", action="store_true", help="применить SQL миграции")
    args = parser.parse_args()
    if args.migrate:
        PostgresMessageRepository.apply_migrations()
        print("Миграции Buben применены.")
    else:
        parser.error("укажите --migrate")


if __name__ == "__main__":
    main()
