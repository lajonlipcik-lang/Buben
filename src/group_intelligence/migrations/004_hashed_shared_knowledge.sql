-- Replace the pre-release shared table: its raw Telegram IDs and group UUIDs
-- were not acceptable provenance identifiers for a cross-group corpus.
-- Shared examples are retained, but provenance is stored as keyed HMAC digests.
DROP TABLE IF EXISTS shared_learned_replies;
CREATE TABLE shared_learned_replies (
    source_group_key CHAR(64) NOT NULL,
    contributor_key CHAR(64) NOT NULL,
    prompt_author_key CHAR(64) NOT NULL,
    prompt TEXT NOT NULL,
    reply TEXT NOT NULL,
    intent TEXT NOT NULL DEFAULT '',
    occurrences INTEGER NOT NULL DEFAULT 1 CHECK (occurrences > 0),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (source_group_key, contributor_key, prompt_author_key, prompt, reply)
);
CREATE INDEX shared_learned_replies_intent
    ON shared_learned_replies(intent);
CREATE INDEX shared_learned_replies_provenance
    ON shared_learned_replies(contributor_key, prompt_author_key);
