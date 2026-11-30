-- Readings of stored conversations by the operator (docs/DESIGN.md, "Who may read a
-- conversation, and the record of it"). The table is migration 012's; from here on the one
-- tool that shows a conversation's text writes a row first, with why.

ALTER TABLE content_access
  -- One of the purposes the tool accepts (permitnav.review). NULL: a reading from before
  -- the tool, when nothing asked for one.
  ADD COLUMN purpose text,
  -- The conversation read, or the one the answer read is in. Like `message_id`, no foreign
  -- key: the record of a reading outlives what was read.
  ADD COLUMN conversation_id uuid,
  -- Whose it was: the account's id at the time, so that the person's own copy of their
  -- data can list the readings even after the conversation read is deleted. No foreign
  -- key either: after the account is deleted this is an id that names nobody.
  ADD COLUMN user_id uuid,
  -- A whole conversation can be read, or an account's list of conversations looked up, or
  -- a copy of an account made for the person: then no one answer is named.
  ALTER COLUMN message_id DROP NOT NULL,
  ADD CONSTRAINT content_access_names_what
    CHECK (message_id IS NOT NULL OR conversation_id IS NOT NULL OR user_id IS NOT NULL);
CREATE INDEX ON content_access (conversation_id);
CREATE INDEX ON content_access (user_id);

-- The readings made before this (by a one-off script, of flagged answers): their
-- conversation and account, where the answer still exists.
UPDATE content_access a SET conversation_id = m.conversation_id, user_id = c.user_id
  FROM message m JOIN conversation c ON c.id = m.conversation_id
  WHERE m.id = a.message_id AND a.conversation_id IS NULL;
