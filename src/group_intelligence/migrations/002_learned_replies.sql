-- Persist TXT-derived response examples separately for each Telegram group.
CREATE TABLE IF NOT EXISTS learned_replies (
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    prompt TEXT NOT NULL,
    reply TEXT NOT NULL,
    intent TEXT NOT NULL DEFAULT '',
    occurrences INTEGER NOT NULL DEFAULT 1 CHECK (occurrences > 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (group_id, prompt, reply)
);
CREATE INDEX IF NOT EXISTS learned_replies_group_intent
    ON learned_replies(group_id, intent);
