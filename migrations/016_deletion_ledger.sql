-- The list of deletions kept outside the database (docs/DESIGN.md, "A restore must not
-- bring back what was deleted"). `deletion_record` is inside the database it would have to
-- correct: a restore replaces it with the backup's copy. So each row is also written to a
-- place the database's backups do not reach (permitnav.ledger), and this says when.
-- NULL: not written there yet; the service's housekeeping writes it.
ALTER TABLE deletion_record ADD COLUMN ledgered_at timestamptz;
CREATE INDEX ON deletion_record (deleted_at) WHERE ledgered_at IS NULL;
