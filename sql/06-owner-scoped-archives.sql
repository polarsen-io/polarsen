-- Description: Scope chats, participants, messages, replies, and groups per owner archive

BEGIN;

-- 1. Archive identity = (created_by, chat_type_id, internal_code)
ALTER TABLE general.chats
    ADD COLUMN IF NOT EXISTS chat_type_id INT NOT NULL DEFAULT 0 REFERENCES general.chat_types;

DROP INDEX IF EXISTS general.unique_chat_idx;
CREATE UNIQUE INDEX unique_chat_idx
    ON general.chats (created_by, chat_type_id, internal_code);

-- 2. Participant identity scoped per archive: (chat_id, chat_source_id, internal_code)
ALTER TABLE general.chat_users
    DROP CONSTRAINT IF EXISTS chat_users_internal_code_key;

DROP INDEX IF EXISTS general.unique_chat_user_idx;
CREATE UNIQUE INDEX unique_chat_user_idx
    ON general.chat_users (chat_id, chat_source_id, internal_code);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'unique_chat_user_id_chat_idx') THEN
        ALTER TABLE general.chat_users
            ADD CONSTRAINT unique_chat_user_id_chat_idx UNIQUE (id, chat_id);
    END IF;
END $$;

-- Backfill archive-local chat_users rows for legacy messages referencing another chat's sender
INSERT INTO general.chat_users (username, internal_code, chat_id, chat_source_id)
SELECT DISTINCT cu.username, cu.internal_code, cm.chat_id, cu.chat_source_id
FROM general.chat_messages cm
JOIN general.chat_users cu ON cu.id = cm.chat_user_id
WHERE cu.chat_id <> cm.chat_id
ON CONFLICT (chat_id, chat_source_id, internal_code) DO NOTHING;

UPDATE general.chat_messages cm
SET chat_user_id = local_cu.id
FROM general.chat_users old_cu
JOIN general.chat_users local_cu
    ON local_cu.chat_source_id = old_cu.chat_source_id
   AND local_cu.internal_code = old_cu.internal_code
WHERE cm.chat_user_id = old_cu.id
  AND old_cu.chat_id <> cm.chat_id
  AND local_cu.chat_id = cm.chat_id;

-- 3. Messages & replies strictly scoped to their archive (chat_id)
UPDATE general.chat_messages
SET reply_to_id = NULL
WHERE reply_to_id = id;

UPDATE general.chat_messages child
SET reply_to_id = NULL
FROM general.chat_messages parent
WHERE child.reply_to_id = parent.id
  AND child.chat_id <> parent.chat_id;

ALTER TABLE general.chat_messages
    DROP CONSTRAINT IF EXISTS unique_message_idx,
    ADD CONSTRAINT unique_message_idx UNIQUE (chat_id, internal_code),
    DROP CONSTRAINT IF EXISTS chat_messages_reply_to_id_fkey,
    DROP CONSTRAINT IF EXISTS chat_messages_no_self_reply,
    ADD CONSTRAINT chat_messages_no_self_reply CHECK (reply_to_id IS NULL OR reply_to_id <> id);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chat_messages_reply_same_chat_fkey') THEN
        ALTER TABLE general.chat_messages
            ADD CONSTRAINT chat_messages_reply_same_chat_fkey
                FOREIGN KEY (reply_to_id, chat_id)
                REFERENCES general.chat_messages (id, chat_id);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'chat_messages_user_same_chat_fkey') THEN
        ALTER TABLE general.chat_messages
            ADD CONSTRAINT chat_messages_user_same_chat_fkey
                FOREIGN KEY (chat_user_id, chat_id)
                REFERENCES general.chat_users (id, chat_id);
    END IF;
END $$;

-- 4. Allow lurker owners (users who never posted in an archive they uploaded)
ALTER TABLE general.user_chats
    ALTER COLUMN chat_user_id DROP NOT NULL;

UPDATE general.user_chats uc
SET chat_user_id = NULL
FROM general.chat_users cu
WHERE uc.chat_user_id = cu.id
  AND cu.chat_id <> uc.chat_id;

COMMENT ON COLUMN general.chats.chat_type_id IS 'Chat source platform (FK to general.chat_types) scoping archive identity.';
COMMENT ON INDEX general.unique_chat_idx IS 'Unique archive per owner, source platform, and external peer ID.';
COMMENT ON INDEX general.unique_chat_user_idx IS 'Unique participant per archive, source platform, and external user ID.';
COMMENT ON CONSTRAINT unique_chat_user_id_chat_idx ON general.chat_users IS 'Composite key enabling archive-scoped foreign keys from chat_messages.';
COMMENT ON CONSTRAINT unique_message_idx ON general.chat_messages IS 'Unique external message ID within a single archive.';
COMMENT ON CONSTRAINT chat_messages_no_self_reply ON general.chat_messages IS 'Prevents self-reply cycles in recursive thread queries.';
COMMENT ON CONSTRAINT chat_messages_reply_same_chat_fkey ON general.chat_messages IS 'Restricts reply_to_id pointers to messages within the same archive.';
COMMENT ON CONSTRAINT chat_messages_user_same_chat_fkey ON general.chat_messages IS 'Restricts chat_user_id to participants belonging to the same archive.';
COMMENT ON CONSTRAINT unique_message_group_idx ON ai.message_groups IS 'Unique discussion group code per archive and grouping method.';
COMMENT ON COLUMN general.user_chats.chat_user_id IS 'Owner participant row in this archive; NULL when the owner never posted.';

COMMIT;
