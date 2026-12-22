-- Prev-file: 1797972103-74181a3a-down.sql
-- Author: julien@polarsen.io
-- Description: Drop general.user_tokens

SET LOCAL lock_timeout = '5s';

DROP TABLE IF EXISTS general.user_tokens;
