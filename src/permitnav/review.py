"""Reading a stored conversation as the operator (docs/DESIGN.md, "Who may read a
conversation, and the record of it").

People's conversations are theirs. The operator may read one for a reason, and only for
one of the reasons the privacy notice gives: a problem with an answer that the person told
us about, an answer the automatic check flagged, finding the cause of a technical fault,
or investigating misuse or a security problem. Not to browse, and not to sample answers
for quality: that needs the person's agreement, which there is no way to give yet, so that
purpose is refused.

This module is the one place that shows a conversation's text outside the person's own
session, and it keeps to three rules:
- a purpose from the list, a reason in words and the operator's name, or nothing is shown;
- the record is written and committed before anything is read: who, which conversation
  (and which answer, if one), when, for which purpose and with what reason. A reading that
  then fails is still on record; a reading without a record cannot happen here;
- what limits a purpose is checked where it can be: "flagged" shows only an answer the
  automatic check did flag.

What it cannot do is stop someone with the database's own password from reading the
tables directly. That is the operator alone, and going around this tool is against the
operator's own rule; the notice says so in those words.

Listing what the check flagged shows no text and names nobody, so it is not a reading.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import psycopg

from permitnav import db

# What a conversation may be read for, as the notice words it.
PURPOSES = {
    "reported": "a problem with an answer that the person told us about",
    "flagged": "an answer the automatic check flagged",
    "incident": "finding the cause of a technical fault",
    "security": "investigating misuse or a security problem",
}
# Asked for by name so that it is refused by name, not mistaken for a typing error.
NEEDS_AGREEMENT = {
    "quality": "reviewing answers for quality needs the person's agreement, and there is"
    " no way to give it yet: not read"
}
MIN_REASON_CHARS = 12  # words, not a tick: "see ticket 12", "judge said unsupported"
MAX_REASON_CHARS = 500
MAX_OPERATOR_CHARS = 80


class Refused(Exception):
    """Nothing was shown and nothing was recorded; the message says why."""


@dataclass(frozen=True)
class Flagged:
    """An answer the automatic check found not faithful to its sources. No text."""

    message_id: uuid.UUID
    conversation_id: uuid.UUID
    at: datetime
    unsupported: int  # how many claims the check listed
    read: int  # how many readings of it are on record


@dataclass(frozen=True)
class Turn:
    role: str  # "question" | "answer"
    at: datetime
    text: str
    kind: str | None = None
    as_of: Any = None
    understood_as: str | None = None
    quoted: tuple[tuple[str, str, str], ...] = ()  # marker, source, quotation
    shown: tuple[tuple[str, str, str], ...] = ()  # marker, source, heading
    check: dict[str, Any] | None = None


@dataclass(frozen=True)
class Reading:
    record: int  # the id of the record that was written for it
    conversation_id: uuid.UUID
    turns: list[Turn] = field(default_factory=list)
    account: str | None = None  # the address, only when asked for and allowed


@dataclass(frozen=True)
class Access:
    id: int
    at: datetime
    operator: str
    command: str
    purpose: str | None
    reason: str
    conversation_id: uuid.UUID | None
    message_id: uuid.UUID | None


class Review:
    def __init__(self, connect: Callable[[], psycopg.Connection] | None = None) -> None:
        self._connect = connect or db.connect

    def flagged(self, days: int = 30) -> list[Flagged]:
        """Answers of the last `days` days that the automatic check flagged, the newest
        first: ids, times and counts only."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT m.id, m.conversation_id, m.created_at, jsonb_array_length(j.unsupported),"
                " (SELECT count(*) FROM content_access a WHERE a.message_id = m.id)"
                " FROM message_judgement j JOIN message m ON m.id = j.message_id"
                " WHERE j.status = 'completed' AND j.faithful IS FALSE"
                " AND m.created_at > now() - make_interval(days => %s)"
                " ORDER BY m.created_at DESC",
                (days,),
            ).fetchall()
        return [Flagged(*row) for row in rows]

    def read(
        self,
        operator: str,
        purpose: str,
        reason: str,
        message_id: uuid.UUID | None = None,
        conversation_id: uuid.UUID | None = None,
        who: bool = False,
    ) -> Reading:
        """Show one answer with the questions that led to it (`message_id`), or a whole
        conversation (`conversation_id`), for a stated purpose. The record is written
        first. `who`: also the account's address, which only a report to answer or an
        investigation of misuse can need."""
        operator, reason = operator.strip(), " ".join(reason.split())
        if purpose in NEEDS_AGREEMENT:
            raise Refused(NEEDS_AGREEMENT[purpose])
        if purpose not in PURPOSES:
            raise Refused(f"a purpose is one of: {', '.join(PURPOSES)}")
        if not operator or len(operator) > MAX_OPERATOR_CHARS:
            raise Refused("say who is reading (--operator, or PERMITNAV_OPERATOR)")
        if not MIN_REASON_CHARS <= len(reason) <= MAX_REASON_CHARS:
            raise Refused(
                f"give the reason in words ({MIN_REASON_CHARS} to {MAX_REASON_CHARS} characters)"
            )
        if (message_id is None) == (conversation_id is None):
            raise Refused("name one answer (--message) or one conversation (--conversation)")
        if purpose == "flagged" and message_id is None:
            raise Refused("a flagged answer is read by its own id (--message)")
        if who and purpose not in ("reported", "security"):
            raise Refused("whose it is can be shown only for a report or for misuse")
        command = ("show answer" if message_id else "show conversation") + (" --who" if who else "")
        with self._connect() as conn, conn.transaction():
            if message_id is not None:
                found = conn.execute(
                    "SELECT m.conversation_id, j.status = 'completed' AND j.faithful IS FALSE"
                    " FROM message m LEFT JOIN message_judgement j ON j.message_id = m.id"
                    " WHERE m.id = %s AND m.role = 'assistant'",
                    (message_id,),
                ).fetchone()
                if found is None:
                    raise Refused("no such answer")
                if purpose == "flagged" and not found[1]:
                    raise Refused("the automatic check did not flag this answer: not read")
                conversation_id = found[0]
            elif (
                conn.execute(
                    "SELECT 1 FROM conversation WHERE id = %s", (conversation_id,)
                ).fetchone()
                is None
            ):
                raise Refused("no such conversation")
            row = conn.execute(
                "INSERT INTO content_access (actor, command, purpose, reason, conversation_id,"
                " message_id) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                (operator, command, purpose, reason, conversation_id, message_id),
            ).fetchone()
        assert row is not None and conversation_id is not None
        # On record and committed. Only now is anything read.
        with self._connect() as conn:
            turns = _turns(conn, conversation_id, message_id)
            account = None
            if who:
                owner = conn.execute(
                    "SELECT u.email FROM conversation c JOIN app_user u ON u.id = c.user_id"
                    " WHERE c.id = %s",
                    (conversation_id,),
                ).fetchone()
                account = owner[0] if owner else None
        return Reading(row[0], conversation_id, turns, account)

    def log(self, days: int = 90) -> list[Access]:
        """The readings on record, the newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, at, actor, command, purpose, reason, conversation_id, message_id"
                " FROM content_access WHERE at > now() - make_interval(days => %s)"
                " ORDER BY at DESC, id DESC",
                (days,),
            ).fetchall()
        return [Access(*row) for row in rows]


def _turns(
    conn: psycopg.Connection, conversation_id: uuid.UUID, upto: uuid.UUID | None
) -> list[Turn]:
    """The conversation's questions and answers in order; with `upto`, the questions before
    that answer and that answer alone (earlier answers are not what is being looked into)."""
    rows = conn.execute(
        "SELECT id, role, text, created_at, kind, as_of, understood_as FROM message"
        " WHERE conversation_id = %s ORDER BY position",
        (conversation_id,),
    ).fetchall()
    if upto is not None:
        end = next((i for i, row in enumerate(rows) if row[0] == upto), -1)
        rows = [r for r in rows[: end + 1] if r[1] == "user" or r[0] == upto]
    turns = []
    for message_id, role, text, at, kind, as_of, understood in rows:
        if role == "user":
            turns.append(Turn("question", at, text))
            continue
        quoted = conn.execute(
            "SELECT marker, unit_id, quote FROM message_citation WHERE message_id = %s"
            " ORDER BY position",
            (message_id,),
        ).fetchall()
        shown = conn.execute(
            "SELECT s.marker, s.unit_id, w.heading FROM message_source s"
            " JOIN source_shown w ON w.hash = s.shown WHERE s.message_id = %s ORDER BY s.position",
            (message_id,),
        ).fetchall()
        judged = conn.execute(
            "SELECT status, faithful, unsupported, reason FROM message_judgement"
            " WHERE message_id = %s",
            (message_id,),
        ).fetchone()
        check: dict[str, Any] | None = None
        if judged:
            check = {
                "status": judged[0],
                "faithful": judged[1],
                "unsupported": judged[2],
                "reason": judged[3],
            }
        turns.append(
            Turn("answer", at, text, kind, as_of, understood, tuple(quoted), tuple(shown), check)
        )
    return turns
