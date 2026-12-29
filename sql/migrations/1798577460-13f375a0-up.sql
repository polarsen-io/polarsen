-- Prev-file: 1798577400-57c8ad5b-up.sql
-- Author: julien@polarsen.io
-- Description: Link external chat accounts (Slack) to users through single-use codes

SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS general.user_identities
(
    user_id     BIGINT      NOT NULL REFERENCES general.users ON DELETE CASCADE,
    provider    TEXT        NOT NULL,
    external_id TEXT        NOT NULL,
    workspace_name TEXT,
    account_name   TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT user_identities_pkey PRIMARY KEY (provider, external_id),
    CONSTRAINT user_identities_provider_valid CHECK ( length(provider) BETWEEN 1 AND 99 ),
    CONSTRAINT user_identities_external_id_valid CHECK ( length(external_id) BETWEEN 1 AND 199 ),
    CONSTRAINT user_identities_workspace_name_valid CHECK ( length(workspace_name) < 200 ),
    CONSTRAINT user_identities_account_name_valid CHECK ( length(account_name) < 200 )
);

CREATE INDEX IF NOT EXISTS user_identities_user_id_idx ON general.user_identities (user_id);

COMMENT ON TABLE general.user_identities IS 'External chat accounts allowed to act as a user; a row is only ever created by that user confirming a link code.';
COMMENT ON COLUMN general.user_identities.user_id IS 'Polarsen user the external account acts as.';
COMMENT ON COLUMN general.user_identities.provider IS 'Platform of the external account, e.g. slack.';
COMMENT ON COLUMN general.user_identities.external_id IS 'Account identifier on the platform; for Slack, team_id:user_id.';
COMMENT ON COLUMN general.user_identities.workspace_name IS 'Workspace name known when the link was made, shown when the user lists their links; NULL if unknown.';
COMMENT ON COLUMN general.user_identities.account_name IS 'Account name known when the link was made, shown when the user lists their links; NULL if unknown.';
COMMENT ON COLUMN general.user_identities.created_at IS 'UTC timestamp when the user confirmed the link.';
COMMENT ON CONSTRAINT user_identities_pkey ON general.user_identities IS 'An external account is linked to at most one user.';
COMMENT ON CONSTRAINT user_identities_provider_valid ON general.user_identities IS 'Provider name is between 1 and 99 characters.';
COMMENT ON CONSTRAINT user_identities_external_id_valid ON general.user_identities IS 'External identifier is between 1 and 199 characters.';
COMMENT ON CONSTRAINT user_identities_workspace_name_valid ON general.user_identities IS 'Workspace name is shorter than 200 characters.';
COMMENT ON CONSTRAINT user_identities_account_name_valid ON general.user_identities IS 'Account name is shorter than 200 characters.';
COMMENT ON INDEX general.user_identities_user_id_idx IS 'Lists and cascades the external accounts of one user.';

CREATE TABLE IF NOT EXISTS general.identity_link_codes
(
    provider       TEXT        NOT NULL,
    external_id    TEXT        NOT NULL,
    code_prefix    TEXT        NOT NULL,
    code_hash      TEXT        NOT NULL,
    workspace_name TEXT,
    account_name   TEXT,
    attempts       INT         NOT NULL DEFAULT 0,
    expires_at     TIMESTAMPTZ NOT NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT identity_link_codes_pkey PRIMARY KEY (provider, external_id),
    CONSTRAINT identity_link_codes_provider_valid CHECK ( length(provider) BETWEEN 1 AND 99 ),
    CONSTRAINT identity_link_codes_external_id_valid CHECK ( length(external_id) BETWEEN 1 AND 199 ),
    CONSTRAINT identity_link_codes_code_prefix_valid CHECK ( length(code_prefix) BETWEEN 1 AND 19 ),
    CONSTRAINT identity_link_codes_code_hash_valid CHECK ( length(code_hash) = 64 ),
    CONSTRAINT identity_link_codes_workspace_name_valid CHECK ( length(workspace_name) < 200 ),
    CONSTRAINT identity_link_codes_account_name_valid CHECK ( length(account_name) < 200 ),
    CONSTRAINT identity_link_codes_attempts_valid CHECK ( attempts >= 0 )
);

CREATE INDEX IF NOT EXISTS identity_link_codes_code_prefix_idx ON general.identity_link_codes (code_prefix);

COMMENT ON TABLE general.identity_link_codes IS 'Pending single-use codes an external chat account shows its owner to link it to a Polarsen user; deleted once used.';
COMMENT ON COLUMN general.identity_link_codes.provider IS 'Platform of the external account waiting to be linked, e.g. slack.';
COMMENT ON COLUMN general.identity_link_codes.external_id IS 'Account identifier on the platform; for Slack, team_id:user_id.';
COMMENT ON COLUMN general.identity_link_codes.code_prefix IS 'Non-secret first characters of the code, used to find the row and count wrong guesses.';
COMMENT ON COLUMN general.identity_link_codes.code_hash IS 'Hex SHA-256 of the full code; the code itself is never stored.';
COMMENT ON COLUMN general.identity_link_codes.workspace_name IS 'Workspace name shown to the user before they confirm the link; NULL if unknown.';
COMMENT ON COLUMN general.identity_link_codes.account_name IS 'Account name shown to the user before they confirm the link; NULL if unknown.';
COMMENT ON COLUMN general.identity_link_codes.attempts IS 'Number of wrong codes tried against this prefix; the code is refused once the cap is reached.';
COMMENT ON COLUMN general.identity_link_codes.expires_at IS 'UTC timestamp after which the code is refused.';
COMMENT ON COLUMN general.identity_link_codes.created_at IS 'UTC timestamp when the code was issued.';
COMMENT ON CONSTRAINT identity_link_codes_pkey ON general.identity_link_codes IS 'One pending code per external account; a new code replaces the previous one.';
COMMENT ON CONSTRAINT identity_link_codes_provider_valid ON general.identity_link_codes IS 'Provider name is between 1 and 99 characters.';
COMMENT ON CONSTRAINT identity_link_codes_external_id_valid ON general.identity_link_codes IS 'External identifier is between 1 and 199 characters.';
COMMENT ON CONSTRAINT identity_link_codes_code_prefix_valid ON general.identity_link_codes IS 'Code prefix is between 1 and 19 characters.';
COMMENT ON CONSTRAINT identity_link_codes_code_hash_valid ON general.identity_link_codes IS 'Code hash is a 64 character hex SHA-256 digest.';
COMMENT ON CONSTRAINT identity_link_codes_workspace_name_valid ON general.identity_link_codes IS 'Workspace name is shorter than 200 characters.';
COMMENT ON CONSTRAINT identity_link_codes_account_name_valid ON general.identity_link_codes IS 'Account name is shorter than 200 characters.';
COMMENT ON CONSTRAINT identity_link_codes_attempts_valid ON general.identity_link_codes IS 'Attempt counter never goes below zero.';
COMMENT ON INDEX general.identity_link_codes_code_prefix_idx IS 'Finds the pending codes sharing a prefix when one is submitted.';
