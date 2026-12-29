-- Prev-file: 1798577400-57c8ad5b-down.sql
-- Author: julien@polarsen.io
-- Description: Drop external chat account links and their link codes

SET LOCAL lock_timeout = '5s';

DROP TABLE IF EXISTS general.identity_link_codes;
DROP TABLE IF EXISTS general.user_identities;
