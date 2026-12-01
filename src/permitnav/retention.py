"""How long Langfuse keeps its records of this site's questions (docs/DESIGN.md, "How long
Langfuse keeps its records").

Langfuse gets no question or answer text from ordinary use (permitnav.tracing): timings,
models, sizes, cost, which passages were found, the kind of answer, the check's verdict.
On the plan in use it never removes anything by itself; it only stops showing records
after 30 days, and past that they can no longer even be listed to be deleted. So the
records are removed from here, by rule, while they can still be found:

- **By age.** Every record of the production site older than `KEEP_DAYS` (21) is deleted
  (`prune`, run every night): the traces, and any score left without its trace (a click
  on "Helpful?" that came after its trace had gone). Records can be listed from 29 days
  back, so eight nights may fail before a record is lost to this.
- **With what it belonged to.** When a stored answer or a conversation is deleted, the
  records of its questions are deleted too, without waiting for their age: triggers put
  the trace ids on a list (`trace_removal`, migration 017) and `flush` works the list off.
- **Never the kept ones.** The records named in `trace_kept` (the shadow-judge
  comparison's: the maintainer's own questions, asked for that purpose) are evaluation
  material and exempt from every rule here. That list is read before anything is deleted,
  and it must be the very list this site says it keeps (`LANGFUSE_KEPT`: how many, and a
  digest of their ids): if it cannot be read, or is another list (empty, shorter, a wrong
  database's, one restored from before it was filled), or the site has not said, nothing
  is deleted at all. Records of anything but the production site (made on a developer's
  machine) are not touched either.

Only the production site deletes (PERMITNAV_ENV): a developer's machine holds the same
keys and another database, whose lists say nothing about the site's. Deleting at Langfuse
is asynchronous there (minutes). Nothing here logs more than counts and fixed wordings.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import certifi
import psycopg

from permitnav import db

log = logging.getLogger("permitnav.retention")

KEEP_DAYS = 21  # a production record older than this is deleted
LISTABLE_DAYS = 30  # the plan's limit: older records can no longer be listed, so not deleted
MARGIN_DAYS = 1  # not asked for right at the limit, where the answer may already be "nothing"
PRODUCTION = "production"  # the environment the site's own records carry (permitnav.tracing)
# A trace that says production beside something else, or nothing ("default" is Langfuse's
# word for nothing), may be the site's: not deleted, and said, so that a person looks.
UNSURE = frozenset({PRODUCTION, "", "default"})
PAGE = 1000  # observations per request
SCORE_PAGE = 100  # scores per request: the most Langfuse gives
MAX_PAGES = 500  # of one listing: more than that is a listing that does not end
BATCH = 100  # trace ids per delete request
PAUSE_S = 2.2  # between requests: the plan allows 30 a minute
PRUNE_BUDGET_S = 30 * 60  # a night's run stops by itself: the refresh waits behind it
FLUSH_BUDGET_S = 5 * 60
QUEUE_DAYS = 35  # a queued id older than this names a record that can no longer be found
LANGFUSE_EU = "https://cloud.langfuse.com"
TIMEOUT_S = 60

# (method, url, body, headers) -> (status, body)
Fetch = Callable[[str, str, bytes | None, dict[str, str]], tuple[int, bytes]]


class RetentionError(Exception):
    """Langfuse could not be asked, or refused, or nothing may be deleted as things stand.
    A fixed wording, never Langfuse's own words."""


def _fetch(method: str, url: str, body: bytes | None, headers: dict[str, str]) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)  # noqa: S310
    context = ssl.create_default_context(cafile=certifi.where())
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S, context=context) as response:  # noqa: S310
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def _stamp(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _within(said: object, start: datetime, end: datetime) -> bool:
    """Whether a row's own time lies in the span that was asked for. What is deleted is
    decided by this, not by trusting that the listing kept to the span."""
    if not isinstance(said, str):
        return False
    try:
        at = datetime.fromisoformat(said.replace("Z", "+00:00"))
    except ValueError:
        return False
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    return start.replace(microsecond=0) <= at <= end


def pin(trace_ids: set[str] | list[str]) -> str:
    """A list of kept records as one word: how many, and a digest of their ids (which
    gives none of them away). `none` for the empty list. What LANGFUSE_KEPT is set to."""
    if not trace_ids:
        return "none"
    ids = sorted(set(trace_ids))
    return f"{len(ids)}:{hashlib.sha256(chr(10).join(ids).encode()).hexdigest()}"


@dataclass(frozen=True)
class Score:
    id: str
    trace: str | None  # the trace it is a score of; None: of something else, or not said
    environment: str | None


class Langfuse:
    """What is asked of Langfuse's own API: which traces have observations in a span of
    time, which scores were given in it, and delete these traces, or this score."""

    def __init__(
        self,
        public_key: str,
        secret_key: str,
        host: str = LANGFUSE_EU,
        fetch: Fetch = _fetch,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        token = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
        self._headers = {"Authorization": f"Basic {token}"}
        self._host = host.rstrip("/")
        self._fetch = fetch
        self._sleep = sleep
        self._clock = clock
        self._until: float | None = None

    def within(self, seconds: float) -> None:
        """Nothing more is asked once this much time has passed: the run fails, saying so,
        and what it did not reach is the next run's."""
        self._until = self._clock() + seconds

    def _call(self, method: str, path: str, body: bytes | None = None) -> dict:
        headers = dict(self._headers)
        if body is not None:
            headers["Content-Type"] = "application/json"
        for _ in range(6):
            if self._until is not None and self._clock() >= self._until:
                raise RetentionError("out of time; the rest is left for the next run")
            try:
                status, raw = self._fetch(method, f"{self._host}/api/public/{path}", body, headers)
            except Exception as error:  # a timeout, no route
                raise RetentionError(
                    f"Langfuse could not be reached ({type(error).__name__})"
                ) from None
            self._sleep(PAUSE_S)
            if status == 429:  # asked too fast: wait as long as it says, within reason
                try:
                    wait = float(json.loads(raw)["details"]["retryAfterSeconds"])
                except Exception:
                    wait = 30.0
                self._sleep(min(90.0, max(0.0, wait) + 1))
                continue
            if status not in (200, 201, 202):
                raise RetentionError(f"Langfuse answered HTTP {status}")
            try:
                reply = json.loads(raw) if raw else {}
            except ValueError:
                raise RetentionError("Langfuse's answer could not be read") from None
            if not isinstance(reply, dict):
                raise RetentionError("Langfuse's answer could not be read")
            return reply
        raise RetentionError("Langfuse kept answering that it was asked too fast")

    def _pages(self, path: str, query: dict[str, str | int]) -> list[dict]:
        """Every row of a listing, page after page. A listing that does not end (the same
        page offered again, or more pages than any listing here has) is an error, not a
        night spent asking."""
        rows: list[dict] = []
        seen: set[str] = set()
        cursor = ""
        for _ in range(MAX_PAGES):
            asked = dict(query, cursor=cursor) if cursor else query
            reply = self._call("GET", f"{path}?" + urllib.parse.urlencode(asked))
            page, meta = reply.get("data"), reply.get("meta") or {}
            if (
                not isinstance(page, list)
                or not isinstance(meta, dict)
                or not all(isinstance(row, dict) for row in page)
            ):
                raise RetentionError("Langfuse's answer could not be read")
            rows += page
            cursor = meta.get("cursor") or ""
            if not cursor:
                return rows
            if not isinstance(cursor, str) or cursor in seen:
                raise RetentionError("Langfuse's listing did not come to an end")
            seen.add(cursor)
        raise RetentionError("Langfuse's listing did not come to an end")

    def traces(self, start: datetime, end: datetime) -> dict[str, set[str]]:
        """Every trace with an observation that began in [start, end), with every
        environment its observations carry ("" for an observation that carries none)."""
        found: dict[str, set[str]] = {}
        query: dict[str, str | int] = {
            "fromStartTime": _stamp(start),
            "toStartTime": _stamp(end),
            "fields": "core,basic",
            "limit": PAGE,
        }
        for row in self._pages("v2/observations", query):
            if not _within(row.get("startTime"), start, end):
                raise RetentionError("Langfuse listed a record outside the days asked for")
            trace = row.get("traceId")
            if isinstance(trace, str) and trace:
                environment = row.get("environment")
                found.setdefault(trace, set()).add(
                    environment if isinstance(environment, str) else ""
                )
        return found

    def scores(self, start: datetime, end: datetime) -> list[Score]:
        """Every score given in [start, end)."""
        query: dict[str, str | int] = {
            "fromTimestamp": _stamp(start),
            "toTimestamp": _stamp(end),
            "fields": "core,subject",
            "limit": SCORE_PAGE,
        }
        found = []
        for row in self._pages("v3/scores", query):
            if not _within(row.get("timestamp"), start, end):
                raise RetentionError("Langfuse listed a record outside the days asked for")
            subject, environment = row.get("subject"), row.get("environment")
            trace = None
            if isinstance(subject, dict) and subject.get("kind") == "trace":
                trace = subject.get("id") if isinstance(subject.get("id"), str) else None
            if isinstance(row.get("id"), str) and row["id"]:
                found.append(
                    Score(row["id"], trace, environment if isinstance(environment, str) else None)
                )
        return found

    def delete(self, trace_ids: list[str]) -> None:
        for at in range(0, len(trace_ids), BATCH):
            batch = trace_ids[at : at + BATCH]
            self._call("DELETE", "traces", json.dumps({"traceIds": batch}).encode())

    def delete_score(self, score_id: str) -> None:
        self._call("DELETE", "scores/" + urllib.parse.quote(score_id, safe=""))


@dataclass(frozen=True)
class Pruned:
    listed: int  # traces found in the span looked at
    old: int  # of them, production records older than they are kept
    kept: int  # of those, exempt
    deleted: int  # deleted by age (or, on a dry run, that would be)
    queued: int  # deleted because what they belonged to was (or would be)
    scores: int  # scores left without their trace, deleted (or that would be)
    unsure: int  # traces not plainly the site's nor plainly not: left, and said
    exempt: int  # how many records the kept list names


def sweep(conn: psycopg.Connection) -> int:
    """The lists kept here for this, emptied of what is too old to name a record that
    still exists. Run by the service whether or not it deletes at Langfuse. Returns how
    many ids left the list of records to delete without Langfuse having taken them:
    something kept that list from being worked off for five weeks."""
    unasked = conn.execute(
        "DELETE FROM trace_removal WHERE requested_at < now() - make_interval(days => %s)",
        (QUEUE_DAYS,),
    ).rowcount
    conn.execute(
        "DELETE FROM conversation_trace WHERE created_at < now() - make_interval(days => %s)",
        (LISTABLE_DAYS,),
    )
    return unasked


class Retention:
    def __init__(
        self,
        langfuse: Langfuse,
        connect: Callable[[], psycopg.Connection] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        kept: str | None = None,
    ) -> None:
        """`kept`: what this site says it keeps for ever, as `pin` writes it (how many
        records, and a digest of their ids; `none` for none). Said outside the database,
        so that a database with another list, or none, is seen for what it is."""
        self._langfuse = langfuse
        self._connect = connect or db.connect
        self._now = now
        self._pin = kept

    def kept(self) -> set[str]:
        """The records never deleted (`trace_kept`). Read from the database before every
        deletion. If it cannot be read nothing is deleted (the error goes up); neither if
        the site has not said what it keeps, nor if the list read is not that list: empty,
        shorter or other is what a wrong database, or one restored from before the list was
        filled, looks like."""
        with self._connect() as conn:
            kept = {row[0] for row in conn.execute("SELECT trace_id FROM trace_kept").fetchall()}
        if self._pin is None:
            raise RetentionError(
                "this site has not said which records it keeps: nothing is deleted"
                " (infra/README.md)"
            )
        if pin(kept) != self._pin:
            raise RetentionError(
                f"the list of records to keep ({len(kept)}) is not the one this site says it"
                " keeps: nothing is deleted (infra/README.md)"
            )
        return kept

    def flush(self, dry_run: bool = False) -> int:
        """Delete at Langfuse the records of what was deleted here; how many. An id stays
        on the list until Langfuse has taken the request for it: a hundred at a time, and a
        refusal of one hundred does not hold up the others (it is raised at the end)."""
        with self._connect() as conn:
            waiting = [
                row[0]
                for row in conn.execute(
                    "SELECT trace_id FROM trace_removal ORDER BY requested_at LIMIT 5000"
                ).fetchall()
            ]
        if not waiting:
            return 0
        kept = self.kept()  # before anything is deleted, every time
        wanted = [one for one in waiting if one not in kept]
        if dry_run:
            return len(wanted)
        self._langfuse.within(FLUSH_BUDGET_S)
        done = [one for one in waiting if one in kept]  # never asked for: just taken off
        failed: RetentionError | None = None
        asked = 0
        for at in range(0, len(wanted), BATCH):
            batch = wanted[at : at + BATCH]
            try:
                self._langfuse.delete(batch)
            except RetentionError as error:
                failed = error
                continue
            asked += len(batch)
            with self._connect() as conn, conn.transaction():
                conn.execute("DELETE FROM trace_removal WHERE trace_id = ANY(%s)", (batch,))
        if done:
            with self._connect() as conn, conn.transaction():
                conn.execute("DELETE FROM trace_removal WHERE trace_id = ANY(%s)", (done,))
        if failed is not None:
            raise failed
        return asked

    def prune(self, days: int = KEEP_DAYS, dry_run: bool = False) -> Pruned:
        """Delete the production records older than `days`, and those of what was deleted
        here. The exempt ones are never deleted. A day at a time, the oldest first, so that
        a failure part of the way leaves the older days done and the rest for the next
        night; and a failure of the list of deleted answers does not stop the rule of age,
        whose records cannot wait."""
        if days < 1 or days >= LISTABLE_DAYS - MARGIN_DAYS:
            raise ValueError("records can be kept between 1 and 28 days")
        kept = self.kept()  # first: without it, nothing is deleted
        failed: Exception | None = None
        queued = 0
        try:
            queued = self.flush(dry_run)
        except Exception as error:
            failed = error
        self._langfuse.within(PRUNE_BUDGET_S)
        now = self._now()
        oldest = now - timedelta(days=LISTABLE_DAYS - MARGIN_DAYS)
        newest = now - timedelta(days=days)
        listed = old = exempt = deleted = unsure = 0
        seen: set[str] = set()
        start = oldest
        while start < newest:
            end = min(start + timedelta(days=1), newest)
            found = self._langfuse.traces(start, end)
            listed += len(found)
            seen |= found.keys()
            # The site's own, and nothing else: every observation says production. One
            # that says two things, or nothing, is left where it is and said.
            ours = [one for one, said in found.items() if said == {PRODUCTION}]
            unsure += sum(1 for said in found.values() if said & UNSURE) - len(ours)
            old += len(ours)
            going = [one for one in ours if one not in kept]
            exempt += len(ours) - len(going)
            if going and not dry_run:
                self._langfuse.delete(going)
            deleted += len(going)
            start = end
        # A trace takes its scores with it. What is left is a score given after its trace
        # had gone: the site's, of a trace not kept and not found above.
        orphans = [
            score.id
            for score in self._langfuse.scores(oldest, newest)
            if score.environment == PRODUCTION
            and score.trace is not None
            and score.trace not in kept
            and score.trace not in seen
        ]
        if not dry_run:
            for one in orphans:
                self._langfuse.delete_score(one)
        if failed is not None:
            raise failed
        return Pruned(listed, old, exempt, deleted, queued, len(orphans), unsure, len(kept))


def production() -> bool:
    return os.environ.get("PERMITNAV_ENV", "").strip() == PRODUCTION


def for_service(connect: Callable[[], psycopg.Connection] | None = None) -> Retention | None:
    """What the running service deletes with: on the production site only. Anywhere else
    the same keys reach the site's records, and this database's lists say nothing of them."""
    return from_environment(connect) if production() else None


def from_environment(connect: Callable[[], psycopg.Connection] | None = None) -> Retention | None:
    """Over the Langfuse project the site's records go to; None where there is none."""
    public = os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip()
    secret = os.environ.get("LANGFUSE_SECRET_KEY", "").strip()
    if not public or not secret:
        return None
    host = os.environ.get("LANGFUSE_HOST", "").strip() or LANGFUSE_EU
    return Retention(
        Langfuse(public, secret, host),
        connect,
        kept=os.environ.get("LANGFUSE_KEPT", "").strip() or None,
    )
