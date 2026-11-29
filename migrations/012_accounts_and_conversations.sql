-- Accounts and stored conversations (docs/DESIGN.md, "Accounts and stored conversations").
-- PostgreSQL owns what users write and are told; Langfuse gets none of it. These tables
-- are never part of the public corpus snapshot. Nothing reads or writes them yet: this
-- migration only makes the shape, so that each later step is a change of code alone.
--
-- Ids are random, so none says anything about order or volume. Deleting is removing: a
-- conversation takes its messages, citations, evidence and judgement with it, and a user
-- takes everything they own (ON DELETE CASCADE). There is no "deleted" flag. What stays is
-- not theirs: legal text as it was shown, and counts of use kept for a quota.

-- A person, as the identity provider vouches for them: its name (`issuer`) and its id for
-- the person (`subject`). No password is ever stored here. The email address is kept for
-- notices and for the person's own export.
CREATE TABLE app_user (
  id            uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  issuer        text        NOT NULL,
  subject       text        NOT NULL,
  email         text        NOT NULL,
  role          text        NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'maintainer')),
  is_test       boolean     NOT NULL DEFAULT false,   -- an account made for testing
  created_at    timestamptz NOT NULL DEFAULT now(),
  last_seen_at  timestamptz,
  UNIQUE (issuer, subject)
);

-- A signed-in browser. Only a hash of the session id is stored: a copy of this table does
-- not let anyone in.
CREATE TABLE user_session (
  id_hash       text        PRIMARY KEY,
  user_id       uuid        NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
  created_at    timestamptz NOT NULL DEFAULT now(),
  last_used_at  timestamptz NOT NULL DEFAULT now(),
  expires_at    timestamptz NOT NULL
);
CREATE INDEX ON user_session (user_id);
CREATE INDEX ON user_session (expires_at);

CREATE TABLE conversation (
  id          uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id     uuid        NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
  title       text        NOT NULL DEFAULT '',
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON conversation (user_id, updated_at DESC);

-- A question (role 'user') or an answer (role 'assistant'), in the order asked. An answer
-- also carries what it was: its kind, the date its rules are as of, the versions that
-- produced it, its trace (the way from a score in Langfuse to this row), how the question
-- was understood, and a hash of the whole context its model was shown (`context_hash`: the
-- hash permitnav.shadow makes of what a judge is given).
CREATE TABLE message (
  id               uuid        PRIMARY KEY DEFAULT gen_random_uuid(),
  conversation_id  uuid        NOT NULL REFERENCES conversation(id) ON DELETE CASCADE,
  position         integer     NOT NULL CHECK (position >= 0),
  role             text        NOT NULL CHECK (role IN ('user', 'assistant')),
  text             text        NOT NULL,
  created_at       timestamptz NOT NULL DEFAULT now(),
  kind             text        CHECK (kind IN ('answered', 'follow_up', 'not_settled',
                                               'out_of_scope', 'failed')),
  as_of            date,
  answer_version   text,
  release          text,
  trace_id         text,
  understood_as    text,
  context_hash     text,
  UNIQUE (conversation_id, position),
  -- a question is only its words
  CHECK (role = 'assistant' OR (kind IS NULL AND as_of IS NULL AND answer_version IS NULL
         AND release IS NULL AND trace_id IS NULL AND understood_as IS NULL
         AND context_hash IS NULL)),
  CHECK (role = 'user' OR (kind IS NOT NULL AND as_of IS NOT NULL))
);
-- One answer per trace: a score in Langfuse leads to exactly one row.
CREATE UNIQUE INDEX ON message (trace_id) WHERE trace_id IS NOT NULL;

-- A stored citation or source names a wording and the unit it is a wording of: the pair
-- must be one the corpus has, so the two can never point at different sections.
ALTER TABLE unit_version ADD CONSTRAINT unit_version_id_unit UNIQUE (id, unit_id);

-- What the page shows as an answer's sources: the exact wording cited, and the quotation.
-- A citation always names its wording (the code that writes one must have it).
CREATE TABLE message_citation (
  message_id   uuid     NOT NULL REFERENCES message(id) ON DELETE CASCADE,
  position     integer  NOT NULL CHECK (position >= 0),
  marker       text     NOT NULL,
  unit_id      text     NOT NULL,
  version_id   bigint   NOT NULL,
  quote        text     NOT NULL DEFAULT '',
  translation  text     NOT NULL DEFAULT '',
  PRIMARY KEY (message_id, position),
  FOREIGN KEY (version_id, unit_id) REFERENCES unit_version (id, unit_id)
);

-- A source exactly as an answer's model and its judge were given it: the heading, the line
-- under it (its role and its dates, as worded then) and the text shown, which may be one
-- passage of a long unit, or a shortened one. Kept as shown, not rebuilt: a unit's dates
-- change in place when a later act ends it, a long unit is shown as the passage that
-- matched, and the code that cuts and words these changes. Legal text, never anything a
-- person wrote; stored once however many answers were shown it (`hash` is the sha256 of
-- the three fields), and it stays when an answer that used it is deleted.
CREATE TABLE source_shown (
  hash     text  PRIMARY KEY,
  heading  text  NOT NULL,
  note     text  NOT NULL,   -- "retrieved; applies from 2026-06-01", as the judge read it
  text     text  NOT NULL
);

-- The evidence a faithfulness review needs, which the citations are not: EVERY source the
-- answer model was shown, in order, cited or not: which wording of which unit, and what
-- of it was shown (`shown`). `annotated`: the answer model's copy also carried editorial
-- notes on a ruling's parts, which the judge is not given and which are not stored.
CREATE TABLE message_source (
  message_id   uuid     NOT NULL REFERENCES message(id) ON DELETE CASCADE,
  position     integer  NOT NULL CHECK (position >= 0),
  marker       text     NOT NULL,
  unit_id      text     NOT NULL,
  version_id   bigint   NOT NULL,
  role         text     NOT NULL,                 -- retrieved | referenced | transitional | …
  annotated    boolean  NOT NULL DEFAULT false,
  shown        text     NOT NULL REFERENCES source_shown(hash),
  PRIMARY KEY (message_id, position),
  FOREIGN KEY (version_id, unit_id) REFERENCES unit_version (id, unit_id)
);
CREATE INDEX ON message_source (shown);

-- What the live judge found. Its words quote the answer, so they are kept here, with the
-- answer, and deleted with it; Langfuse gets the verdict and the status only.
CREATE TABLE message_judgement (
  message_id     uuid        PRIMARY KEY REFERENCES message(id) ON DELETE CASCADE,
  judge_version  text        NOT NULL,
  status         text        NOT NULL CHECK (status IN ('completed', 'failed', 'capped')),
  faithful       boolean,                           -- NULL unless completed
  unsupported    jsonb       NOT NULL DEFAULT '[]', -- the claims it quoted
  reason         text        NOT NULL DEFAULT '',
  judged_at      timestamptz NOT NULL DEFAULT now(),
  CHECK ((status = 'completed') = (faithful IS NOT NULL))
);

-- Questions asked and what they cost, per person and Stockholm day: for quotas. No text.
-- Keyed by a keyed hash of the provider's id for the person, not by the account row: a
-- quota must survive deleting the account and signing in again the same day. Rows are
-- removed by age, not with the account.
CREATE TABLE usage_day (
  subject_key  text     NOT NULL,
  day          date     NOT NULL DEFAULT (now() AT TIME ZONE 'Europe/Stockholm')::date,
  questions    integer  NOT NULL DEFAULT 0 CHECK (questions >= 0),
  cost_usd     numeric  NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
  PRIMARY KEY (subject_key, day)
);

-- Who read which stored message outside the person's own session (a review of a flagged
-- answer), when, with what command and for what stated reason. No content, and no foreign
-- key to the message: the record of a reading outlives what was read.
CREATE TABLE content_access (
  id          bigserial   PRIMARY KEY,
  at          timestamptz NOT NULL DEFAULT now(),
  actor       text        NOT NULL,
  command     text        NOT NULL,
  message_id  uuid        NOT NULL,
  reason      text        NOT NULL DEFAULT ''
);
CREATE INDEX ON content_access (at);

-- What was deleted (an id and its kind, nothing else), so that a restored backup can be
-- purged of it again. A restore replaces this table with the backup's copy of it, so the
-- rows written since that backup must be carried across the restore from outside the
-- database: the restore procedure of the deletion step does that; this table alone does not.
CREATE TABLE deletion_record (
  kind        text        NOT NULL CHECK (kind IN ('conversation', 'user')),
  id          uuid        NOT NULL,
  deleted_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (kind, id)
);
