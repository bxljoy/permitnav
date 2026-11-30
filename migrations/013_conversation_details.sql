-- What an answer's page shows that migration 012 had no place for (docs/DESIGN.md,
-- "Step 4, the conversation store"). All of it belongs to a conversation and goes with it.

ALTER TABLE message
  -- On a question: the date the person asked about, when they chose one ("Rules as of").
  -- NULL: they did not, and the answer's `as_of` is the day it was asked.
  ADD COLUMN asked_as_of date,
  -- On an answer: what the person has said about their situation, as the question was
  -- understood (shown under the answer so they can correct it). NULL: nothing was made of it.
  ADD COLUMN situation jsonb,
  -- On an answer: the person's own click under it, helpful or not. NULL: no click.
  ADD COLUMN rated boolean,
  ADD CONSTRAINT message_question_has_neither
    CHECK (role = 'assistant' OR (situation IS NULL AND rated IS NULL)),
  ADD CONSTRAINT message_answer_has_no_asked_date
    CHECK (role = 'user' OR asked_as_of IS NULL);
