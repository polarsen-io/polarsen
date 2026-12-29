-- Prev-file: 1798186298-4d850b14-down.sql
-- Author: julien@polarsen.io
-- Description: Back to one chat per upload, no conversation choice and 10,000-character messages

SET LOCAL lock_timeout = '5s';

-- 4. Longer messages are kept: the old limit is only validated when every message fits
ALTER TABLE general.chat_messages
    DROP CONSTRAINT IF EXISTS chat_messages_message_check,
    ADD CONSTRAINT chat_messages_message_check CHECK (LENGTH(message) < 10000) NOT VALID;
COMMENT ON CONSTRAINT chat_messages_message_check ON general.chat_messages IS NULL;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM general.chat_messages WHERE LENGTH(message) >= 10000) THEN
        ALTER TABLE general.chat_messages VALIDATE CONSTRAINT chat_messages_message_check;
    END IF;
END $$;

-- 3. Only the latest upload of the same bytes stays active
UPDATE general.chat_uploads cu
SET superseded = TRUE
WHERE NOT cu.superseded
  AND EXISTS (
    SELECT 1
    FROM general.chat_uploads newer
    WHERE newer.md5 = cu.md5
      AND newer.user_id = cu.user_id
      AND NOT newer.superseded
      AND (newer.created_at, newer.id) > (cu.created_at, cu.id)
);

DROP INDEX IF EXISTS general.unique_chat_uploads;
CREATE UNIQUE INDEX unique_chat_uploads
    ON general.chat_uploads (md5, user_id)
    WHERE NOT superseded;
COMMENT ON INDEX general.unique_chat_uploads IS 'Prevents duplicate active uploads of the same export bytes per user.';

ALTER TABLE general.chat_uploads
    DROP COLUMN IF EXISTS chat_codes,
    DROP COLUMN IF EXISTS error_message;

-- 2. A processed upload needs a chat again: uploads with several chats keep their first one
UPDATE general.chat_uploads cu
SET chat_id = (SELECT MIN(l.chat_id) FROM general.chat_upload_chats l WHERE l.upload_id = cu.id)
WHERE cu.chat_id IS NULL
  AND cu.processed_at IS NOT NULL;

ALTER TABLE general.chat_uploads
    DROP CONSTRAINT IF EXISTS processed_at_valid,
    ADD CONSTRAINT processed_at_valid CHECK ((chat_id IS NULL) = (processed_at IS NULL));
COMMENT ON CONSTRAINT processed_at_valid ON general.chat_uploads IS NULL;
COMMENT ON COLUMN general.chat_uploads.chat_id IS NULL;

DROP TABLE IF EXISTS general.chat_upload_chats;

-- 1. Chat types still referenced by imported data are kept
DELETE FROM general.chat_types ct
WHERE ct.id IN (1, 2)
  AND NOT EXISTS (SELECT 1 FROM general.chats c WHERE c.chat_type_id = ct.id)
  AND NOT EXISTS (SELECT 1 FROM general.chat_users u WHERE u.chat_source_id = ct.id)
  AND NOT EXISTS (SELECT 1 FROM general.chat_uploads up WHERE up.chat_type_id = ct.id);
