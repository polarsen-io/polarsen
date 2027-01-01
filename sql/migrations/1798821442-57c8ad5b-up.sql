-- Prev-file: 1798706346-1a486c25-up.sql
-- Author: julien@polarsen.io
-- Description: Slack and WhatsApp chat types, several chats per upload, chosen conversations and longer messages

SET LOCAL lock_timeout = '5s';

-- 1. Chat types of the new sources (ids match polarsen.sources.CHAT_TYPE_IDS)
INSERT INTO general.chat_types (id, name, internal_code)
VALUES (1, 'Slack', 'slack'),
       (2, 'WhatsApp', 'whatsapp')
ON CONFLICT DO NOTHING;

-- 2. An upload can produce several chats
CREATE TABLE IF NOT EXISTS general.chat_upload_chats
(
    upload_id  BIGINT      NOT NULL,
    chat_id    BIGINT      NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chat_upload_chats_pkey PRIMARY KEY (upload_id, chat_id),
    CONSTRAINT chat_upload_chats_upload_id_fkey FOREIGN KEY (upload_id)
        REFERENCES general.chat_uploads (id) ON DELETE CASCADE,
    CONSTRAINT chat_upload_chats_chat_id_fkey FOREIGN KEY (chat_id)
        REFERENCES general.chats (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS chat_upload_chats_chat_id_idx
    ON general.chat_upload_chats (chat_id);

INSERT INTO general.chat_upload_chats (upload_id, chat_id)
SELECT id, chat_id
FROM general.chat_uploads
WHERE chat_id IS NOT NULL
ON CONFLICT DO NOTHING;

-- chat_id stays for the previous release and is only set when the upload produced exactly one chat
ALTER TABLE general.chat_uploads
    DROP CONSTRAINT IF EXISTS processed_at_valid,
    ADD CONSTRAINT processed_at_valid CHECK (chat_id IS NULL OR processed_at IS NOT NULL);

-- 3. Conversations chosen at upload time, part of what makes an upload a duplicate
ALTER TABLE general.chat_uploads
    ADD COLUMN IF NOT EXISTS chat_codes    TEXT[],
    ADD COLUMN IF NOT EXISTS error_message TEXT,
    DROP CONSTRAINT IF EXISTS chat_codes_valid,
    ADD CONSTRAINT chat_codes_valid CHECK (chat_codes IS NULL OR CARDINALITY(chat_codes) > 0),
    DROP CONSTRAINT IF EXISTS error_message_valid,
    ADD CONSTRAINT error_message_valid CHECK (LENGTH(error_message) < 1000);

DROP INDEX IF EXISTS general.unique_chat_uploads;
-- Hashed: hundreds of chosen conversations do not fit in an index entry
CREATE UNIQUE INDEX unique_chat_uploads
    ON general.chat_uploads (md5, user_id, COALESCE(hash_array_extended(chat_codes, 0), 0))
    WHERE NOT superseded;

-- 4. Slack truncates a message text at 40,000 characters
-- NOT VALID skips a locking scan: existing messages already passed the lower limit
ALTER TABLE general.chat_messages
    DROP CONSTRAINT IF EXISTS chat_messages_message_check,
    ADD CONSTRAINT chat_messages_message_check CHECK (LENGTH(message) <= 40000) NOT VALID;

-- Table, column, constraint, and index comments
COMMENT ON TABLE general.chat_upload_chats IS 'Chats produced by an upload; the source of truth for which chats an upload gives access to.';
COMMENT ON COLUMN general.chat_upload_chats.upload_id IS 'Upload (FK to general.chat_uploads) that produced or updated the chat.';
COMMENT ON COLUMN general.chat_upload_chats.chat_id IS 'Chat archive (FK to general.chats) produced or updated by the upload.';
COMMENT ON COLUMN general.chat_upload_chats.created_at IS 'UTC timestamp when the upload was first linked to the chat.';
COMMENT ON CONSTRAINT chat_upload_chats_pkey ON general.chat_upload_chats IS 'One link per upload and chat.';
COMMENT ON CONSTRAINT chat_upload_chats_upload_id_fkey ON general.chat_upload_chats IS 'Removes the links when the upload is deleted.';
COMMENT ON CONSTRAINT chat_upload_chats_chat_id_fkey ON general.chat_upload_chats IS 'Rows are deleted with their chat.';
COMMENT ON INDEX general.chat_upload_chats_chat_id_idx IS 'Speeds up finding the uploads behind a chat.';
COMMENT ON CONSTRAINT processed_at_valid ON general.chat_uploads IS 'chat_id is only set on a processed upload; a processed upload with several chats has none.';
COMMENT ON COLUMN general.chat_uploads.chat_id IS 'Chat of an upload that produced exactly one; NULL otherwise, see general.chat_upload_chats.';
COMMENT ON COLUMN general.chat_uploads.chat_codes IS 'Sorted source codes of the conversations chosen at upload time; NULL imports every conversation of the file.';
COMMENT ON COLUMN general.chat_uploads.error_message IS 'User-safe reason of the last failed ingestion attempt; NULL when unknown.';
COMMENT ON CONSTRAINT chat_codes_valid ON general.chat_uploads IS 'Disallows an empty choice of conversations (use NULL for all).';
COMMENT ON CONSTRAINT error_message_valid ON general.chat_uploads IS 'Keeps the stored failure reason shorter than 1000 characters.';
COMMENT ON INDEX general.unique_chat_uploads IS 'Prevents duplicate active uploads of the same export bytes and conversation choice per user.';
COMMENT ON CONSTRAINT chat_messages_message_check ON general.chat_messages IS 'Caps a message at 40,000 characters, the longest text Slack keeps.';
