-- Durable, per-group word observations. Existing messages and learned replies are untouched.
CREATE TABLE IF NOT EXISTS group_word_knowledge (
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    word TEXT NOT NULL,
    category TEXT NOT NULL,
    occurrences BIGINT NOT NULL DEFAULT 1 CHECK (occurrences > 0),
    first_seen TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (group_id, word)
);
CREATE INDEX IF NOT EXISTS group_word_knowledge_rank_idx
    ON group_word_knowledge (group_id, occurrences DESC, word);
