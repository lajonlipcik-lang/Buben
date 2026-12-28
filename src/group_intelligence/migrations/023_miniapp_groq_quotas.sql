CREATE TABLE IF NOT EXISTS buben_miniapp_groq_usage (
    id BIGSERIAL PRIMARY KEY,
    telegram_user_id BIGINT NOT NULL,
    requested_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS buben_miniapp_groq_usage_user_time_idx
    ON buben_miniapp_groq_usage (telegram_user_id, requested_at DESC);
