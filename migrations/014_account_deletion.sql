-- Deleting an account, and all of one's conversations (docs/DESIGN.md, "Deleting an
-- account, and a copy of one's data").

-- When a person last deleted all their conversations. An answer still being written then,
-- for a question asked before it, must not bring a conversation back: the first answer of
-- a new conversation is stored only if its question was asked after this moment.
ALTER TABLE app_user ADD COLUMN conversations_deleted_at timestamptz;

-- The key a person's daily counts are kept under is now made from their email address,
-- not from the sign-in service's id for them (which changes when an account is deleted
-- there and the person comes back). The old keys cannot be turned into the new ones, and
-- rows under them would be found by nothing: neither the limit nor the person's own copy
-- of their data. They go; a day's count starts again once, on the day this is applied.
DELETE FROM usage_day;
