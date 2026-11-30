-- Langfuse's records of deleted answers (docs/DESIGN.md, "How long Langfuse keeps its
-- records"). A record there holds no text and no account, but a stored answer names its
-- record (`message.trace_id`), so while the answer exists the two can be put together.
-- When an answer is deleted, for whatever reason and by whatever path (one conversation,
-- all of them, the account, the list of deletions applied after a restore), its record is
-- to be deleted at Langfuse too.
--
-- Done with a trigger, so that no way of deleting an answer, present or future, can leave
-- it out: every deleted answer's trace id is put on this list in the same transaction, and
-- the service removes the records at Langfuse and then takes the ids off (permitnav.retention).
CREATE TABLE trace_removal (
  trace_id      text        PRIMARY KEY,
  requested_at  timestamptz NOT NULL DEFAULT now()
);

CREATE FUNCTION queue_trace_removal() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF OLD.trace_id IS NOT NULL THEN
    INSERT INTO trace_removal (trace_id) VALUES (OLD.trace_id) ON CONFLICT DO NOTHING;
  END IF;
  RETURN OLD;
END
$$;

CREATE TRIGGER message_trace_removal
  BEFORE DELETE ON message
  FOR EACH ROW EXECUTE FUNCTION queue_trace_removal();
