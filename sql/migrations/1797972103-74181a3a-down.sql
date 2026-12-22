-- Prev-file: 
-- Author: julien@polarsen.io
-- Description: Revert owner-scoped archive constraints back to pre-migration baseline

SET LOCAL lock_timeout = '5s';

-- Restore pre-CYCLE general.message_replies_view
CREATE OR REPLACE VIEW general.message_replies_view AS
(
WITH RECURSIVE chat_thread AS (
    SELECT cm.id,
           cm.reply_to_id,
           0 AS depth
    FROM general.chat_messages cm
    WHERE cm.reply_to_id IS NULL
    UNION ALL
    SELECT cm.id,
           cm.reply_to_id,
           ct.depth + 1 AS depth
    FROM general.chat_messages cm
             JOIN chat_thread ct ON cm.reply_to_id = ct.id)
SELECT id,
       reply_to_id,
       depth
FROM chat_thread
ORDER BY COALESCE(reply_to_id, id), depth
);
COMMENT ON VIEW general.message_replies_view IS 'View to get all messages in the threads, with depth.';

-- Revert general.user_chats
ALTER TABLE general.user_chats
    DROP CONSTRAINT IF EXISTS user_chats_user_same_chat_fkey;
COMMENT ON COLUMN general.user_chats.chat_user_id IS NULL;
ALTER TABLE general.user_chats
    ALTER COLUMN chat_user_id SET NOT NULL;

-- Revert ai.message_group_chats & ai.message_groups
ALTER TABLE ai.message_group_chats
    DROP CONSTRAINT IF EXISTS message_group_chats_group_same_chat_fkey,
    DROP CONSTRAINT IF EXISTS message_group_chats_msg_same_chat_fkey;

ALTER TABLE ai.message_groups
    DROP CONSTRAINT IF EXISTS unique_message_group_id_chat_idx,
    DROP CONSTRAINT IF EXISTS unique_message_group_idx,
    ADD CONSTRAINT unique_message_group_idx UNIQUE (group_method_id, internal_code);

-- Revert general.chat_messages
ALTER TABLE general.chat_messages
    DROP CONSTRAINT IF EXISTS chat_messages_user_same_chat_fkey,
    DROP CONSTRAINT IF EXISTS chat_messages_reply_same_chat_fkey,
    DROP CONSTRAINT IF EXISTS chat_messages_no_self_reply,
    DROP CONSTRAINT IF EXISTS unique_message_idx,
    ADD CONSTRAINT unique_message_idx UNIQUE (chat_user_id, internal_code),
    ADD CONSTRAINT chat_messages_reply_to_id_fkey FOREIGN KEY (reply_to_id) REFERENCES general.chat_messages (id),
    DROP COLUMN IF EXISTS reply_to_internal_code;

-- Revert general.chat_users
ALTER TABLE general.chat_users
    DROP CONSTRAINT IF EXISTS unique_chat_user_id_chat_idx;

DROP INDEX IF EXISTS general.unique_chat_user_idx;
CREATE UNIQUE INDEX unique_chat_user_idx
    ON general.chat_users (chat_source_id, internal_code);

ALTER TABLE general.chat_users
    ADD CONSTRAINT chat_users_internal_code_key UNIQUE (internal_code);

-- Revert general.chat_uploads
DROP INDEX IF EXISTS general.unique_chat_uploads;
ALTER TABLE general.chat_uploads
    DROP COLUMN IF EXISTS superseded,
    ADD CONSTRAINT unique_chat_uploads UNIQUE (md5, user_id);

-- Revert general.chats
DROP INDEX IF EXISTS general.unique_chat_idx;
CREATE UNIQUE INDEX unique_chat_idx
    ON general.chats (internal_code);

ALTER TABLE general.chats
    DROP COLUMN IF EXISTS quarantined,
    DROP COLUMN IF EXISTS chat_type_id;
