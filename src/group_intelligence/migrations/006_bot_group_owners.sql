-- Bind each Telegram group to its verified creator for private management.
-- No existing history, training examples, or teacher data is modified.
CREATE TABLE IF NOT EXISTS bot_group_owners (
    group_id UUID PRIMARY KEY,
    telegram_chat_id BIGINT NOT NULL UNIQUE,
    owner_user_id BIGINT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    verified_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS bot_group_owners_owner_idx
    ON bot_group_owners(owner_user_id);
