ALTER TABLE buben_miniapp_groq_usage
    ADD COLUMN IF NOT EXISTS total_tokens BIGINT NOT NULL DEFAULT 0;

