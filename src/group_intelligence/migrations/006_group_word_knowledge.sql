-- Durable, per-group word observations, attributed by a keyed contributor digest.
-- /forget_me can remove a user's contribution without erasing other members' learning.
CREATE TABLE IF NOT EXISTS group_word_knowledge (
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    contributor_key CHAR(64) NOT NULL,
    word TEXT NOT NULL,
    category TEXT NOT NULL,
    occurrences BIGINT NOT NULL DEFAULT 1 CHECK (occurrences > 0),
    first_seen TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (group_id, contributor_key, word)
);
CREATE INDEX IF NOT EXISTS group_word_knowledge_rank_idx
    ON group_word_knowledge (group_id, word, occurrences DESC);
