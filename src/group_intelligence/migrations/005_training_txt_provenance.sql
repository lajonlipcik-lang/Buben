-- Track TXT imports by content checksum and retain per-import occurrence deltas.
-- Existing learned rows intentionally remain un-attributed and are never auto-deleted.
CREATE TABLE IF NOT EXISTS training_txt_imports (
    id UUID PRIMARY KEY,
    group_id UUID NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    source_checksum CHAR(64) NOT NULL,
    contributor_key CHAR(64) NOT NULL,
    local_pairs INTEGER NOT NULL DEFAULT 0 CHECK (local_pairs >= 0),
    shared_pairs INTEGER NOT NULL DEFAULT 0 CHECK (shared_pairs >= 0),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (group_id, source_checksum)
);

CREATE TABLE IF NOT EXISTS training_txt_import_items (
    import_id UUID NOT NULL REFERENCES training_txt_imports(id) ON DELETE CASCADE,
    prompt TEXT NOT NULL,
    reply TEXT NOT NULL,
    intent TEXT NOT NULL DEFAULT '',
    local_occurrences INTEGER NOT NULL DEFAULT 0 CHECK (local_occurrences >= 0),
    shared_prompt TEXT NOT NULL DEFAULT '',
    shared_reply TEXT NOT NULL DEFAULT '',
    shared_occurrences INTEGER NOT NULL DEFAULT 0 CHECK (shared_occurrences >= 0),
    PRIMARY KEY (import_id, prompt, reply)
);
