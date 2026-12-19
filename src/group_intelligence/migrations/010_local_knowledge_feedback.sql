-- Local self-learning support (additive, safe).
CREATE TABLE IF NOT EXISTS bot_knowledge_items (
    id BIGSERIAL PRIMARY KEY,
    group_id UUID NOT NULL,
    kind TEXT NOT NULL DEFAULT 'fact',
    subject TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'dialogue',
    confidence REAL NOT NULL DEFAULT 0.5,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    fingerprint CHAR(64) NOT NULL,
    UNIQUE (group_id, fingerprint)
);

CREATE INDEX IF NOT EXISTS bot_knowledge_items_group_active
    ON bot_knowledge_items(group_id, active, updated_at DESC);

CREATE TABLE IF NOT EXISTS bot_response_feedback (
    id BIGSERIAL PRIMARY KEY,
    group_id UUID NOT NULL,
    prompt_text TEXT NOT NULL DEFAULT '',
    reply_text TEXT NOT NULL DEFAULT '',
    outcome TEXT NOT NULL DEFAULT 'unknown',
    confidence REAL NOT NULL DEFAULT 0,
    contributor_key TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS bot_response_feedback_group_created
    ON bot_response_feedback(group_id, created_at DESC);

CREATE INDEX IF NOT EXISTS bot_response_feedback_contributor
    ON bot_response_feedback(contributor_key)
    WHERE contributor_key <> '';
