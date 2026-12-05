-- A numbered point of a law section as a chunk of its own (kind 'point'), beside the chunk of
-- the whole section. A section such as 7 kap. 3 § utlänningslagen lists unrelated grounds in
-- one sentence (work without a permit, a job that ended, espionage, terrorism), and as one
-- chunk it matches a question about any one of them weakly. A point is only a way to find
-- its section: the answer model is given the section's own text, and citations name the
-- section. Retrieval ignores points unless asked to (RetrievalConfig.points).

ALTER TABLE chunk DROP CONSTRAINT IF EXISTS chunk_kind;
ALTER TABLE chunk ADD CONSTRAINT chunk_kind CHECK (kind IN ('text', 'description', 'point'));
