-- Durable background teacher queue and audit trail. Existing knowledge tables are untouched.
CREATE TABLE IF NOT EXISTS teacher_message_queue (
    id BIGSERIAL PRIMARY KEY,
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    telegram_message_id BIGINT NOT NULL,
    contributor_key TEXT NOT NULL,
    prompt_author_key TEXT NOT NULL DEFAULT '',
    prompt TEXT NOT NULL DEFAULT '',
    reply TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    processed_at TIMESTAMPTZ,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    UNIQUE (group_id, telegram_message_id)
);
CREATE INDEX IF NOT EXISTS teacher_queue_pending
    ON teacher_message_queue (id) WHERE processed_at IS NULL;
CREATE TABLE IF NOT EXISTS teacher_group_observations (
    id BIGSERIAL PRIMARY KEY,
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    observation JSONB NOT NULL,
    source_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS teacher_observations_group_time
    ON teacher_group_observations (group_id, created_at DESC);

CREATE INDEX IF NOT EXISTS teacher_queue_contributor ON teacher_message_queue(contributor_key, prompt_author_key);

CREATE TABLE IF NOT EXISTS teacher_learned_replies (
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    contributor_key TEXT NOT NULL,
    prompt_author_key TEXT NOT NULL DEFAULT '',
    prompt TEXT NOT NULL,
    reply TEXT NOT NULL,
    intent TEXT NOT NULL DEFAULT '',
    occurrences INTEGER NOT NULL DEFAULT 1 CHECK (occurrences > 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (group_id, contributor_key, prompt_author_key, prompt, reply)
);
CREATE INDEX IF NOT EXISTS teacher_learned_replies_lookup
    ON teacher_learned_replies(group_id, prompt);
