-- Prev-file: 1798060497-1542b61f-up.sql
-- Author: julien@polarsen.io
-- Description: Track when a worker started an upload, so a killed worker counts as a failed attempt

SET LOCAL lock_timeout = '5s';

ALTER TABLE general.chat_uploads
    ADD COLUMN IF NOT EXISTS claimed_at TIMESTAMPTZ;

COMMENT ON COLUMN general.chat_uploads.claimed_at IS 'UTC timestamp when a worker started the current ingestion attempt; NULL when none is running.';
