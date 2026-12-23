-- Prev-file: 1797972782-13a96ea6-down.sql
-- Author: julien@polarsen.io
-- Description: Drop failed ingestion tracking from chat uploads

SET LOCAL lock_timeout = '5s';

ALTER TABLE general.chat_uploads
    DROP COLUMN IF EXISTS error_at,
    DROP COLUMN IF EXISTS error_count;
