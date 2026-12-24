-- Prev-file: 1798060497-1542b61f-down.sql
-- Author: julien@polarsen.io
-- Description: Drop the upload claim timestamp

SET LOCAL lock_timeout = '5s';

ALTER TABLE general.chat_uploads
    DROP COLUMN IF EXISTS claimed_at;
