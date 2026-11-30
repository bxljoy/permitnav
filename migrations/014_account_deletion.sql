-- Deleting an account, and all of one's conversations (docs/DESIGN.md, "Deleting an
-- account, and a copy of one's data").

-- When a person last deleted all their conversations. An answer still being written then,
-- for a question asked before it, must not bring a conversation back: the first answer of
-- a new conversation is stored only if its question was asked after this moment.
ALTER TABLE app_user ADD COLUMN conversations_deleted_at timestamptz;

-- When the person asked for the account to be deleted, set (and committed) before the
-- sign-in service is asked to remove its account. Deleting is done in two places that
-- cannot be changed in one step: a row that still carries this mark is a deletion that
-- did not finish, which the service finishes by itself (permitnav.account). NULL: none.
ALTER TABLE app_user ADD COLUMN deletion_requested_at timestamptz;
CREATE INDEX ON app_user (deletion_requested_at) WHERE deletion_requested_at IS NOT NULL;

-- The key a person's daily counts are kept under is now made from their email address,
-- not from the sign-in service's id for them (which changes when an account is deleted
-- there and the person comes back). The old keys cannot be turned into the new ones, and
-- rows under them would be found by nothing: neither the limit nor the person's own copy
-- of their data. They go; a day's count starts again once, on the day this is applied.
DELETE FROM usage_day;
