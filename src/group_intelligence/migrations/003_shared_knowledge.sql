-- Cross-group response patterns with both sides attributed for /forget_me.
CREATE TABLE IF NOT EXISTS shared_learned_replies (
    source_group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    contributor_user_id BIGINT NOT NULL,
    prompt_user_id BIGINT NOT NULL DEFAULT 0,
    prompt TEXT NOT NULL,
    reply TEXT NOT NULL,
    intent TEXT NOT NULL DEFAULT '',
    occurrences INTEGER NOT NULL DEFAULT 1 CHECK (occurrences > 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source_group_id, contributor_user_id, prompt_user_id, prompt, reply)
);
CREATE INDEX IF NOT EXISTS shared_learned_replies_intent
    ON shared_learned_replies(intent);
CREATE INDEX IF NOT EXISTS shared_learned_replies_contributor
    ON shared_learned_replies(contributor_user_id, prompt_user_id);
