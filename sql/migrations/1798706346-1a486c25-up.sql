-- Prev-file: 1798186298-4d850b14-up.sql
-- Author: julien@polarsen.io
-- Description: Let an account sort its messages with its own agent, through tokens with an index scope

SET LOCAL lock_timeout = '5s';

ALTER TABLE general.users
    ADD COLUMN IF NOT EXISTS sorter TEXT NOT NULL DEFAULT 'polarsen',
    DROP CONSTRAINT IF EXISTS users_sorter_valid,
    ADD CONSTRAINT users_sorter_valid CHECK (sorter IN ('polarsen', 'agent'));

ALTER TABLE general.user_tokens
    DROP CONSTRAINT IF EXISTS user_tokens_scopes_valid,
    ADD CONSTRAINT user_tokens_scopes_valid CHECK (
        CARDINALITY(scopes) > 0
        AND scopes <@ ARRAY ['read', 'ask', 'upload', 'keys', 'tokens', 'index']::TEXT[]
    );

COMMENT ON COLUMN general.users.sorter IS 'Who sorts the messages of this account into discussions: polarsen (the worker) or agent (the owner''s own, through /v1).';
COMMENT ON CONSTRAINT users_sorter_valid ON general.users IS 'Restricts the sorter to the supported values.';
COMMENT ON COLUMN general.user_tokens.scopes IS 'Allowed capability scopes (subset of read, ask, upload, keys, tokens, index).';
COMMENT ON CONSTRAINT user_tokens_scopes_valid ON general.user_tokens IS 'Requires at least one valid capability scope from the supported set.';
