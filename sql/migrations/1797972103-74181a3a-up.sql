-- Prev-file: 
-- Author: julien@polarsen.io
-- Description: Scope chats, participants, messages, replies, and discussion groups per owner archive

SET LOCAL lock_timeout = '5s';

-- 1. Archive identity = (created_by, chat_type_id, internal_code) for active (non-quarantined) archives
ALTER TABLE general.chats
    ADD COLUMN IF NOT EXISTS chat_type_id INT     NOT NULL DEFAULT 0 REFERENCES general.chat_types,
    ADD COLUMN IF NOT EXISTS quarantined  BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE general.chat_uploads
    ADD COLUMN IF NOT EXISTS superseded BOOLEAN NOT NULL DEFAULT FALSE;

-- Quarantine legacy chats linked to multiple distinct uploaders before archive isolation
UPDATE general.chats c
SET quarantined = TRUE,
    meta = COALESCE(c.meta, '{}'::jsonb) || jsonb_build_object(
        'quarantine_reason', 'legacy_multi_uploader'
    )
WHERE EXISTS (
    SELECT 1
    FROM general.chat_uploads cu
    WHERE cu.chat_id = c.id
    GROUP BY cu.chat_id
    HAVING COUNT(DISTINCT cu.user_id) > 1
);

-- Supersede uploads tied to quarantined chats so owners can re-upload clean exports without HTTP 409
UPDATE general.chat_uploads cu
SET superseded = TRUE
FROM general.chats c
WHERE cu.chat_id = c.id
  AND c.quarantined;

DROP INDEX IF EXISTS general.unique_chat_idx;
CREATE UNIQUE INDEX unique_chat_idx
    ON general.chats (created_by, chat_type_id, internal_code)
    WHERE NOT quarantined;

ALTER TABLE general.chat_uploads
    DROP CONSTRAINT IF EXISTS unique_chat_uploads;
DROP INDEX IF EXISTS general.unique_chat_uploads;
CREATE UNIQUE INDEX unique_chat_uploads
    ON general.chat_uploads (md5, user_id)
    WHERE NOT superseded;

-- 2. Participant identity scoped per archive: (chat_id, chat_source_id, internal_code)
ALTER TABLE general.chat_users
    DROP CONSTRAINT IF EXISTS chat_users_internal_code_key;

DROP INDEX IF EXISTS general.unique_chat_user_idx;
CREATE UNIQUE INDEX unique_chat_user_idx
    ON general.chat_users (chat_id, chat_source_id, internal_code);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'general.chat_users'::regclass
          AND conname = 'unique_chat_user_id_chat_idx'
    ) THEN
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
ALTER TABLE general.chat_messages
    ADD COLUMN IF NOT EXISTS reply_to_internal_code TEXT CHECK ( LENGTH(reply_to_internal_code) < 100 );

-- Quarantine any legacy chat with conflicting message text under the same (chat_id, internal_code) before dedup
UPDATE general.chats c
SET quarantined = TRUE,
    meta = COALESCE(c.meta, '{}'::jsonb) || jsonb_build_object(
        'quarantine_reason', COALESCE(c.meta ->> 'quarantine_reason', 'legacy_duplicate_message_codes')
    )
WHERE EXISTS (
    SELECT 1
    FROM general.chat_messages cm
    WHERE cm.chat_id = c.id
    GROUP BY cm.chat_id, cm.internal_code
    HAVING COUNT(DISTINCT cm.message) > 1
);

UPDATE general.chat_uploads cu
SET superseded = TRUE
FROM general.chats c
WHERE cu.chat_id = c.id
  AND c.quarantined
  AND NOT cu.superseded;

-- Deduplicate any legacy rows sharing (chat_id, internal_code) across distinct senders
WITH dupes AS (
    SELECT id,
           MIN(id) OVER (PARTITION BY chat_id, internal_code) AS keep_id
    FROM general.chat_messages
),
losers AS (
    SELECT id, keep_id FROM dupes WHERE id <> keep_id
)
UPDATE general.chat_messages m
SET reply_to_id = l.keep_id
FROM losers l
WHERE m.reply_to_id = l.id;

-- Keep at most one (group_id, canonical msg_id) link before remapping losers (handles N-way duplicates)
WITH dupes AS (
    SELECT id,
           MIN(id) OVER (PARTITION BY chat_id, internal_code) AS keep_id
    FROM general.chat_messages
),
ranked AS (
    SELECT mgc.id,
           ROW_NUMBER() OVER (
               PARTITION BY mgc.group_id, COALESCE(d.keep_id, mgc.msg_id)
               ORDER BY (mgc.msg_id = COALESCE(d.keep_id, mgc.msg_id)) DESC, mgc.id
           ) AS rn
    FROM ai.message_group_chats mgc
    LEFT JOIN dupes d ON d.id = mgc.msg_id
)
DELETE FROM ai.message_group_chats mgc
USING ranked r
WHERE mgc.id = r.id
  AND r.rn > 1;

WITH dupes AS (
    SELECT id,
           MIN(id) OVER (PARTITION BY chat_id, internal_code) AS keep_id
    FROM general.chat_messages
),
losers AS (
    SELECT id, keep_id FROM dupes WHERE id <> keep_id
)
UPDATE ai.message_group_chats mgc
SET msg_id = l.keep_id
FROM losers l
WHERE mgc.msg_id = l.id;

WITH dupes AS (
    SELECT id,
           MIN(id) OVER (PARTITION BY chat_id, internal_code) AS keep_id
    FROM general.chat_messages
)
DELETE FROM general.chat_messages m
USING dupes d
WHERE m.id = d.id AND d.id <> d.keep_id;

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
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'general.chat_messages'::regclass
          AND conname = 'unique_chat_group_idx'
    ) THEN
        ALTER TABLE general.chat_messages
            ADD CONSTRAINT unique_chat_group_idx UNIQUE (id, chat_id);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'general.chat_messages'::regclass
          AND conname = 'chat_messages_reply_same_chat_fkey'
    ) THEN
        ALTER TABLE general.chat_messages
            ADD CONSTRAINT chat_messages_reply_same_chat_fkey
                FOREIGN KEY (reply_to_id, chat_id)
                REFERENCES general.chat_messages (id, chat_id);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'general.chat_messages'::regclass
          AND conname = 'chat_messages_user_same_chat_fkey'
    ) THEN
        ALTER TABLE general.chat_messages
            ADD CONSTRAINT chat_messages_user_same_chat_fkey
                FOREIGN KEY (chat_user_id, chat_id)
                REFERENCES general.chat_users (id, chat_id);
    END IF;
END $$;

-- 4. Scope ai.message_groups and ai.message_group_chats strictly within one archive
ALTER TABLE ai.message_groups
    DROP CONSTRAINT IF EXISTS unique_message_group_idx,
    ADD CONSTRAINT unique_message_group_idx UNIQUE (chat_id, group_method_id, internal_code);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'ai.message_groups'::regclass
          AND conname = 'unique_message_group_id_chat_idx'
    ) THEN
        ALTER TABLE ai.message_groups
            ADD CONSTRAINT unique_message_group_id_chat_idx UNIQUE (id, chat_id);
    END IF;
END $$;

DELETE FROM ai.message_group_chats mgc
WHERE NOT EXISTS (
    SELECT 1 FROM ai.message_groups mg
    WHERE mg.id = mgc.group_id AND mg.chat_id = mgc.chat_id
)
   OR NOT EXISTS (
    SELECT 1 FROM general.chat_messages cm
    WHERE cm.id = mgc.msg_id AND cm.chat_id = mgc.chat_id
);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'ai.message_group_chats'::regclass
          AND conname = 'message_group_chats_group_same_chat_fkey'
    ) THEN
        ALTER TABLE ai.message_group_chats
            ADD CONSTRAINT message_group_chats_group_same_chat_fkey
                FOREIGN KEY (group_id, chat_id)
                REFERENCES ai.message_groups (id, chat_id);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'ai.message_group_chats'::regclass
          AND conname = 'message_group_chats_msg_same_chat_fkey'
    ) THEN
        ALTER TABLE ai.message_group_chats
            ADD CONSTRAINT message_group_chats_msg_same_chat_fkey
                FOREIGN KEY (msg_id, chat_id)
                REFERENCES general.chat_messages (id, chat_id);
    END IF;
END $$;

-- 5. Allow lurker owners and prevent cross-archive participant links in general.user_chats
ALTER TABLE general.user_chats
    ALTER COLUMN chat_user_id DROP NOT NULL;

UPDATE general.user_chats uc
SET chat_user_id = NULL
FROM general.chat_users cu
WHERE uc.chat_user_id = cu.id
  AND cu.chat_id <> uc.chat_id;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'general.user_chats'::regclass
          AND conname = 'user_chats_user_same_chat_fkey'
    ) THEN
        ALTER TABLE general.user_chats
            ADD CONSTRAINT user_chats_user_same_chat_fkey
                FOREIGN KEY (chat_user_id, chat_id)
                REFERENCES general.chat_users (id, chat_id);
    END IF;
END $$;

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
             JOIN chat_thread ct ON cm.reply_to_id = ct.id
) CYCLE id SET is_cycle USING path
SELECT id,
       reply_to_id,
       depth
FROM chat_thread
WHERE NOT is_cycle
ORDER BY COALESCE(reply_to_id, id), depth
);

-- Table, column, index, view, and constraint comments
COMMENT ON VIEW general.message_replies_view IS 'View to get all messages in the threads, with depth.';
COMMENT ON COLUMN general.chats.chat_type_id IS 'Chat source platform (FK to general.chat_types) scoping archive identity.';
COMMENT ON COLUMN general.chats.quarantined IS 'TRUE for legacy ambiguous multi-uploader archives hidden from access, workers, and re-imports.';
COMMENT ON INDEX general.unique_chat_idx IS 'Unique active archive per owner, source platform, and external peer ID.';
COMMENT ON COLUMN general.chat_uploads.superseded IS 'TRUE for uploads tied to a quarantined archive so identical bytes can be re-uploaded cleanly.';
COMMENT ON INDEX general.unique_chat_uploads IS 'Prevents duplicate active uploads of the same export bytes per user.';
COMMENT ON INDEX general.unique_chat_user_idx IS 'Unique participant per archive, source platform, and external user ID.';
COMMENT ON CONSTRAINT unique_chat_user_id_chat_idx ON general.chat_users IS 'Composite key enabling archive-scoped foreign keys from chat_messages and user_chats.';
COMMENT ON COLUMN general.chat_messages.reply_to_internal_code IS 'External parent message ID preserved for resolving out-of-order replies within the archive.';
COMMENT ON CONSTRAINT unique_message_idx ON general.chat_messages IS 'Unique external message ID within a single archive.';
COMMENT ON CONSTRAINT chat_messages_no_self_reply ON general.chat_messages IS 'Prevents self-reply cycles in recursive thread queries.';
COMMENT ON CONSTRAINT chat_messages_reply_same_chat_fkey ON general.chat_messages IS 'Restricts reply_to_id pointers to messages within the same archive.';
COMMENT ON CONSTRAINT chat_messages_user_same_chat_fkey ON general.chat_messages IS 'Restricts chat_user_id to participants belonging to the same archive.';
COMMENT ON CONSTRAINT unique_message_group_idx ON ai.message_groups IS 'Unique discussion group code per archive and grouping method.';
COMMENT ON CONSTRAINT unique_message_group_id_chat_idx ON ai.message_groups IS 'Composite key enabling archive-scoped foreign keys from ai.message_group_chats.';
COMMENT ON CONSTRAINT message_group_chats_group_same_chat_fkey ON ai.message_group_chats IS 'Restricts group links to discussion groups belonging to the same archive.';
COMMENT ON CONSTRAINT message_group_chats_msg_same_chat_fkey ON ai.message_group_chats IS 'Restricts group links to messages belonging to the same archive.';
COMMENT ON COLUMN general.user_chats.chat_user_id IS 'Owner participant row in this archive; NULL when the owner never posted.';
COMMENT ON CONSTRAINT user_chats_user_same_chat_fkey ON general.user_chats IS 'Restricts non-null chat_user_id links to participants in the same archive.';
