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
from permitnav.auth.identity import UNCONFIRMED, IdentityError
from permitnav.textless import plain  # its message is fixed wording: kept in logs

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


@plain
class Unfinished(Exception):
    """A deletion that was asked for and is not complete: the account is still here and
    marked, and `Account.finish_pending` will complete it. Its message is a fixed reason
    or the name of an error's type: nothing of the person."""


@plain
class Unsure(Exception):
    """A deletion was asked for and it is not known whether it was even written down (the
    database went away as the mark was being committed, and could not be asked again).
    Either nothing happened, or the account is marked and will be deleted: the person must
    be told neither."""


def remove(
    conn: psycopg.Connection, user_id: uuid.UUID, marked: bool = False
) -> tuple[str, str] | None:
    """Delete an account's row and everything it owns, in the caller's transaction, and
    record that it was deleted. Returns the sign-in service's name and its id for the
    person (needed to remove the account there); None when there is no such account.
    `marked`: only an account that is still marked for deletion once its row is held (the
    mark may have been taken off since the caller looked)."""
    still = " AND deletion_requested_at IS NOT NULL" if marked else ""
    row = conn.execute(
        "SELECT issuer, subject FROM app_user WHERE id = %s" + still + " FOR UPDATE",  # noqa: S608
        (user_id,),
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
        and raises IdentityError when it did not.

        Two systems cannot be changed in one step, so the request is written down first:
        1. The account is marked as being deleted, and that is committed.
        2. Its rows are deleted and the sign-in service is asked to remove its account,
           inside one transaction that is committed only when the service has.

        What can go wrong, and where it leaves things:
        - The service certainly did not remove its account (it refused, or could not be
          asked): the rows come back, the mark is taken off, IdentityError. Nothing was
          deleted anywhere; the person is told so and can ask again.
        - It is not known whether the service removed it (no answer came), or it did and
          the commit here failed, or the process died in between: the rows are still here
          and the mark stays. `finish_pending` completes such a deletion by itself (asking
          the service again does no harm: already gone counts as removed). The person
          asking again, or signing in again, completes it too.
        The second case is raised as `Unfinished`. No path leaves an account here that
        nothing will remove, or a deletion reported as not having happened that later
        happens."""
        # The mark is this request's own moment: only the request that set a mark may take
        # it off again, and a mark an earlier, unfinished request left is never taken off.
        stamp = self._now()
        try:
            with self._connect() as conn, conn.transaction():
                mine = conn.execute(
                    "UPDATE app_user SET deletion_requested_at = %s WHERE id = %s"
                    " AND deletion_requested_at IS NULL",
                    (stamp, user_id),
                ).rowcount
                if not mine:
                    there = conn.execute(
                        "SELECT 1 FROM app_user WHERE id = %s", (user_id,)
                    ).fetchone()
                    if there is None:
                        return False
        except Exception as error:
            # Perhaps committed, perhaps not: taken off again if it can be (then nothing
            # happened); if not even that is known, say so.
            if not self._unmark(user_id, stamp):
                raise Unsure(type(error).__name__) from error
            raise
        try:
            return self._remove(user_id, at_provider)
        except IdentityError as error:
            # Certainly not removed there. If the mark is this request's and comes off,
            # nothing is deleted and nothing is pending. A mark from an earlier request
            # that did not finish stays: that deletion is still owed.
            if error.reason != UNCONFIRMED and mine and self._unmark(user_id, stamp):
                raise
            raise Unfinished(error.reason) from None
        except Exception as error:
            raise Unfinished(type(error).__name__) from error

    def _unmark(self, user_id: uuid.UUID, stamp: datetime) -> bool:
        """Take this request's own mark off; False when that could not be done."""
        try:
            with self._connect() as conn, conn.transaction():
                conn.execute(
                    "UPDATE app_user SET deletion_requested_at = NULL WHERE id = %s"
                    " AND deletion_requested_at = %s",
                    (user_id, stamp),
                )
            return True
        except Exception:
            return False

    def _remove(self, user_id: uuid.UUID, at_provider: Callable[[str, str], None] | None) -> bool:
        with self._connect() as conn, conn.transaction():
            who = remove(conn, user_id, marked=True)
            if who is None:
                return False  # removed meanwhile, or no longer asked for
            if at_provider is not None:
                # Last, and inside the transaction: unless the sign-in service has removed
                # its account, nothing above is kept.
                at_provider(*who)
        return True

    def finish_pending(
        self,
        at_provider: Callable[[str, str], None] | None = None,
        older_than_s: float = 120.0,
        prepare: Callable[[], None] | None = None,
    ) -> tuple[int, int]:
        """Complete the deletions that were asked for and did not finish (see `delete`).
        Returns how many were completed and how many are still waiting (the sign-in
        service could not be asked just now: tried again at the next call). `older_than_s`
        leaves alone a deletion that is still under way. `prepare`: called once when there
        is anything to do (the sign-in service's credential, got ahead)."""
        with self._connect() as conn:
            waiting = [
                row[0]
                for row in conn.execute(
                    "SELECT id FROM app_user WHERE deletion_requested_at IS NOT NULL"
                    " AND deletion_requested_at < now() - make_interval(secs => %s)"
                    " ORDER BY deletion_requested_at",
                    (older_than_s,),
                ).fetchall()
            ]
        if waiting and prepare is not None:
            try:
                prepare()  # once, before any row is held: without it none can be asked
            except IdentityError:
                return 0, len(waiting)
        done = 0
        for user_id in waiting:
            try:
                done += self._remove(user_id, at_provider)
            except IdentityError:
                continue  # still marked: the next call tries again
        return done, len(waiting) - done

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
            "questions_per_day": self._usage(conn, email, created),
            # What the operator read or looked up of the person's: when, and for which of
            # the purposes the notice gives (a whole conversation, one answer, or neither:
            # a look-up of the account's conversations, or a copy made for the person).
            # The operator's own note of the reason is not here.
            "read_by_the_operator": [
                {"at": at, "purpose": purpose, "conversation": conversation, "answer": message}
                for at, purpose, conversation, message in conn.execute(
                    # By the account, not through the conversation: a reading stays listed
                    # after the conversation that was read is deleted.
                    "SELECT at, purpose, conversation_id, message_id FROM content_access"
                    " WHERE user_id = %s ORDER BY at, id",
                    (user_id,),
                ).fetchall()
            ],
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
                # Questions asked in it that left no stored answer (declined, failed):
                # the identifiers of their technical records, kept until those are deleted.
                "technical_records_of_questions_without_a_stored_answer": [
                    row[0]
                    for row in conn.execute(
                        "SELECT t.trace_id FROM conversation_trace t WHERE t.conversation_id = %s"
                        " AND NOT EXISTS (SELECT 1 FROM message m WHERE m.trace_id = t.trace_id)"
                        " ORDER BY t.created_at",
                        (conversation_id,),
                    ).fetchall()
                ],
            }
            yield ("," if index else "") + "\n" + _json(one)
        yield "\n ]\n}\n"

    def _usage(self, conn: psycopg.Connection, email: str, since: datetime) -> list[dict[str, Any]]:
        """The days' counts under the address's key, from the day this account was made:
        counts are kept by address and outlast a deleted account for 35 days, and an
        address can change hands, so earlier days may be somebody else's."""
        if self._usage_key is None:
            return []
        return [
            {"day": day, "questions": questions}
            for day, questions in conn.execute(
                "SELECT day, questions FROM usage_day WHERE subject_key = %s"
                " AND day >= (%s AT TIME ZONE 'Europe/Stockholm')::date ORDER BY day",
                (self._usage_key(email), since),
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
