"""How long Langfuse keeps its records of this site's questions (docs/DESIGN.md, "How long
Langfuse keeps its records").

Langfuse gets no question or answer text from ordinary use (permitnav.tracing): timings,
models, sizes, cost, which passages were found, the kind of answer, the check's verdict.
On the plan in use it never removes anything by itself; it only stops showing records
after 30 days, and past that they can no longer even be listed to be deleted. So the
records are removed from here, by rule, while they can still be found:

- **By age.** Every record of the production site older than `KEEP_DAYS` (21) is deleted
  (`prune`, run every night). The nine days between that and the 30 at which a record can
  no longer be listed are the margin for nights on which this did not run.
- **With the answer.** When a stored answer is deleted (a conversation, all of them, an
  account), its record is deleted too, without waiting for its age: a trigger puts its
  trace id on a list (`trace_removal`, migration 017) and `flush` works the list off.
- **Never the kept ones.** The records of the shadow-judge comparison (`judge_shadow`, the
  maintainer's own questions, asked for that purpose) are evaluation material and are
  exempt from both rules; if that list cannot be read, nothing is deleted at all. Records
  of anything but the production site (evaluation runs on the golden set, made from a
  developer's machine) are not touched either: they hold no person's questions.

Deleting at Langfuse is asynchronous there (minutes). Nothing here logs an id's content:
ids and counts only.
"""

from __future__ import annotations

import base64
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
PAGE = 1000  # observations per request
BATCH = 100  # trace ids per delete request
PAUSE_S = 2.2  # between requests: the plan allows 30 a minute
QUEUE_DAYS = 35  # a queued id older than this names a record that can no longer be found
LANGFUSE_EU = "https://cloud.langfuse.com"
TIMEOUT_S = 60

# (method, url, body, headers) -> (status, body)
Fetch = Callable[[str, str, bytes | None, dict[str, str]], tuple[int, bytes]]


class RetentionError(Exception):
    """Langfuse could not be asked, or refused. A fixed wording and a status."""


def _fetch(method: str, url: str, body: bytes | None, headers: dict[str, str]) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)  # noqa: S310
    context = ssl.create_default_context(cafile=certifi.where())
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S, context=context) as response:  # noqa: S310
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


class Langfuse:
    """The two things asked of Langfuse's own API: which traces have observations in a
    span of time, and delete these traces."""

    def __init__(
        self,
        public_key: str,
        secret_key: str,
        host: str = LANGFUSE_EU,
        fetch: Fetch = _fetch,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        token = base64.b64encode(f"{public_key}:{secret_key}".encode()).decode()
        self._headers = {"Authorization": f"Basic {token}"}
        self._host = host.rstrip("/")
        self._fetch = fetch
        self._sleep = sleep

    def _call(self, method: str, path: str, body: bytes | None = None) -> dict:
        headers = dict(self._headers)
        if body is not None:
            headers["Content-Type"] = "application/json"
        for _ in range(6):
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
                self._sleep(min(90.0, wait + 1))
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

    def traces(self, start: datetime, end: datetime) -> dict[str, str | None]:
        """Every trace with an observation that began in [start, end), with the
        environment its observations carry (None: none was given)."""
        found: dict[str, str | None] = {}
        cursor = ""
        while True:
            query = {
                "fromStartTime": start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "toStartTime": end.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "fields": "core,basic",
                "limit": PAGE,
            }
            if cursor:
                query["cursor"] = cursor
            reply = self._call("GET", "v2/observations?" + urllib.parse.urlencode(query))
            rows = reply.get("data")
            if not isinstance(rows, list):
                raise RetentionError("Langfuse's answer could not be read")
            for row in rows:
                trace = row.get("traceId")
                if isinstance(trace, str) and trace:
                    environment = row.get("environment")
                    found[trace] = found.get(trace) or (
                        environment if isinstance(environment, str) else None
                    )
            cursor = (reply.get("meta") or {}).get("cursor") or ""
            if not cursor or not rows:
                return found

    def delete(self, trace_ids: list[str]) -> None:
        for at in range(0, len(trace_ids), BATCH):
            batch = trace_ids[at : at + BATCH]
            self._call("DELETE", "traces", json.dumps({"traceIds": batch}).encode())


@dataclass(frozen=True)
class Pruned:
    listed: int  # traces found in the span looked at
    old: int  # of them, production records older than they are kept
    kept: int  # of those, exempt (the shadow-judge comparison's)
    deleted: int  # deleted by age (or, on a dry run, that would be)
    queued: int  # deleted because their answers were (or would be)


class Retention:
    def __init__(
        self,
        langfuse: Langfuse,
        connect: Callable[[], psycopg.Connection] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._langfuse = langfuse
        self._connect = connect or db.connect
        self._now = now

    def kept(self) -> set[str]:
        """The records never deleted: the shadow-judge comparison's. Read from the database
        every time, and if it cannot be read nothing is deleted (the error goes up)."""
        with self._connect() as conn:
            return {row[0] for row in conn.execute("SELECT trace_id FROM judge_shadow").fetchall()}

    def flush(self, dry_run: bool = False) -> int:
        """Delete at Langfuse the records of answers that were deleted here; how many. An
        id stays on the list until Langfuse has taken the request; ids too old for their
        record still to be found are dropped."""
        kept = self.kept()
        with self._connect() as conn:
            waiting = [
                row[0]
                for row in conn.execute(
                    "SELECT trace_id FROM trace_removal ORDER BY requested_at LIMIT 5000"
                ).fetchall()
            ]
        wanted = [one for one in waiting if one not in kept]
        if dry_run:
            return len(wanted)
        if wanted:
            self._langfuse.delete(wanted)
        with self._connect() as conn, conn.transaction():
            if waiting:
                conn.execute("DELETE FROM trace_removal WHERE trace_id = ANY(%s)", (waiting,))
            conn.execute(
                "DELETE FROM trace_removal WHERE requested_at < now() - make_interval(days => %s)",
                (QUEUE_DAYS,),
            )
        return len(wanted)

    def prune(self, days: int = KEEP_DAYS, dry_run: bool = False) -> Pruned:
        """Delete the production records older than `days`, and those of deleted answers.
        The exempt ones are never deleted. A day at a time, so that a failure part of the
        way leaves the older days done and the rest for the next night."""
        if days < 1 or days >= LISTABLE_DAYS - MARGIN_DAYS:
            raise ValueError("records can be kept between 1 and 28 days")
        kept = self.kept()  # first: without it, nothing is deleted
        queued = self.flush(dry_run)
        now = self._now()
        oldest = now - timedelta(days=LISTABLE_DAYS - MARGIN_DAYS)
        newest = now - timedelta(days=days)
        listed = old = exempt = deleted = 0
        start = oldest
        while start < newest:
            end = min(start + timedelta(days=1), newest)
            found = self._langfuse.traces(start, end)
            listed += len(found)
            ours = [one for one, environment in found.items() if environment == PRODUCTION]
            old += len(ours)
            going = [one for one in ours if one not in kept]
            exempt += len(ours) - len(going)
            if going and not dry_run:
                self._langfuse.delete(going)
            deleted += len(going)
            start = end
        return Pruned(listed, old, exempt, deleted, queued)


def from_environment(connect: Callable[[], psycopg.Connection] | None = None) -> Retention | None:
    """Over the Langfuse project the site's records go to; None where there is none."""
    public = os.environ.get("LANGFUSE_PUBLIC_KEY", "").strip()
    secret = os.environ.get("LANGFUSE_SECRET_KEY", "").strip()
    if not public or not secret:
        return None
    host = os.environ.get("LANGFUSE_HOST", "").strip() or LANGFUSE_EU
    return Retention(Langfuse(public, secret, host), connect)
