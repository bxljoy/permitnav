-- Langfuse's records removed by rule (docs/DESIGN.md, "How long Langfuse keeps its
-- records"; permitnav.retention).

-- 1. The records that are never deleted. A list of its own, written to deliberately: it
-- is not "whatever is in judge_shadow", because that table is emptied when its review is
-- over (`permitnav shadow clear`) and would then say that nothing is kept. Filled here,
-- once, with the shadow-judge comparison's records as they stand. Nothing is deleted at
-- Langfuse unless this list is the very one the site says it keeps (LANGFUSE_KEPT: how
-- many, and a digest of their ids), so a database that holds another list, or none, or
-- only part of it, deletes nothing.
CREATE TABLE trace_kept (
  trace_id  text        PRIMARY KEY,
  why       text        NOT NULL,
  kept_at   timestamptz NOT NULL DEFAULT now()
);

INSERT INTO trace_kept (trace_id, why)
SELECT trace_id, 'the shadow-judge comparison (judge_shadow), as it stood at migration 017'
FROM judge_shadow
ON CONFLICT DO NOTHING;

-- 2. Records to delete because what they belonged to was deleted. A record at Langfuse
-- holds no text and no account, but a stored answer names its record (`message.trace_id`),
-- and every question of a stored conversation carries a label made from the conversation's
-- id, so while the conversation exists the two can be put together.
CREATE TABLE trace_removal (
  trace_id      text        PRIMARY KEY,
  requested_at  timestamptz NOT NULL DEFAULT now()
);

-- 3. The records of a stored conversation's questions, whatever came of them (declined,
-- failed, not saved: then no stored answer names the record): noted when the question is
-- asked, so that they can be found when the conversation is deleted. Rows are dropped
-- once their record is too old to exist (permitnav.retention.sweep).
CREATE TABLE conversation_trace (
  trace_id         text        PRIMARY KEY,
  conversation_id  uuid        NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX conversation_trace_conversation ON conversation_trace (conversation_id);

-- Done with triggers, so that no DELETE of an answer or a conversation, by whatever path
-- (one conversation, all of them, the account, an unfinished deletion completed later, the
-- list of deletions applied after a restore), can leave the record out: the trace ids are
-- put on the list in the same transaction. (TRUNCATE fires no row trigger; nothing in the
-- code truncates these tables.)
CREATE FUNCTION queue_trace_removal() RETURNS trigger LANGUAGE plpgsql
  SET search_path = public, pg_temp AS $$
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

CREATE FUNCTION queue_conversation_traces() RETURNS trigger LANGUAGE plpgsql
  SET search_path = public, pg_temp AS $$
BEGIN
  INSERT INTO trace_removal (trace_id)
    SELECT trace_id FROM conversation_trace WHERE conversation_id = OLD.id
    ON CONFLICT DO NOTHING;
  DELETE FROM conversation_trace WHERE conversation_id = OLD.id;
  RETURN OLD;
END
$$;

CREATE TRIGGER conversation_trace_removal
  BEFORE DELETE ON conversation
  FOR EACH ROW EXECUTE FUNCTION queue_conversation_traces();
