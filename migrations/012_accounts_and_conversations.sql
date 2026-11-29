-- Accounts and stored conversations (docs/DESIGN.md, "Accounts and stored conversations").
-- PostgreSQL owns what users write and are told; Langfuse gets none of it. These tables
-- are never part of the public corpus snapshot. Nothing reads or writes them yet: this
-- migration only makes the shape, so that each later step is a change of code alone.
--
-- Ids are random, so none says anything about order or volume. Deleting is removing: a
-- conversation takes its messages, citations, evidence and judgement with it, and a user
-- takes everything they own (ON DELETE CASCADE). There is no "deleted" flag.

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
CREATE INDEX ON message (trace_id) WHERE trace_id IS NOT NULL;

-- What the page shows as an answer's sources: the exact wording cited, and the quotation.
CREATE TABLE message_citation (
  message_id   uuid     NOT NULL REFERENCES message(id) ON DELETE CASCADE,
  position     integer  NOT NULL CHECK (position >= 0),
  marker       text     NOT NULL,
  unit_id      text     NOT NULL REFERENCES unit(id),
  version_id   bigint   NOT NULL REFERENCES unit_version(id),
  quote        text     NOT NULL DEFAULT '',
  translation  text     NOT NULL DEFAULT '',
  PRIMARY KEY (message_id, position)
);

-- The evidence a faithfulness review needs, which the citations are not: EVERY source the
-- answer model was shown, in order, cited or not. A pointer to the exact stored wording and
-- a hash of the text as it was shown, not the text: the corpus keeps every wording (also
-- withdrawn ones), so the text is rebuilt from the pointer and checked against the hash. A
-- source shown shortened or with editorial notes is rebuilt by the code that did so; the
-- hash says when that code has changed since.
CREATE TABLE message_source (
  message_id   uuid     NOT NULL REFERENCES message(id) ON DELETE CASCADE,
  position     integer  NOT NULL CHECK (position >= 0),
  marker       text     NOT NULL,
  unit_id      text     NOT NULL REFERENCES unit(id),
  version_id   bigint   NOT NULL REFERENCES unit_version(id),
  role         text     NOT NULL,                 -- retrieved | referenced | transitional | …
  shortened    boolean  NOT NULL DEFAULT false,   -- shown cut short ([…])
  annotated    boolean  NOT NULL DEFAULT false,   -- shown with editorial notes (ruling parts)
  shown_hash   text     NOT NULL,                 -- sha256 of the text as shown
  PRIMARY KEY (message_id, position)
);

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
CREATE TABLE usage_day (
  user_id    uuid     NOT NULL REFERENCES app_user(id) ON DELETE CASCADE,
  day        date     NOT NULL,
  questions  integer  NOT NULL DEFAULT 0 CHECK (questions >= 0),
  cost_usd   numeric  NOT NULL DEFAULT 0 CHECK (cost_usd >= 0),
  PRIMARY KEY (user_id, day)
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
-- purged of it again before the service starts.
CREATE TABLE deletion_record (
  kind        text        NOT NULL CHECK (kind IN ('conversation', 'user')),
  id          uuid        NOT NULL,
  deleted_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (kind, id)
);
