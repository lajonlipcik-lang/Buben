-- Buben PostgreSQL schema, migration 001.
-- Apply once with psql -v ON_ERROR_STOP=1 -f migrations/001_initial.sql.
BEGIN;

CREATE TABLE IF NOT EXISTS groups (
    id UUID PRIMARY KEY,
    telegram_chat_id BIGINT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    observed_at TIMESTAMPTZ NOT NULL
);

CREATE TABLE IF NOT EXISTS imports (
    id UUID PRIMARY KEY,
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    source_format TEXT NOT NULL CHECK (source_format IN ('telegram_json', 'telegram_html')),
    source_checksum CHAR(64) NOT NULL,
    snapshot_at TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (group_id, source_checksum)
);

CREATE TABLE IF NOT EXISTS participants (
    id UUID PRIMARY KEY,
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    display_name TEXT,
    identity_source TEXT NOT NULL CHECK (identity_source IN ('telegram_id', 'display_name')),
    telegram_peer_id TEXT,
    observed_at TIMESTAMPTZ NOT NULL DEFAULT '-infinity',
    merged_into UUID REFERENCES participants(id),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    CHECK (
        (identity_source = 'telegram_id' AND telegram_peer_id IS NOT NULL) OR
        (identity_source = 'display_name' AND telegram_peer_id IS NULL AND display_name IS NOT NULL)
    ),
    UNIQUE (id, group_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS participants_telegram_identity
    ON participants(group_id, telegram_peer_id) WHERE telegram_peer_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS raw_records (
    id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    import_id UUID NOT NULL REFERENCES imports(id) ON DELETE CASCADE,
    source_order BIGINT NOT NULL CHECK (source_order >= 0),
    payload TEXT NOT NULL,
    checksum CHAR(64) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (import_id, source_order),
    UNIQUE (id, group_id)
);

CREATE TABLE IF NOT EXISTS messages (
    id UUID PRIMARY KEY,
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    telegram_message_id BIGINT NOT NULL CHECK (telegram_message_id <> 0),
    is_deleted BOOLEAN NOT NULL DEFAULT FALSE,
    deleted_at TIMESTAMPTZ,
    deleted_evidence TEXT,
    UNIQUE (group_id, telegram_message_id),
    CHECK (
        (is_deleted = FALSE AND deleted_at IS NULL AND deleted_evidence IS NULL) OR
        (is_deleted = TRUE AND deleted_at IS NOT NULL AND deleted_evidence IS NOT NULL)
    )
);

CREATE TABLE IF NOT EXISTS message_versions (
    message_id UUID NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    version_number INTEGER NOT NULL CHECK (version_number > 0),
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    import_id UUID NOT NULL REFERENCES imports(id),
    raw_record_id BIGINT NOT NULL,
    participant_id UUID,
    timestamp TIMESTAMPTZ NOT NULL,
    edited_at TIMESTAMPTZ,
    message_type TEXT NOT NULL CHECK (message_type IN ('text', 'media', 'service', 'empty', 'other')),
    text TEXT NOT NULL DEFAULT '',
    reply_to_telegram_message_id BIGINT,
    reply_to_telegram_chat_id BIGINT,
    content_metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    normalizer_version INTEGER NOT NULL CHECK (normalizer_version > 0),
    is_current BOOLEAN NOT NULL DEFAULT FALSE,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (message_id, version_number),
    FOREIGN KEY (raw_record_id, group_id) REFERENCES raw_records(id, group_id),
    FOREIGN KEY (participant_id, group_id) REFERENCES participants(id, group_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_current_message_version
    ON message_versions(message_id) WHERE is_current;
CREATE INDEX IF NOT EXISTS message_versions_group_timeline
    ON message_versions(group_id, timestamp, message_id) WHERE is_current;

CREATE TABLE IF NOT EXISTS message_changes (
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    position BIGINT NOT NULL CHECK (position > 0),
    change_type TEXT NOT NULL,
    message_id UUID,
    version_number INTEGER,
    participant_id UUID,
    related_participant_id UUID,
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (group_id, position),
    FOREIGN KEY (message_id, version_number)
        REFERENCES message_versions(message_id, version_number),
    FOREIGN KEY (participant_id) REFERENCES participants(id),
    FOREIGN KEY (related_participant_id) REFERENCES participants(id)
);
CREATE INDEX IF NOT EXISTS message_changes_group_type
    ON message_changes(group_id, change_type, position);

CREATE TABLE IF NOT EXISTS identity_corrections (
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    number BIGINT NOT NULL CHECK (number > 0),
    correction_type TEXT NOT NULL,
    participant_id UUID,
    related_participant_id UUID,
    message_id UUID REFERENCES messages(id),
    reason TEXT NOT NULL CHECK (length(btrim(reason)) > 0),
    recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (group_id, number),
    FOREIGN KEY (participant_id) REFERENCES participants(id),
    FOREIGN KEY (related_participant_id) REFERENCES participants(id)
);

CREATE TABLE IF NOT EXISTS message_reactions (
    message_id UUID NOT NULL,
    version_number INTEGER NOT NULL,
    value TEXT NOT NULL,
    count INTEGER NOT NULL CHECK (count > 0),
    is_custom BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (message_id, version_number, value),
    FOREIGN KEY (message_id, version_number)
        REFERENCES message_versions(message_id, version_number) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS message_mentions (
    message_id UUID NOT NULL,
    version_number INTEGER NOT NULL,
    ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
    mention_kind TEXT NOT NULL,
    mention_text TEXT NOT NULL,
    telegram_user_id BIGINT,
    PRIMARY KEY (message_id, version_number, ordinal),
    FOREIGN KEY (message_id, version_number)
        REFERENCES message_versions(message_id, version_number) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS raw_records_group_import
    ON raw_records(group_id, import_id, source_order);
CREATE INDEX IF NOT EXISTS message_versions_author_timeline
    ON message_versions(group_id, participant_id, timestamp) WHERE is_current;

