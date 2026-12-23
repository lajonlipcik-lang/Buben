-- Preserve uploaded photo originals with their private Mini App messages.
ALTER TABLE miniapp_messages
    ADD COLUMN IF NOT EXISTS attachment_data_url TEXT,
    ADD COLUMN IF NOT EXISTS attachment_filename TEXT;
