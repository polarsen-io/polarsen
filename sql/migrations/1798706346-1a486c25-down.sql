-- Prev-file: 1798186298-4d850b14-down.sql
-- Author: julien@polarsen.io
-- Description: Drop the account's sorter and the index scope; tokens holding only that scope are deleted for good

SET LOCAL lock_timeout = '5s';

-- Without this column, Polarsen sorts every account's messages with an AI
LOCK TABLE general.users IN ACCESS EXCLUSIVE MODE;
DO
$$
    BEGIN
        IF EXISTS (SELECT FROM general.users WHERE sorter = 'agent') THEN
            RAISE EXCEPTION 'Some accounts sort their messages with their own agent'
                USING HINT = 'Agree with their owners, set general.users.sorter to polarsen, then run this again.';
        END IF;
    END
$$;

DELETE FROM general.user_tokens WHERE scopes <@ ARRAY ['index']::TEXT[];
UPDATE general.user_tokens SET scopes = ARRAY_REMOVE(scopes, 'index') WHERE 'index' = ANY (scopes);

ALTER TABLE general.user_tokens
    DROP CONSTRAINT IF EXISTS user_tokens_scopes_valid,
    ADD CONSTRAINT user_tokens_scopes_valid CHECK (
        CARDINALITY(scopes) > 0
        AND scopes <@ ARRAY ['read', 'ask', 'upload', 'keys', 'tokens']::TEXT[]
    );
COMMENT ON COLUMN general.user_tokens.scopes IS 'Allowed capability scopes (subset of read, ask, upload, keys, tokens).';
COMMENT ON CONSTRAINT user_tokens_scopes_valid ON general.user_tokens IS 'Requires at least one valid capability scope from the supported set.';

ALTER TABLE general.users
    DROP CONSTRAINT IF EXISTS users_sorter_valid,
    DROP COLUMN IF EXISTS sorter;
