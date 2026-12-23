-- Prev-file: 1797972782-13a96ea6-up.sql
-- Author: julien@polarsen.io
-- Description: Track failed ingestion attempts for chat uploads

SET LOCAL lock_timeout = '5s';

ALTER TABLE general.chat_uploads
    ADD COLUMN IF NOT EXISTS error_count INT         NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS error_at    TIMESTAMPTZ;

COMMENT ON COLUMN general.chat_uploads.error_count IS 'Number of failed ingestion attempts; the worker stops retrying at its limit.';
COMMENT ON COLUMN general.chat_uploads.error_at IS 'UTC timestamp of the last failed ingestion attempt; NULL if none failed.';
