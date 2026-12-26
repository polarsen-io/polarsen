-- Prev-file: 1798124962-86e2d39b-up.sql
-- Author: julien@polarsen.io
-- Description: Delete everything derived from a chat with it, and link questions to their chat

SET LOCAL lock_timeout = '5s';

ALTER TABLE general.chat_users
    DROP CONSTRAINT IF EXISTS chat_users_chat_id_fkey,
    ADD CONSTRAINT chat_users_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES general.chats (id) ON DELETE CASCADE;

ALTER TABLE general.chat_messages
    DROP CONSTRAINT IF EXISTS chat_messages_chat_id_fkey,
    ADD CONSTRAINT chat_messages_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES general.chats (id) ON DELETE CASCADE;

ALTER TABLE general.chat_uploads
    DROP CONSTRAINT IF EXISTS chat_uploads_chat_id_fkey,
    ADD CONSTRAINT chat_uploads_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES general.chats (id) ON DELETE CASCADE;

ALTER TABLE general.user_chats
    DROP CONSTRAINT IF EXISTS user_chats_chat_id_fkey,
    ADD CONSTRAINT user_chats_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES general.chats (id) ON DELETE CASCADE;

ALTER TABLE ai.message_groups
    DROP CONSTRAINT IF EXISTS message_groups_chat_id_fkey,
    ADD CONSTRAINT message_groups_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES general.chats (id) ON DELETE CASCADE;

ALTER TABLE ai.message_group_chats
    DROP CONSTRAINT IF EXISTS message_group_chats_chat_id_fkey,
    ADD CONSTRAINT message_group_chats_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES general.chats (id) ON DELETE CASCADE;

ALTER TABLE ai.mistral_group_embeddings
    DROP CONSTRAINT IF EXISTS mistral_group_embeddings_group_id_fkey,
    ADD CONSTRAINT mistral_group_embeddings_group_id_fkey FOREIGN KEY (group_id) REFERENCES ai.message_groups (id) ON DELETE CASCADE;

ALTER TABLE general.user_questions
    ADD COLUMN IF NOT EXISTS chat_id BIGINT,
    DROP CONSTRAINT IF EXISTS user_questions_chat_id_fkey,
    ADD CONSTRAINT user_questions_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES general.chats (id) ON DELETE CASCADE;

-- Without these, deleting a chat scans a whole table for each of its messages or senders
CREATE INDEX IF NOT EXISTS chat_messages_reply_to_id_idx
    ON general.chat_messages (reply_to_id)
    WHERE reply_to_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS chat_messages_chat_user_id_idx
    ON general.chat_messages (chat_user_id);

CREATE INDEX IF NOT EXISTS message_group_chats_msg_id_idx
    ON ai.message_group_chats (msg_id);

COMMENT ON COLUMN general.user_questions.chat_id IS 'Chat the question is about (FK to general.chats); NULL for questions asked before it was recorded.';
COMMENT ON CONSTRAINT chat_users_chat_id_fkey ON general.chat_users IS 'Rows are deleted with their chat.';
COMMENT ON CONSTRAINT chat_messages_chat_id_fkey ON general.chat_messages IS 'Rows are deleted with their chat.';
COMMENT ON CONSTRAINT chat_uploads_chat_id_fkey ON general.chat_uploads IS 'Rows are deleted with their chat.';
COMMENT ON CONSTRAINT user_chats_chat_id_fkey ON general.user_chats IS 'Rows are deleted with their chat.';
COMMENT ON CONSTRAINT message_groups_chat_id_fkey ON ai.message_groups IS 'Rows are deleted with their chat.';
COMMENT ON CONSTRAINT message_group_chats_chat_id_fkey ON ai.message_group_chats IS 'Rows are deleted with their chat.';
COMMENT ON CONSTRAINT mistral_group_embeddings_group_id_fkey ON ai.mistral_group_embeddings IS 'Rows are deleted with their discussion.';
COMMENT ON CONSTRAINT user_questions_chat_id_fkey ON general.user_questions IS 'Questions are deleted with their chat.';
COMMENT ON INDEX general.chat_messages_reply_to_id_idx IS 'Finds the replies to a message when it is deleted.';
COMMENT ON INDEX general.chat_messages_chat_user_id_idx IS 'Finds the messages of a sender when it is deleted.';
COMMENT ON INDEX ai.message_group_chats_msg_id_idx IS 'Finds the discussions of a message when it is deleted.';
