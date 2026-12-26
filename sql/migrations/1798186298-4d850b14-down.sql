-- Prev-file: 1798124962-86e2d39b-down.sql
-- Author: julien@polarsen.io
-- Description: Stop deleting what derives from a chat with it, and unlink questions from chats

SET LOCAL lock_timeout = '5s';

DROP INDEX IF EXISTS ai.message_group_chats_msg_id_idx;
DROP INDEX IF EXISTS general.chat_messages_chat_user_id_idx;
DROP INDEX IF EXISTS general.chat_messages_reply_to_id_idx;

ALTER TABLE general.user_questions
    DROP COLUMN IF EXISTS chat_id;

ALTER TABLE general.chat_users
    DROP CONSTRAINT IF EXISTS chat_users_chat_id_fkey,
    ADD CONSTRAINT chat_users_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES general.chats (id);

ALTER TABLE general.chat_messages
    DROP CONSTRAINT IF EXISTS chat_messages_chat_id_fkey,
    ADD CONSTRAINT chat_messages_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES general.chats (id);

ALTER TABLE general.chat_uploads
    DROP CONSTRAINT IF EXISTS chat_uploads_chat_id_fkey,
    ADD CONSTRAINT chat_uploads_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES general.chats (id);

ALTER TABLE general.user_chats
    DROP CONSTRAINT IF EXISTS user_chats_chat_id_fkey,
    ADD CONSTRAINT user_chats_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES general.chats (id);

ALTER TABLE ai.message_groups
    DROP CONSTRAINT IF EXISTS message_groups_chat_id_fkey,
    ADD CONSTRAINT message_groups_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES general.chats (id);

ALTER TABLE ai.message_group_chats
    DROP CONSTRAINT IF EXISTS message_group_chats_chat_id_fkey,
    ADD CONSTRAINT message_group_chats_chat_id_fkey FOREIGN KEY (chat_id) REFERENCES general.chats (id);

ALTER TABLE ai.mistral_group_embeddings
    DROP CONSTRAINT IF EXISTS mistral_group_embeddings_group_id_fkey,
    ADD CONSTRAINT mistral_group_embeddings_group_id_fkey FOREIGN KEY (group_id) REFERENCES ai.message_groups (id);
