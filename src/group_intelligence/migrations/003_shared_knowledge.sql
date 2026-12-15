-- Cross-group response patterns only; no group IDs, names, or raw message history.
CREATE TABLE IF NOT EXISTS shared_learned_replies (
    prompt TEXT NOT NULL,
    reply TEXT NOT NULL,
    intent TEXT NOT NULL DEFAULT '',
    occurrences INTEGER NOT NULL DEFAULT 1 CHECK (occurrences > 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (prompt, reply)
);
CREATE INDEX IF NOT EXISTS shared_learned_replies_intent
    ON shared_learned_replies(intent);
