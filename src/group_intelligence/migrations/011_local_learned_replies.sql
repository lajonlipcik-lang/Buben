-- Offline learning from explicit human-to-human Telegram replies.
-- Rows keep keyed provenance so /forget_me can erase a user's contributions.
CREATE TABLE IF NOT EXISTS local_learned_replies (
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

CREATE INDEX IF NOT EXISTS local_learned_replies_lookup
    ON local_learned_replies(group_id, prompt);
