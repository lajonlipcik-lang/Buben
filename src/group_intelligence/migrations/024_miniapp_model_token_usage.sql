ALTER TABLE buben_miniapp_groq_usage
    ADD COLUMN IF NOT EXISTS total_tokens BIGINT NOT NULL DEFAULT 0;

ALTER TABLE buben_miniapp_groq_usage
    ADD COLUMN IF NOT EXISTS mode TEXT NOT NULL DEFAULT 'base';

CREATE INDEX IF NOT EXISTS buben_miniapp_groq_usage_mode_time_idx
    ON buben_miniapp_groq_usage (mode, requested_at DESC);
