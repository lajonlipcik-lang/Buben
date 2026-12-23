-- Feedback on Mini App assistant messages.
CREATE TABLE IF NOT EXISTS miniapp_message_feedback (
    id BIGSERIAL PRIMARY KEY,
    message_id BIGINT NOT NULL REFERENCES miniapp_messages(id) ON DELETE CASCADE,
    chat_id UUID NOT NULL REFERENCES miniapp_chats(id) ON DELETE CASCADE,
    telegram_user_id BIGINT NOT NULL REFERENCES miniapp_users(telegram_user_id) ON DELETE CASCADE,
    rating TEXT NOT NULL CHECK (rating IN ('up', 'down')),
    reasons TEXT[] NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (message_id, telegram_user_id)
);

CREATE INDEX IF NOT EXISTS miniapp_message_feedback_created_idx
    ON miniapp_message_feedback (created_at DESC);
