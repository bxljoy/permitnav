"""The tables for accounts and stored conversations (migration 012): what they refuse, what
goes when a conversation or a person goes, and that none of it can leave with the corpus."""

from __future__ import annotations

import uuid

import psycopg
import pytest

from tests.test_ingest import FIXTURE, ingest

pytestmark = pytest.mark.db

TABLES = (
    "app_user",
    "user_session",
    "conversation",
    "message",
    "message_citation",
    "message_source",
    "message_judgement",
    "source_shown",
    "usage_day",
    "content_access",
    "deletion_record",
)


def one(conn: psycopg.Connection, query: str, *values):
    row = conn.execute(query, values).fetchone()  # pyright: ignore[reportArgumentType]
    assert row is not None
    return row[0]


def person(conn: psycopg.Connection, subject: str = "sub-1") -> uuid.UUID:
    return one(
        conn,
        "INSERT INTO app_user (issuer, subject, email) VALUES ('https://idp', %s, %s) RETURNING id",
        subject,
        f"{subject}@example.org",
    )


def answered(
    conn: psycopg.Connection, user: uuid.UUID, trace: str = "trace-1"
) -> tuple[uuid.UUID, uuid.UUID]:
    """A conversation with a question and an answer that has a citation, the evidence of two
    sources (one of them not cited) and a judgement. Returns (conversation, answer)."""
    ingest(conn, FIXTURE, 20)
    unit, version = conn.execute(
        "SELECT unit_id, id FROM unit_version ORDER BY id LIMIT 1"
    ).fetchone()  # type: ignore[misc]
    other_unit, other = conn.execute(
        "SELECT unit_id, id FROM unit_version ORDER BY id DESC LIMIT 1"
    ).fetchone()  # type: ignore[misc]
    conversation = one(conn, "INSERT INTO conversation (user_id) VALUES (%s) RETURNING id", user)
    conn.execute(
        "INSERT INTO message (conversation_id, position, role, text) VALUES (%s, 0, 'user', 'Q?')",
        (conversation,),
    )
    answer = one(
        conn,
        "INSERT INTO message (conversation_id, position, role, text, kind, as_of, trace_id,"
        " context_hash) VALUES (%s, 1, 'assistant', 'A [S1].', 'answered', '2026-11-29',"
        " %s, 'hash') RETURNING id",
        conversation,
        trace,
    )
    conn.execute(
        "INSERT INTO message_citation (message_id, position, marker, unit_id, version_id, quote)"
        " VALUES (%s, 0, 'S1', %s, %s, 'citat')",
        (answer, unit, version),
    )
    conn.execute(
        "INSERT INTO source_shown (hash, heading, note, text) VALUES"
        " ('h1', '6 kap. 2 §', 'retrieved; applies from 2026-06-01', 'LAGTEXT'),"
        " ('h2', '6 kap. 3 §', 'retrieved; applies from 2022-06-01', 'MER LAGTEXT')"
        " ON CONFLICT DO NOTHING"
    )
    for position, (marker, u, v) in enumerate((("S1", unit, version), ("S2", other_unit, other))):
        conn.execute(
            "INSERT INTO message_source (message_id, position, marker, unit_id, version_id, role,"
            " shown) VALUES (%s, %s, %s, %s, %s, 'retrieved', %s)",
            (answer, position, marker, u, v, f"h{position + 1}"),
        )
    conn.execute(
        "INSERT INTO message_judgement (message_id, judge_version, status, faithful, unsupported,"
        " reason) VALUES (%s, 'j1', 'completed', false, '[\"A\"]', 'no source says A')",
        (answer,),
    )
    return conversation, answer


def counts(conn: psycopg.Connection) -> dict[str, int]:
    return {t: one(conn, f"SELECT count(*) FROM {t}") for t in TABLES}  # noqa: S608


def test_deleting_a_conversation_takes_everything_said_in_it(conn: psycopg.Connection) -> None:
    user = person(conn)
    conversation, _ = answered(conn, user)
    before = counts(conn)
    assert (before["message"], before["message_citation"], before["message_source"]) == (2, 1, 2)
    assert before["message_judgement"] == 1
    versions = one(conn, "SELECT count(*) FROM unit_version")

    conn.execute("DELETE FROM conversation WHERE id = %s", (conversation,))

    after = counts(conn)
    for table in ("conversation", "message", "message_citation", "message_source"):
        assert after[table] == 0, table
    assert after["message_judgement"] == 0  # the judge's words quote the answer: gone with it
    assert after["app_user"] == 1  # the person stays
    assert one(conn, "SELECT count(*) FROM unit_version") == versions  # and so does the law,
    assert after["source_shown"] == 2  # also as it was shown: legal text, nobody's own


def test_deleting_a_person_takes_everything_they_own_and_nothing_of_anyone_else(
    conn: psycopg.Connection,
) -> None:
    first, second = person(conn, "sub-1"), person(conn, "sub-2")
    answered(conn, first, "trace-1")
    answered(conn, second, "trace-2")
    for user, session in ((first, "s1"), (second, "s2")):
        conn.execute(
            "INSERT INTO user_session (id_hash, user_id, expires_at) VALUES (%s, %s, now())",
            (session, user),
        )
    conn.execute("INSERT INTO usage_day (subject_key, questions) VALUES ('k1', 3), ('k2', 1)")
    own = ("conversation", "message", "message_citation", "message_source", "message_judgement")
    both = counts(conn)

    conn.execute("DELETE FROM app_user WHERE id = %s", (first,))

    after = counts(conn)
    for table in (*own, "user_session", "app_user"):  # exactly the first person's half
        assert after[table] * 2 == both[table], table
    assert one(conn, "SELECT user_id FROM conversation") == second
    assert one(conn, "SELECT id_hash FROM user_session") == "s2"
    assert one(conn, "SELECT trace_id FROM message WHERE role = 'assistant'") == "trace-2"
    # A day's use is not theirs to take along: deleting the account must not reset a quota.
    assert after["usage_day"] == 2


def test_a_days_use_is_counted_on_the_stockholm_day(conn: psycopg.Connection) -> None:
    conn.execute("SET LOCAL TIME ZONE 'Pacific/Kiritimati'")  # a day ahead of most of the world
    conn.execute("INSERT INTO usage_day (subject_key) VALUES ('k')")
    assert one(conn, "SELECT day FROM usage_day") == one(
        conn, "SELECT (now() AT TIME ZONE 'Europe/Stockholm')::date"
    )


def test_the_record_of_a_reading_outlives_what_was_read(conn: psycopg.Connection) -> None:
    user = person(conn)
    conversation, answer = answered(conn, user)
    conn.execute(
        "INSERT INTO content_access (actor, command, message_id, reason)"
        " VALUES ('maintainer', 'review show', %s, 'flagged not faithful')",
        (answer,),
    )
    conn.execute("DELETE FROM conversation WHERE id = %s", (conversation,))
    conn.execute(
        "INSERT INTO deletion_record (kind, id) VALUES ('conversation', %s)", (conversation,)
    )
    assert one(conn, "SELECT message_id FROM content_access") == answer
    assert one(conn, "SELECT id FROM deletion_record") == conversation


@pytest.mark.parametrize(
    "statement",
    [
        # one account per person at a provider
        "INSERT INTO app_user (issuer, subject, email) VALUES ('https://idp', 'sub-1', 'b@x.org')",
        "INSERT INTO app_user (issuer, subject, email, role) VALUES ('i', 's', 'e', 'admin')",
        # a question is only its words
        "INSERT INTO message (conversation_id, position, role, text, kind)"
        " VALUES ('{c}', 2, 'user', 'Q', 'answered')",
        # an answer says what kind it is and as of when
        "INSERT INTO message (conversation_id, position, role, text) VALUES ('{c}', 2,"
        " 'assistant', 'A')",
        "INSERT INTO message (conversation_id, position, role, text, kind, as_of)"
        " VALUES ('{c}', 2, 'assistant', 'A', 'maybe', '2026-11-29')",
        # one message per place in a conversation
        "INSERT INTO message (conversation_id, position, role, text)"
        " VALUES ('{c}', 0, 'user', 'Q')",
        # a source or a citation names a wording the corpus has, of the unit it names
        "INSERT INTO message_source (message_id, position, marker, unit_id, version_id, role,"
        " shown) VALUES ('{a}', 5, 'S9', '{u}', 999999999, 'retrieved', 'h1')",
        "INSERT INTO message_source (message_id, position, marker, unit_id, version_id, role,"
        " shown) VALUES ('{a}', 5, 'S9', '{u}', {other}, 'retrieved', 'h1')",
        "INSERT INTO message_citation (message_id, position, marker, unit_id, version_id)"
        " VALUES ('{a}', 5, 'S9', '{u}', 999999999)",
        "INSERT INTO message_citation (message_id, position, marker, unit_id, version_id)"
        " VALUES ('{a}', 5, 'S9', '{u}', {other})",
        # and what was shown of it is stored
        "INSERT INTO message_source (message_id, position, marker, unit_id, version_id, role,"
        " shown) VALUES ('{a}', 5, 'S9', '{u}', {v}, 'retrieved', 'nowhere')",
        # one answer per trace
        "INSERT INTO message (conversation_id, position, role, text, kind, as_of, trace_id)"
        " VALUES ('{c}', 2, 'assistant', 'A', 'answered', '2026-11-29', 'trace-1')",
        # a verdict belongs to a completed judgement, and a completed judgement has one
        "UPDATE message_judgement SET status = 'failed'",
        "UPDATE message_judgement SET faithful = NULL",
        "INSERT INTO deletion_record (kind, id) VALUES ('message', gen_random_uuid())",
    ],
)
def test_what_the_tables_refuse(conn: psycopg.Connection, statement: str) -> None:
    conversation, answer = answered(conn, person(conn))
    unit, version = conn.execute(
        "SELECT unit_id, version_id FROM message_source WHERE position = 0"
    ).fetchone()  # type: ignore[misc]
    other = one(conn, "SELECT id FROM unit_version WHERE unit_id <> %s LIMIT 1", unit)
    filled = statement.format(c=conversation, a=answer, u=unit, v=version, other=other)
    with pytest.raises(psycopg.errors.IntegrityError), conn.transaction():
        conn.execute(filled)  # pyright: ignore


def test_what_the_same_statements_accept_when_the_pair_is_right(conn: psycopg.Connection) -> None:
    # The refusals above are of the pair, not of the statement's shape.
    _, answer = answered(conn, person(conn))
    unit, version = conn.execute(
        "SELECT unit_id, version_id FROM message_source WHERE position = 0"
    ).fetchone()  # type: ignore[misc]
    conn.execute(
        "INSERT INTO message_source (message_id, position, marker, unit_id, version_id, role,"
        " shown) VALUES (%s, 5, 'S9', %s, %s, 'retrieved', 'h1')",
        (answer, unit, version),
    )
    conn.execute(
        "INSERT INTO message_citation (message_id, position, marker, unit_id, version_id)"
        " VALUES (%s, 5, 'S9', %s, %s)",
        (answer, unit, version),
    )


def test_ids_are_random_and_a_session_is_stored_as_a_hash_only(conn: psycopg.Connection) -> None:
    first, second = person(conn, "sub-1"), person(conn, "sub-2")
    assert first != second and first.version == second.version == 4
    columns = {
        row[0]
        for row in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'user_session'"
        ).fetchall()
    }
    assert "id_hash" in columns and "id" not in columns and "token" not in columns
    assert "password" not in {
        row[0]
        for row in conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = 'app_user'"
        ).fetchall()
    }


def test_none_of_it_is_part_of_the_public_corpus_snapshot() -> None:
    from permitnav.corpus import snapshot

    shared = {table for table, _ in snapshot.TABLES}
    assert shared.isdisjoint(TABLES)
