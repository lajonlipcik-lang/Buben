-- Persistent private conversations for the Buben Telegram Mini App.
CREATE TABLE IF NOT EXISTS miniapp_users (
    telegram_user_id BIGINT PRIMARY KEY,
    username TEXT,
    first_name TEXT NOT NULL DEFAULT '',
    last_name TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS miniapp_chats (
    id UUID PRIMARY KEY,
    telegram_user_id BIGINT NOT NULL REFERENCES miniapp_users(telegram_user_id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT 'Новый чат',
    model TEXT NOT NULL DEFAULT 'base' CHECK (model IN ('base', 'human', 'code')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS miniapp_chats_user_updated_idx
    ON miniapp_chats (telegram_user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS miniapp_messages (
    id BIGSERIAL PRIMARY KEY,
    chat_id UUID NOT NULL REFERENCES miniapp_chats(id) ON DELETE CASCADE,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS miniapp_messages_chat_id_idx
    ON miniapp_messages (chat_id, id);
