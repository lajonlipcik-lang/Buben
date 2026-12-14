-- Persistent bot settings and privacy choices.
CREATE TABLE IF NOT EXISTS bot_chat_settings (
    chat_id BIGINT PRIMARY KEY,
    paused BOOLEAN NOT NULL DEFAULT FALSE,
    names JSONB NOT NULL DEFAULT '[]'::jsonb
);
CREATE TABLE IF NOT EXISTS bot_user_privacy (
    user_id BIGINT PRIMARY KEY,
    opted_out_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
