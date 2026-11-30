-- The list of deletions kept outside the database (docs/DESIGN.md, "A restore must not
-- bring back what was deleted"). `deletion_record` is inside the database it would have to
-- correct: a restore replaces it with the backup's copy. So each row is also written to a
-- place the database's backups do not reach (permitnav.ledger), and this says when.
-- NULL: not written there yet; the service's housekeeping writes it.
ALTER TABLE deletion_record ADD COLUMN ledgered_at timestamptz;
CREATE INDEX ON deletion_record (deleted_at) WHERE ledgered_at IS NULL;

-- Which objects of the list this database has taken in (written by it, or applied to it),
-- each with its number in the list and when it was written: the service reads only the
-- others when it starts, and can tell whether it is level with the list, behind it (a
-- restore: the objects written since the backup are read again) or ahead of it (the list is
-- short of objects this database knows, or is being looked for in the wrong place).
--
-- Dropped first, and never "IF NOT EXISTS": a restore with `pg_restore --clean` of a backup
-- from before this migration leaves a table the backup does not have. Kept, it would still
-- "know" every object, nothing would be read again, and everything deleted since the
-- backup would stay. Made anew and empty, every object of the list is read again.
DROP TABLE IF EXISTS ledger_object;
CREATE TABLE ledger_object (
  name        text        PRIMARY KEY,
  seq         bigint      NOT NULL,
  written_at  timestamptz NOT NULL,
  applied_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON ledger_object (seq);

-- What a look at the list found wrong with it, kept until it is answered: an object that
-- cannot be read, objects that should be there and are not, a gap, another list in its
-- place, an end that is hours old.
-- While any is open, no account is served. A question is closed by the operator's decision
-- (`permitnav deletions accept`, kept here with its reason) or by a later look that finds
-- the thing itself put right; never by the evidence going away (the bucket removes old
-- objects by itself, and a question must not be answered by that).
DROP TABLE IF EXISTS ledger_question;
CREATE TABLE ledger_question (
  id          text        PRIMARY KEY,
  said        text        NOT NULL,
  first_seen  timestamptz NOT NULL DEFAULT now(),
  closed_at   timestamptz,
  note        text
);

-- Which list this database's deletions are on: a random id made when the list is first
-- written to, kept here and in the first line of every object. A place that holds some
-- other list (another deployment's, an older copy under another name) is then not taken
-- for this one. One row at most.
DROP TABLE IF EXISTS ledger_list;
CREATE TABLE ledger_list (
  single   boolean PRIMARY KEY DEFAULT true CHECK (single),
  list_id  text    NOT NULL
);

-- A question that is asked again after its answer has run out (the list's end, answered
-- for a moment) keeps what was answered before: the earlier decisions and their reasons.
ALTER TABLE ledger_question ADD COLUMN history text NOT NULL DEFAULT '';
