"""A person's own account as a whole: a copy of everything kept about them, and deleting
it all (docs/DESIGN.md, "Deleting an account, and a copy of one's data").

**Deleting** removes the account row, and with it (ON DELETE CASCADE) every session, every
conversation and everything said in them, their citations, evidence rows and the judge's
words. It also removes the person's account at the sign-in service, which holds their email
address: the two are one deletion. The rows here are deleted first, inside a transaction
that is committed only once the sign-in service has removed its account, so a failure there
leaves everything as it was and the person can try again; asked a second time, the service
says the account is already gone, which counts as removed.

What stays is not the person's content: that something was deleted (an id and a time, for
purging a restored backup), the legal text answers were shown, and the day's count of
questions under a key that names nobody (permitnav.quota), which goes by age.

**The copy** is everything in this database that is about the person, as JSON, written a
conversation at a time so that a long history is never held in memory at once. The legal
text an answer was shown is public and is named, not repeated.
"""

from __future__ import annotations

import json
import tempfile
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from typing import IO, Any

import psycopg

from permitnav import db

FORMAT = 1  # the shape of the copy; raised when a field changes its meaning
SPOOL_BYTES = 2_000_000  # a copy larger than this is written to a temporary file, not memory
STATEMENT_TIMEOUT_MS = 20_000  # no one query of the copy may hold the database longer
CHUNK_CHARS = 64_000

# What the copy does not hold, said in the copy itself.
NOT_INCLUDED = (
    "The text of the passages of law and web pages your answers were built from: it is"
    " public text, named here by its identifier and heading.",
    "Answers you saved for review: they are stored without your account, so they cannot be"
    " found from it. You can withdraw them from the browser you saved them in.",
    "Technical records kept at Langfuse (timings, models, cost, which passages were found):"
    " they hold no text and are not stored under your account. Each answer's"
    " technical_record below is the identifier of its record there.",
    "The web server's log and the sign-in service's own records of sign-ins.",
)


def _plain(value: Any) -> Any:
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    raise TypeError(type(value).__name__)


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=_plain, indent=1)


def remove(conn: psycopg.Connection, user_id: uuid.UUID) -> tuple[str, str] | None:
    """Delete an account's row and everything it owns, in the caller's transaction, and
    record that it was deleted. Returns the sign-in service's name and its id for the
    person (needed to remove the account there); None when there is no such account."""
    row = conn.execute(
        "SELECT issuer, subject FROM app_user WHERE id = %s FOR UPDATE", (user_id,)
    ).fetchone()
    if row is None:
        return None
    conn.execute(
        "INSERT INTO deletion_record (kind, id) SELECT 'conversation', id"
        " FROM conversation WHERE user_id = %s ON CONFLICT DO NOTHING",
        (user_id,),
    )
    conn.execute(
        "INSERT INTO deletion_record (kind, id) VALUES ('user', %s) ON CONFLICT DO NOTHING",
        (user_id,),
    )
    conn.execute("DELETE FROM app_user WHERE id = %s", (user_id,))
    return row[0], row[1]


def _read(spool: IO[str]) -> Iterator[str]:
    try:
        while chunk := spool.read(CHUNK_CHARS):
            yield chunk
    finally:
        spool.close()


class Account:
    def __init__(
        self,
        connect: Callable[[], psycopg.Connection] | None = None,
        usage_key: Callable[[str], str] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        """`usage_key`: the key a person's daily counts are kept under, from their email
        address (permitnav.quota.subject_key with the server's secret); without it the
        copy says nothing of the counts."""
        self._connect = connect or db.connect
        self._usage_key = usage_key
        self._now = now

    # --- deleting -------------------------------------------------------------------------

    def delete(
        self, user_id: uuid.UUID, at_provider: Callable[[str, str], None] | None = None
    ) -> bool:
        """Remove the account and everything it owns; False when there is no such account.
        `at_provider(issuer, subject)` removes the person's account at the sign-in service
        and raises when it could not: nothing is deleted here then.

        One failure leaves the two places apart: the service removed its account and the
        commit here did not happen (the database or the process went away in between).
        Asking again finishes it (the service answers that its account is gone). If the
        person signs in again instead, the service gives them a new id, and signing in
        removes the account left behind under the old one (permitnav.auth.sessions): what
        they asked to have deleted is deleted, and never handed to a new account."""
        with self._connect() as conn, conn.transaction():
            who = remove(conn, user_id)
            if who is None:
                return False
            if at_provider is not None:
                # Last, and inside the transaction: if the sign-in service cannot remove
                # its account, nothing above is kept and the person can try again.
                at_provider(*who)
        return True

    def ids_for(self, email: str) -> list[uuid.UUID]:
        """Every account with this address, the oldest first (the operator's way in, for a
        person who wrote in and cannot sign in)."""
        with self._connect() as conn:
            found = conn.execute(
                "SELECT id FROM app_user WHERE email = %s ORDER BY created_at, id",
                (email.strip().lower(),),
            ).fetchall()
        return [row[0] for row in found]

    # --- the copy -------------------------------------------------------------------------

    def export(self, user_id: uuid.UUID) -> Iterator[str]:
        """Everything kept about the person, as the pieces of one JSON document. All of it
        is read here, at one moment of the database and within a time limit, into a file
        that stays in memory while it is small; the database is let go before the first
        piece is given, so a slow or stalled download holds nothing there. LookupError when
        there is no such account."""
        spool = tempfile.SpooledTemporaryFile(  # noqa: SIM115  (closed by _read, or here)
            max_size=SPOOL_BYTES, mode="w+", encoding="utf-8", newline=""
        )
        try:
            with self._connect() as conn:
                conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                conn.execute(
                    "SELECT set_config('statement_timeout', %s, true)",
                    (str(STATEMENT_TIMEOUT_MS),),
                )
                who = conn.execute(
                    "SELECT email, issuer, subject, role, created_at, last_seen_at,"
                    " conversations_deleted_at FROM app_user WHERE id = %s",
                    (user_id,),
                ).fetchone()
                if who is None:
                    raise LookupError("no such account")
                for piece in self._pieces(conn, user_id, who):
                    spool.write(piece)
            spool.seek(0)
        except BaseException:
            spool.close()
            raise
        return _read(spool)

    def _pieces(
        self, conn: psycopg.Connection, user_id: uuid.UUID, who: tuple[Any, ...]
    ) -> Iterator[str]:
        email, issuer, subject, role, created, seen, emptied = who
        head = {
            "format": FORMAT,
            "exported_at": self._now(),
            "account": {
                "email": email,
                "sign_in_service": issuer,
                "sign_in_identifier": subject,
                "role": role,
                "created_at": created,
                "last_signed_in_at": seen,
                "all_conversations_deleted_at": emptied,
            },
            "signed_in_browsers": [
                {"since": since, "last_used_at": used, "ends_at": ends}
                for since, used, ends in conn.execute(
                    "SELECT created_at, last_used_at, expires_at FROM user_session"
                    " WHERE user_id = %s ORDER BY created_at",
                    (user_id,),
                ).fetchall()
            ],
            "questions_per_day": self._usage(conn, email),
            "not_included": list(NOT_INCLUDED),
        }
        # The head without its closing brace, then the conversations one at a time.
        yield _json(head).rstrip()[:-1].rstrip() + ',\n "conversations": ['
        listed = conn.execute(
            "SELECT id, title, created_at, updated_at FROM conversation"
            " WHERE user_id = %s ORDER BY created_at, id",
            (user_id,),
        ).fetchall()
        for index, (conversation_id, title, made, updated) in enumerate(listed):
            one = {
                "id": conversation_id,
                "title": title,
                "created_at": made,
                "last_used_at": updated,
                "messages": self._messages(conn, conversation_id),
            }
            yield ("," if index else "") + "\n" + _json(one)
        yield "\n ]\n}\n"

    def _usage(self, conn: psycopg.Connection, email: str) -> list[dict[str, Any]]:
        if self._usage_key is None:
            return []
        return [
            {"day": day, "questions": questions}
            for day, questions in conn.execute(
                "SELECT day, questions FROM usage_day WHERE subject_key = %s ORDER BY day",
                (self._usage_key(email),),
            ).fetchall()
        ]

    def _messages(
        self, conn: psycopg.Connection, conversation_id: uuid.UUID
    ) -> list[dict[str, Any]]:
        cited: dict[uuid.UUID, list[dict[str, Any]]] = {}
        for message_id, marker, unit_id, quote, translation in conn.execute(
            "SELECT c.message_id, c.marker, c.unit_id, c.quote, c.translation"
            " FROM message_citation c JOIN message m ON m.id = c.message_id"
            " WHERE m.conversation_id = %s ORDER BY c.message_id, c.position",
            (conversation_id,),
        ).fetchall():
            one = {"marker": marker, "source": unit_id, "quotation": quote}
            if translation:
                one["translation"] = translation
            cited.setdefault(message_id, []).append(one)
        shown: dict[uuid.UUID, list[dict[str, Any]]] = {}
        for message_id, marker, unit_id, role, heading, note in conn.execute(
            "SELECT s.message_id, s.marker, s.unit_id, s.role, w.heading, w.note"
            " FROM message_source s JOIN message m ON m.id = s.message_id"
            " JOIN source_shown w ON w.hash = s.shown"
            " WHERE m.conversation_id = %s ORDER BY s.message_id, s.position",
            (conversation_id,),
        ).fetchall():
            shown.setdefault(message_id, []).append(
                {"marker": marker, "source": unit_id, "heading": heading, "role": role, "as": note}
            )
        checked = {
            message_id: {
                "status": status,
                "faithful_to_its_sources": faithful,
                "unsupported": unsupported,
                "reason": reason,
                "checked_at": at,
                "checked_by": judge,
            }
            for message_id, judge, status, faithful, unsupported, reason, at in conn.execute(
                "SELECT j.message_id, j.judge_version, j.status, j.faithful, j.unsupported,"
                " j.reason, j.judged_at FROM message_judgement j"
                " JOIN message m ON m.id = j.message_id WHERE m.conversation_id = %s",
                (conversation_id,),
            ).fetchall()
        }
        out: list[dict[str, Any]] = []
        for row in conn.execute(
            "SELECT id, role, text, created_at, asked_as_of, kind, as_of, understood_as,"
            " situation, rated, answer_version, release, trace_id FROM message"
            " WHERE conversation_id = %s ORDER BY position",
            (conversation_id,),
        ).fetchall():
            (message_id, role, text, at, asked_as_of, kind, as_of, understood, situation) = row[:9]
            rated, version, release, trace_id = row[9:]
            if role == "user":
                one: dict[str, Any] = {"role": "question", "at": at, "text": text}
                if asked_as_of is not None:
                    one["asked_about_date"] = asked_as_of
            else:
                one = {
                    "role": "answer",
                    "at": at,
                    "text": text,
                    "kind": kind,
                    "rules_as_of": as_of,
                    "question_understood_as": understood,
                    "situation_understood": situation,
                    "you_found_it_helpful": rated,
                    "quoted_sources": cited.get(message_id, []),
                    "sources_shown_to_the_model": shown.get(message_id, []),
                    "automatic_check": checked.get(message_id),
                    "made_by": {"answer_version": version, "release": release},
                    "technical_record": trace_id,
                }
            out.append(one)
        return out
