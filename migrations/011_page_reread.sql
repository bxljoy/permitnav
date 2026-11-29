-- A stored web page read again with a corrected parser (corpus.reread): the correction is
-- logged as its own kind, never as "changed", which means the page itself changed.
ALTER TABLE change_log DROP CONSTRAINT change_log_kind_check;
ALTER TABLE change_log ADD CONSTRAINT change_log_kind_check
  CHECK (kind IN ('added', 'changed', 'removed', 'dates', 'reread'));

-- Small facts about the stored corpus as a whole. 'page_reading': which reading of web pages
-- (parsing.webpage.READING) the stored page sections were made with.
CREATE TABLE corpus_state (
  key         text        PRIMARY KEY,
  value       text        NOT NULL,
  updated_at  timestamptz NOT NULL DEFAULT now()
);
