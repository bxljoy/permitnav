"""Stored conversations (migrations 012 and 013; docs/DESIGN.md, "Step 4, the conversation
store").

For a signed-in person the server keeps the conversation: each question with its answer,
the citations the page shows, and every source the answer's model was shown, as shown.
PostgreSQL is the only place this text is kept; nothing here is traced or logged.

Every read and write names the person it is for (`user_id`, from the session, never from
the request's body): a conversation that is not theirs is, to them, one that does not exist.

The history a follow-on question is answered with is what is stored here, not what a client
sends along. A question that got no answer (a failed model call, the spend cap) is not
stored: it would otherwise be history for every later question. An answer is stored only if
its conversation still holds exactly the questions it was answered with: asked at the same
moment from two tabs, the second answer is given and not kept, so that what is stored can
always be judged again on what its model was really shown.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from permitnav import db, shadow
from permitnav.agent.intake import MAX_HISTORY_ACCEPTED
from permitnav.answering.answerer import Answer
from permitnav.evals.judge import Verdict
from permitnav.online import judge_item
from permitnav.retention import KEEP_DAYS
from permitnav.textless import Misconfigured

MAX_QUESTIONS = 100  # in one conversation; after that a new one is started
# Conversations one account keeps. All of them are listed, so none is ever stored out of
# its owner's sight and reach; at the limit one is deleted before another is started.
MAX_CONVERSATIONS = 200
# A click on an answer older than this is not put on its technical record: that record is
# deleted at KEEP_DAYS, and a score sent after it would stay behind alone.
SCORED_DAYS = KEEP_DAYS - 1
TITLE_CHARS = 80
CONNECT_TIMEOUT_S = 3  # a database that does not answer is given up on, not waited for
JUDGEMENTS = ("completed", "failed", "capped")  # what message_judgement.status accepts


class NotFound(Exception):
    """No such conversation, or it is somebody else's: the two are never told apart."""


class Full(Exception):
    """The conversation has as many questions as one may hold."""


class TooMany(Exception):
    """The account has as many conversations as one may keep."""


class Changed(Exception):
    """The conversation holds other turns than the page asking has on its screen."""


class _Moved(Exception):
    """The conversation holds another question than when this one was asked."""


@dataclass(frozen=True)
class Thread:
    """Where one question belongs: whose conversation, and what was asked in it before."""

    user_id: uuid.UUID
    id: uuid.UUID
    new: bool  # no row yet: made when its first answer is stored
    history: list[str] = field(default_factory=list)  # earlier questions, oldest first
    # How many messages the conversation held when this was read. An answer is stored
    # only if that is still so: its history is then exactly the stored questions before it.
    position: int = 0


@dataclass(frozen=True)
class Click:
    """What a click on "Helpful?" was to the stored answer it is on."""

    first: bool  # the answer had no click yet: this one is counted
    changed: bool  # it says something the answer did not say before (so also when first)
    # The answer's own technical record, to put the click on: None when the answer was not
    # traced, or is old enough for its record to have been deleted (a score sent after it
    # would be kept there on its own; permitnav.retention).
    trace_id: str | None


@dataclass(frozen=True)
class Summary:
    id: uuid.UUID
    title: str
    updated_at: datetime


@dataclass(frozen=True)
class StoredCitation:
    marker: str
    unit_id: str
    heading: str
    url: str
    authority: str
    dates: str
    quote: str
    translation: str
    version_id: int


@dataclass(frozen=True)
class StoredTurn:
    role: str  # user | assistant
    text: str
    at: datetime
    id: uuid.UUID | None = None
    asked_as_of: date | None = None  # a question's: the date the person chose, if any
    # An answer's own fields (None or empty for a question):
    kind: str | None = None
    as_of: date | None = None
    understood_as: str | None = None
    situation: dict[str, str] = field(default_factory=dict)
    trace_id: str | None = None
    rated: bool | None = None
    citations: list[StoredCitation] = field(default_factory=list)


@dataclass(frozen=True)
class Stored:
    id: uuid.UUID
    title: str
    turns: list[StoredTurn]


def enabled() -> bool:
    value = os.environ.get("CONVERSATION_STORE", "").strip().lower()
    if value in ("", "0", "false"):
        return False
    if value in ("1", "true"):
        return True
    raise Misconfigured(f"CONVERSATION_STORE must be 1, true, 0 or false: {value!r}")


def title_of(question: str) -> str:
    """A conversation is listed by its first question, on one line and cut to a length."""
    line = " ".join(_clean(question).split())
    return line if len(line) <= TITLE_CHARS else line[: TITLE_CHARS - 1].rstrip() + "…"


def source_note(role: str, dates: str) -> str:
    """The line under a source's heading, as a judge reads it (evals.judge._sources)."""
    return f"{role}; {dates}"


def dates_of(role: str, note: str) -> str:
    """The dates in a stored source's line: what `source_note` put after the role."""
    prefix = f"{role}; "
    return note[len(prefix) :] if note.startswith(prefix) else note


def shown_hash(heading: str, note: str, text: str) -> str:
    """The key of a source as shown: equal exactly when all three parts are."""
    material = json.dumps([heading, note, text], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def session_name(secret: str, conversation_id: uuid.UUID) -> str:
    """What a conversation is called in the technical records (Langfuse's session): made
    from its id with the server's secret, so the records group a conversation's questions
    without holding the id its text is stored under."""
    made = hmac.new(secret.encode(), b"conversation:" + conversation_id.bytes, hashlib.sha256)
    return made.hexdigest()[:32]


def _clean(text: str) -> str:
    return text.replace("\x00", "")  # PostgreSQL's text cannot hold it; nobody can see it


class Conversations:
    def __init__(
        self,
        database_url: str | None = None,
        connect: Callable[[], psycopg.Connection] | None = None,
    ) -> None:
        self._connect = connect or (
            lambda: psycopg.connect(
                database_url or db.database_url(), connect_timeout=CONNECT_TIMEOUT_S
            )
        )

    def thread(
        self, user_id: uuid.UUID, conversation_id: uuid.UUID | None, seen: int | None = None
    ) -> Thread:
        """Where the next question goes: a new conversation (no id given; nothing is
        stored until it has an answer), or this person's own with what was asked in it.

        `seen`: how many stored turns the page asking has on its screen, when it says. If
        the conversation holds another number (it was continued in another tab or on
        another device), the question is not answered: its answer would be built with
        questions the person is not looking at."""
        if conversation_id is None:
            with self._connect() as conn, conn.transaction():
                kept = conn.execute(
                    "SELECT count(*) FROM conversation WHERE user_id = %s", (user_id,)
                ).fetchone()
            if kept is not None and kept[0] >= MAX_CONVERSATIONS:
                raise TooMany
            return Thread(user_id, uuid.uuid4(), True)
        with self._connect() as conn, conn.transaction():
            rows = conn.execute(
                "SELECT m.role, m.text FROM conversation c LEFT JOIN message m"
                " ON m.conversation_id = c.id"
                " WHERE c.id = %s AND c.user_id = %s ORDER BY m.position",
                (conversation_id, user_id),
            ).fetchall()
        if not rows:
            raise NotFound
        messages = [row for row in rows if row[0] is not None]
        questions = [text for role, text in messages if role == "user"]
        if seen is not None and seen != len(messages):
            raise Changed
        if len(questions) >= MAX_QUESTIONS:
            raise Full
        return Thread(
            user_id, conversation_id, False, questions[-MAX_HISTORY_ACCEPTED:], len(messages)
        )

    def save(
        self,
        thread: Thread,
        question: str,
        answer: Answer,
        as_of: date,
        trace_id: str | None = None,
        answer_version: str | None = None,
        release: str | None = None,
        asked_at: datetime | None = None,
        asked_as_of: date | None = None,
    ) -> uuid.UUID | None:
        """Store a question and its answer, with the answer's citations and everything its
        model was shown. Returns the answer's id. None, and nothing stored, when the
        conversation is not as it was when the question was asked: deleted meanwhile (it is
        not brought back), or holding another question by now (this answer's history would
        no longer be the stored questions before it).

        `asked_at`: when the question arrived (default: now). `asked_as_of`: the date the
        person chose to ask about, if they chose one."""
        if answer.kind == "failed":
            raise ValueError("a failed answer is not stored")
        question = _clean(question)
        if answer.as_of is not None and answer.as_of != as_of:
            # The judge is told the answer's own date, and the row is to rebuild what the
            # judge read: one date for both, as the service asks and stores with one.
            raise ValueError("the answer was made for another date than the one stored with it")
        answer = replace(answer, text=_clean(answer.text))
        # What a judge is given for this answer, hashed: the same function the judges use,
        # on the texts as they are stored.
        context = shadow.context_hash(judge_item(answer, question, thread.history, "", trace_id))
        shown = []
        for source in answer.sources:
            note = source_note(source.role, source.dates)
            key = shown_hash(source.heading, note, source.text)
            shown.append((key, source.heading, note, source.text))
        try:
            versions = (answer_version, release)
            asked = (asked_at, asked_as_of)
            return self._store(
                thread, question, answer, as_of, trace_id, versions, asked, context, shown
            )
        except _Moved:
            return None

    def _store(
        self,
        thread: Thread,
        question: str,
        answer: Answer,
        as_of: date,
        trace_id: str | None,
        versions: tuple[str | None, str | None],  # the answer's, and the release
        asked: tuple[datetime | None, date | None],  # when, and about which date if chosen
        context: str,
        shown: list[tuple[str, str, str, str]],
    ) -> uuid.UUID | None:
        with self._connect() as conn, conn.transaction():
            if thread.new:
                # Not when the person has deleted all their conversations since the
                # question was asked (or their account): what they deleted stays deleted.
                # The account's row is held (shared) while this is stored, so a "delete
                # all" at the same moment either sees this conversation and removes it, or
                # is seen here first.
                allowed = conn.execute(
                    "SELECT 1 FROM app_user WHERE id = %s AND (conversations_deleted_at IS NULL"
                    " OR conversations_deleted_at < coalesce(%s, now())) FOR SHARE",
                    (thread.user_id, asked[0]),
                ).fetchone()
                if allowed is None:
                    return None
                conn.execute(
                    "INSERT INTO conversation (id, user_id, title) VALUES (%s, %s, %s)",
                    (thread.id, thread.user_id, title_of(question)),
                )
                position = 0
            else:
                # Locked: two questions asked at once in one conversation take their turns.
                held = conn.execute(
                    "UPDATE conversation SET updated_at = now() WHERE id = %s AND user_id = %s",
                    (thread.id, thread.user_id),
                ).rowcount
                if not held:
                    return None
                row = conn.execute(
                    "SELECT count(*) FROM message WHERE conversation_id = %s", (thread.id,)
                ).fetchone()
                position = row[0] if row else 0
                if position != thread.position:
                    raise _Moved  # undoes the touch of `updated_at` above
            conn.execute(
                "INSERT INTO message (conversation_id, position, role, text, created_at,"
                " asked_as_of) VALUES (%s, %s, 'user', %s, coalesce(%s, now()), %s)",
                (thread.id, position, question, *asked),
            )
            intake = answer.intake
            row = conn.execute(
                "INSERT INTO message (conversation_id, position, role, text, kind, as_of,"
                " answer_version, release, trace_id, understood_as, context_hash, situation)"
                " VALUES (%s, %s, 'assistant', %s, %s, %s, %s, %s, %s, %s, %s, %s)"
                " RETURNING id",
                (
                    thread.id,
                    position + 1,
                    answer.text,
                    answer.kind,
                    as_of,
                    *versions,
                    trace_id,
                    _clean(intake.question) if intake and intake.rewritten else None,
                    context,
                    Jsonb({k: _clean(v) for k, v in intake.situation.items()})
                    if intake and intake.situation
                    else None,
                ),
            ).fetchone()
            assert row is not None
            message_id: uuid.UUID = row[0]
            for at, citation in enumerate(answer.citations):
                if citation.version_id is None:
                    raise ValueError("a citation without the wording it cites")
                conn.execute(
                    "INSERT INTO message_citation (message_id, position, marker, unit_id,"
                    " version_id, quote, translation) VALUES (%s, %s, %s, %s, %s, %s, %s)",
                    (
                        message_id,
                        at,
                        citation.marker,
                        citation.unit_id,
                        citation.version_id,
                        _clean(citation.quote),
                        _clean(citation.translation),
                    ),
                )
            # In one order whoever writes: two answers shown the same sources must not
            # each wait for a row the other has just written.
            for key, heading, note, text in sorted(set(shown)):
                conn.execute(
                    "INSERT INTO source_shown (hash, heading, note, text) VALUES (%s, %s, %s, %s)"
                    " ON CONFLICT (hash) DO NOTHING",
                    (key, heading, note, text),
                )
            for at, (source, (key, *_)) in enumerate(zip(answer.sources, shown, strict=True)):
                conn.execute(
                    "INSERT INTO message_source (message_id, position, marker, unit_id,"
                    " version_id, role, annotated, shown) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        message_id,
                        at,
                        source.marker,
                        source.unit_id,
                        source.version_id,
                        source.role,
                        source.shown is not None,
                        key,
                    ),
                )
        return message_id

    def listed(self, user_id: uuid.UUID) -> list[Summary]:
        with self._connect() as conn, conn.transaction():
            rows = conn.execute(
                "SELECT id, title, updated_at FROM conversation WHERE user_id = %s"
                " ORDER BY updated_at DESC, id LIMIT %s",
                (user_id, 2 * MAX_CONVERSATIONS),  # all of them: the limit is on keeping
            ).fetchall()
        return [Summary(*row) for row in rows]

    def open(self, user_id: uuid.UUID, conversation_id: uuid.UUID) -> Stored:
        """A person's own conversation as the page showed it: each answer with the sources
        under the headings and dates it had then, not as the corpus words them now."""
        with self._connect() as conn:
            # One view of the database for the three reads: a conversation deleted
            # meanwhile is there whole or not at all, never without its answers' sources.
            conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
            return self._open(conn, user_id, conversation_id)

    def _open(
        self, conn: psycopg.Connection, user_id: uuid.UUID, conversation_id: uuid.UUID
    ) -> Stored:
        with conn.transaction():
            found = conn.execute(
                "SELECT title FROM conversation WHERE id = %s AND user_id = %s",
                (conversation_id, user_id),
            ).fetchone()
            if found is None:
                raise NotFound
            messages = conn.execute(
                "SELECT id, role, text, created_at, kind, as_of, understood_as, situation,"
                " trace_id, rated, asked_as_of FROM message WHERE conversation_id = %s"
                " ORDER BY position",
                (conversation_id,),
            ).fetchall()
            cited = conn.execute(
                "SELECT c.message_id, c.marker, c.unit_id, coalesce(h.heading, u.heading), u.url,"
                " u.authority, s.role, h.note, c.quote, c.translation, c.version_id"
                " FROM message_citation c"
                " JOIN message m ON m.id = c.message_id"
                " JOIN unit u ON u.id = c.unit_id"
                " LEFT JOIN message_source s ON s.message_id = c.message_id"
                "  AND s.marker = c.marker"
                " LEFT JOIN source_shown h ON h.hash = s.shown"
                " WHERE m.conversation_id = %s ORDER BY c.message_id, c.position",
                (conversation_id,),
            ).fetchall()
        citations: dict[uuid.UUID, list[StoredCitation]] = {}
        for (
            message,
            marker,
            unit,
            heading,
            url,
            authority,
            role,
            note,
            quote,
            translation,
            v,
        ) in cited:
            dates = dates_of(role, note) if role is not None and note is not None else ""
            citations.setdefault(message, []).append(
                StoredCitation(marker, unit, heading, url, authority, dates, quote, translation, v)
            )
        turns = []
        for (
            message,
            role,
            text,
            at,
            kind,
            as_of,
            understood,
            situation,
            trace,
            rated,
            asked,
        ) in messages:
            turns.append(
                StoredTurn(
                    role=role,
                    text=text,
                    at=at,
                    id=message,
                    asked_as_of=asked,
                    kind=kind,
                    as_of=as_of,
                    understood_as=understood,
                    situation=dict(situation or {}),
                    trace_id=trace,
                    rated=rated,
                    citations=citations.get(message, []),
                )
            )
        return Stored(conversation_id, found[0], turns)

    def delete(self, user_id: uuid.UUID, conversation_id: uuid.UUID) -> bool:
        """Remove a person's own conversation and everything said in it; False when there
        is none. What stays is that it was deleted (an id, for purging a restored backup)."""
        with self._connect() as conn, conn.transaction():
            gone = conn.execute(
                "DELETE FROM conversation WHERE id = %s AND user_id = %s",
                (conversation_id, user_id),
            ).rowcount
            if gone:
                conn.execute(
                    "INSERT INTO deletion_record (kind, id) VALUES ('conversation', %s)"
                    " ON CONFLICT DO NOTHING",
                    (conversation_id,),
                )
        return bool(gone)

    def delete_all(self, user_id: uuid.UUID) -> int:
        """Remove every conversation of a person's, as `delete` removes one; returns how
        many there were. The moment is kept: an answer still being written for a question
        asked before it is not stored afterwards (`_store`)."""
        with self._connect() as conn, conn.transaction():
            conn.execute(
                "UPDATE app_user SET conversations_deleted_at = clock_timestamp() WHERE id = %s",
                (user_id,),
            )
            conn.execute(
                "INSERT INTO deletion_record (kind, id) SELECT 'conversation', id"
                " FROM conversation WHERE user_id = %s ON CONFLICT DO NOTHING",
                (user_id,),
            )
            return conn.execute("DELETE FROM conversation WHERE user_id = %s", (user_id,)).rowcount

    def judged(
        self, trace_id: str | None, judge_version: str | None, status: str, verdict: Any = None
    ) -> None:
        """What the live judge made of a stored answer (found by its trace). Its words
        quote the answer, so they are kept here with it and nowhere else. An answer that is
        not stored (asked with an access token, or deleted since) gets nothing."""
        if not trace_id or status not in JUDGEMENTS:
            return
        read = isinstance(verdict, Verdict) and status == "completed"
        faithful = verdict.faithful if read else None
        if status == "completed" and faithful is None:
            return  # no verdict to keep
        with self._connect() as conn, conn.transaction():
            conn.execute(
                "INSERT INTO message_judgement (message_id, judge_version, status, faithful,"
                " unsupported, reason) SELECT id, %s, %s, %s, %s, %s FROM message"
                " WHERE trace_id = %s AND role = 'assistant'"
                " ON CONFLICT (message_id) DO NOTHING",
                (
                    judge_version or "",
                    status,
                    faithful,
                    Jsonb([_clean(str(u)) for u in verdict.unsupported] if read else []),
                    _clean(verdict.reason) if read else "",
                    trace_id,
                ),
            )

    def traced(self, conversation_id: uuid.UUID, trace_id: str | None) -> None:
        """Note that this technical record is of a question asked in this stored
        conversation, whatever comes of the question (declined, failed, not saved: then no
        stored answer names it). When the conversation is deleted, the record is found by
        this and deleted too (migration 017, permitnav.retention). If the conversation was
        deleted between the question's arrival and now, the record goes on the list of
        records to delete at once: nothing would find it later."""
        if not trace_id:
            return
        with self._connect() as conn, conn.transaction():
            noted = conn.execute(
                "INSERT INTO conversation_trace (trace_id, conversation_id)"
                " SELECT %s, id FROM conversation WHERE id = %s FOR KEY SHARE"
                " ON CONFLICT DO NOTHING",
                (trace_id, conversation_id),
            )
            if noted.rowcount:
                return
            there = conn.execute(
                "SELECT 1 FROM conversation WHERE id = %s", (conversation_id,)
            ).fetchone()
            if there is None:
                conn.execute(
                    "INSERT INTO trace_removal (trace_id) VALUES (%s) ON CONFLICT DO NOTHING",
                    (trace_id,),
                )

    def rate(self, user_id: uuid.UUID, message_id: uuid.UUID, helpful: bool) -> Click | None:
        """Keep a person's click with their own stored answer, so the page shows it again,
        and say what the click was to that answer: its first, a change, or the same again.
        None when it is not an answer of theirs (another's, a question, deleted): then
        nothing is kept. One click at a time per answer (the row is held), so two sent at
        once cannot both be the first."""
        with self._connect() as conn, conn.transaction():
            row = conn.execute(
                "UPDATE message m SET rated = %s FROM ("
                "  SELECT id, rated, trace_id,"
                "    created_at > now() - make_interval(days => %s) AS young"
                "  FROM message WHERE id = %s AND role = 'assistant' AND conversation_id IN"
                "    (SELECT id FROM conversation WHERE user_id = %s) FOR UPDATE"
                ") was WHERE m.id = was.id RETURNING was.rated, was.trace_id, was.young",
                (helpful, SCORED_DAYS, message_id, user_id),
            ).fetchone()
        if row is None:
            return None
        before, trace_id, young = row
        return Click(before is None, before != helpful, trace_id if young else None)
