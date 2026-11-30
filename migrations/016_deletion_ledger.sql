-- The list of deletions kept outside the database (docs/DESIGN.md, "A restore must not
-- bring back what was deleted"). `deletion_record` is inside the database it would have to
-- correct: a restore replaces it with the backup's copy. So each row is also written to a
-- place the database's backups do not reach (permitnav.ledger), and this says when.
-- NULL: not written there yet; the service's housekeeping writes it.
ALTER TABLE deletion_record ADD COLUMN ledgered_at timestamptz;
CREATE INDEX ON deletion_record (deleted_at) WHERE ledgered_at IS NULL;

-- Which objects of the list this database has already taken in (written by it, or applied
-- to it): the service reads only the others when it starts. A restore brings back the
-- backup's copy of this table, so exactly the objects written since that backup are read
-- again, which are the ones that hold what the backup does not know was deleted.
-- Dropped first, and never "IF NOT EXISTS": a restore with `pg_restore --clean` of a backup
-- from before this migration leaves a table the backup does not have. Kept, it would still
-- "know" every object, nothing would be read again, and everything deleted since the
-- backup would stay. Made anew and empty, every object of the list is read again.
DROP TABLE IF EXISTS ledger_object;
CREATE TABLE ledger_object (
  name        text        PRIMARY KEY,
  applied_at  timestamptz NOT NULL DEFAULT now()
);

-- Why an object counts as taken in without having been read whole: the operator looked at
-- an object that could not be read, or at the gap a missing one left, and decided
-- (`permitnav deletions accept`). NULL: written or applied in the ordinary way.
ALTER TABLE ledger_object ADD COLUMN note text;
