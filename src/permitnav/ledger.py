"""The list of deletions kept outside the database, and applying it again after a restore
(docs/DESIGN.md, "A restore must not bring back what was deleted").

A backup made yesterday holds what a person deleted today. Restoring it would bring their
conversation or their account back, and the table that says it was deleted
(`deletion_record`) would be yesterday's too. So every deletion is also written to a place
the database's backups do not reach: one small object per batch, each line a kind
("conversation" or "user"), an id and a time. No text, no address: ids that name nobody.

- `push` writes the records not yet written there. It runs right after a deletion and
  again every few minutes, so one that could not be written is written later.
- `replay` reads the objects this database has not taken in yet and removes whatever they
  list that exists in it. It runs when the service starts, and nobody's account is served
  until it has (permitnav.api): after a restore the first start is what removes again what
  had been deleted. Run on a database that was not restored it finds nothing new to read.
  It never removes anything that is not on the list, and ids are random and never used
  twice. What it removes it puts on the list again, freshly: a backup made while the
  restored rows were there must not outlive the entry that undoes it.

Where the list is kept is DELETION_LEDGER: `gs://bucket/prefix` (the backup bucket, where
the server may add and read objects but neither change nor remove them) or a directory
(tests; a deployment must mount one that outlives the container and is off the database's
disk, and the notice does not claim the safeguard for it). Unset: there is no list, the
service says so when it starts, and a restore brings back what was deleted after the
backup.

The list can be checked, and is. Each object begins with a line giving its number in the
list, the name of the object before it and when it was written, and is named by a hash of
what it holds; the database keeps the number and time of every object it has taken in. So
a look at the list can tell:
- an object that is not what was written (its hash), or cannot be read in full;
- a gap: numbers missing between objects that are there, among those young enough that the
  bucket has not started removing them;
- that the database is ahead of the list: an object it took in not long ago is not there
  (the list lost it, or is being looked for in the wrong place);
- that the place holds some other list than this database's (each object names its list);
- that the list's end is old: an object is written every hour whether or not anything was
  deleted, so if the newest object anywhere, in the bucket or known to the database, is
  more than two hours old when the service starts, either the service stopped at about
  that time, or it ran on and the end of the list is lost or writing to it had stopped.
  The database cannot tell which; the operator says, and that answer holds for two hours,
  not for good.
Whatever a look finds wrong is written down as an open question (`ledger_question`), and
stays open until the operator has decided (`permitnav deletions accept`) or a later look
finds the thing itself put right (and one put right and found wrong again is asked again).
Never because the evidence went away: the bucket removes
old objects by itself, and that must not answer a question. What can be read is applied
all the same (a list of deletions only ever adds); but while any question is open the
service serves no account, and nothing is written to the list.

What cannot be shown: a database restored from a backup made before the list was first
used, looking in a place that holds nothing (it knows no object and finds none; the restore
procedure checks the setting for that); and the loss of the list's last two hours, the
time its end is allowed to be old.

An entry must outlive every backup that could hold what it names. The bucket removes each
object 30 days after it was made, backups and entries alike, with no promise of the order,
and keeps removed ones recoverable a while longer. So a deletion is written again every
`REFRESH_DAYS` days until it is `COVER_DAYS` old: there is always an object naming it that
is younger than any backup made before the deletion.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol

import certifi
import psycopg

from permitnav import account, db
from permitnav.textless import (
    Misconfigured,
    plain,  # its message is fixed wording: kept in logs
)

log = logging.getLogger("permitnav.ledger")

FORMAT = (
    3  # of an object: a first line (which list, its number, the one before, when), then deletions
)
BATCH = 5000  # records in one object
HEARTBEAT_H = 1  # an object is written at least this often, deletions or not
END_SLACK_H = 2  # the newest object anywhere must be younger than this when the service starts
PRESENT_DAYS = 25  # an object this young must still be in the bucket (it removes at 30 days)
PUSH_LOCK = "permitnav.ledger.push"  # one writer at a time: the list has one end
REFRESH_DAYS = 20  # a deletion is written to the list again this often...
COVER_DAYS = 45  # ...until it is this old: past any backup that could hold what it names
NAMED = re.compile(r"^\d{4}-\d{2}-\d{2}-([0-9a-f]{32})\.jsonl$")  # the day, a hash of the body
METADATA_TOKEN = "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"  # noqa: S105
STORAGE = "https://storage.googleapis.com"
TIMEOUT_S = 15


@plain
class LedgerError(Exception):
    """The list could not be written or read. The message is a fixed wording and a status:
    nothing of what is on the list. `status`: what the store answered, when it answered."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status

    @property
    def misconfigured(self) -> bool:
        """Refused or not found: the place named does not exist or may not be used, which
        waiting does not mend."""
        return self.status in (401, 403, 404)


class Store(Protocol):
    external: bool  # kept where neither the database's disk nor its backups reach

    def put(self, name: str, body: bytes) -> None:
        """Add an object; never over one that is there (the same name is the same
        content, so finding it there is having written it)."""
        ...

    def names(self) -> list[str]: ...

    def get(self, name: str) -> bytes: ...


class Directory:
    """The list as files in a directory (tests, and a deployment without a bucket)."""

    external = False

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    def put(self, name: str, body: bytes) -> None:
        self._path.mkdir(parents=True, exist_ok=True)
        if (self._path / name).exists():
            return
        # Whole or not at all: written under another name, then given its own.
        partial = self._path / f".{name}.{os.getpid()}.partial"
        partial.write_bytes(body)
        try:
            with contextlib.suppress(FileExistsError):
                os.link(partial, self._path / name)
        finally:
            partial.unlink(missing_ok=True)

    def names(self) -> list[str]:
        if not self._path.is_dir():
            return []
        return sorted(p.name for p in self._path.iterdir() if p.name.endswith(".jsonl"))

    def get(self, name: str) -> bytes:
        return (self._path / name).read_bytes()


# (method, url, body, headers) -> (status, body)
Fetch = Callable[[str, str, bytes | None, dict[str, str]], tuple[int, bytes]]


def _fetch(method: str, url: str, body: bytes | None, headers: dict[str, str]) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)  # noqa: S310
    context = ssl.create_default_context(cafile=certifi.where())
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_S, context=context) as response:  # noqa: S310
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


class Bucket:
    """The list as objects under a prefix of a Cloud Storage bucket, with the credential
    Google Cloud gives the machine. Objects are only ever added (`ifGenerationMatch=0`)."""

    external = True

    def __init__(self, bucket: str, prefix: str, fetch: Fetch = _fetch) -> None:
        self._bucket = urllib.parse.quote(bucket, safe="")
        self._prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        self._fetch = fetch
        self._token: tuple[str, float] = ("", 0.0)  # the machine's credential, and until when

    def _credential(self) -> str:
        token, until = self._token
        if token and time.monotonic() < until:
            return token
        status, raw = self._fetch("GET", METADATA_TOKEN, None, {"Metadata-Flavor": "Google"})
        reply = json.loads(raw) if status == 200 else {}
        token = reply.get("access_token") if isinstance(reply, dict) else None
        if not isinstance(token, str) or not token:
            raise LedgerError("no credential for the deletion list")
        lasts = float(reply.get("expires_in", 0) or 0)
        self._token = (token, time.monotonic() + max(0.0, lasts - 120.0))
        return token

    def _call(self, method: str, url: str, body: bytes | None = None) -> tuple[int, bytes]:
        try:
            headers = {"Authorization": f"Bearer {self._credential()}"}
            if body is not None:
                headers["Content-Type"] = "application/x-ndjson"
            return self._fetch(method, url, body, headers)
        except LedgerError:
            raise
        except Exception as error:  # a timeout, no route, a reply that is not JSON
            raise LedgerError(
                f"the deletion list could not be reached ({type(error).__name__})"
            ) from None

    def put(self, name: str, body: bytes) -> None:
        query = urllib.parse.urlencode(
            {"uploadType": "media", "name": self._prefix + name, "ifGenerationMatch": "0"}
        )
        status, _ = self._call(
            "POST", f"{STORAGE}/upload/storage/v1/b/{self._bucket}/o?{query}", body
        )
        # 412: an object of this name is there. The name is made from the content, so it
        # is this very batch, written by an earlier try.
        if status not in (200, 412):
            raise LedgerError(f"the deletion list was not written (HTTP {status})", status)

    def names(self) -> list[str]:
        found: list[str] = []
        page = ""
        while True:
            query = {"prefix": self._prefix, "fields": "items(name),nextPageToken"}
            if page:
                query["pageToken"] = page
            status, raw = self._call(
                "GET", f"{STORAGE}/storage/v1/b/{self._bucket}/o?{urllib.parse.urlencode(query)}"
            )
            if status != 200:
                raise LedgerError(f"the deletion list was not read (HTTP {status})", status)
            reply = json.loads(raw)
            found += [
                item["name"][len(self._prefix) :]
                for item in reply.get("items", [])
                if item["name"].endswith(".jsonl")
            ]
            page = reply.get("nextPageToken", "")
            if not page:
                return sorted(found)

    def get(self, name: str) -> bytes:
        path = urllib.parse.quote(self._prefix + name, safe="")
        status, raw = self._call("GET", f"{STORAGE}/storage/v1/b/{self._bucket}/o/{path}?alt=media")
        if status != 200:
            raise LedgerError(f"the deletion list was not read (HTTP {status})", status)
        return raw


@dataclass(frozen=True)
class Question:
    """Something a look at the list found wrong with it, to be answered before any account
    is served. `id` says what kind and about which object ("unreadable:<name>",
    "absent:<name>", "gap:<name>", "foreign:<name>", "end:<name>"); `said` says it in
    words."""

    id: str
    said: str


@dataclass(frozen=True)
class Replayed:
    objects: int  # how many objects of the list were new to this database
    listed: int  # how many deletions they hold
    conversations: int  # how many of those were still in the database, and were removed
    accounts: int
    open: tuple[Question, ...] = ()  # what is wrong with the list and not yet answered
    stale_h: float | None = None  # hours since the list's newest object, when more than two

    @property
    def verified(self) -> bool:
        """Nothing about the list is in question."""
        return not self.open


@dataclass(frozen=True)
class _Object:
    name: str
    seq: int
    written_at: datetime
    list_id: str = ""


@dataclass(frozen=True)
class _Look:
    new: int  # objects new to this database, read whole or not
    whole: list[_Object]  # of them, those read in full, the lowest number first
    listed: dict[tuple[str, uuid.UUID], tuple[datetime, datetime | None]]  # deleted, listed
    list_id: str | None  # the list these objects are of, when this database had none yet
    found: dict[str, str]  # every question this look raises, by id
    cured: set[str]  # open questions from earlier looks that this look finds put right
    open: tuple[Question, ...]  # what stays in question after this look
    stale_h: float | None


def _head(line: str) -> _Object:
    """An object's first line: which list it is of, its number, the object before it, when
    it was written."""
    head = json.loads(line)
    if not isinstance(head, dict) or head.get("ledger") != FORMAT:
        raise ValueError("not a first line")
    seq, previous = head["seq"], head["previous"]
    if not isinstance(head["list"], str) or not head["list"]:
        raise ValueError("no list named")
    if isinstance(seq, bool) or not isinstance(seq, int) or seq < 1:
        raise ValueError("not a number in the list")
    if previous is not None and not isinstance(previous, str):
        raise TypeError("not a name")
    at = datetime.fromisoformat(head["written_at"])
    if at.tzinfo is None:
        raise ValueError("a time without its zone")
    return _Object("", seq, at, head["list"])


def _entry(line: str) -> tuple[tuple[str, uuid.UUID], datetime]:
    entry = json.loads(line)
    if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
        raise TypeError("not an entry")
    kind = entry["kind"]
    if kind not in ("conversation", "user"):
        raise ValueError("a kind this version does not know")
    return (kind, uuid.UUID(entry["id"])), datetime.fromisoformat(entry["deleted_at"])


UNREADABLE = (ValueError, KeyError, TypeError, IndexError, AttributeError)


def _set_aside(conn: psycopg.Connection) -> set[str]:
    """The objects the operator has decided about and that are not to be read again: ones
    that could not be read, and ones of another list. Decided, not merely asked."""
    return {
        row[0].partition(":")[2]
        for row in conn.execute(
            "SELECT id FROM ledger_question WHERE closed_at IS NOT NULL"
            " AND note LIKE 'accepted by the operator:%'"
            " AND (id LIKE 'unreadable:%' OR id LIKE 'foreign:%')"
        ).fetchall()
    }


class Ledger:
    def __init__(
        self,
        store: Store,
        connect: Callable[[], psycopg.Connection] | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._store = store
        self._connect = connect or db.connect
        self._now = now

    @property
    def external(self) -> bool:
        return self._store.external

    def push(self) -> int:
        """Write to the list the deletions not on it yet, and again those whose last
        writing is getting old (see the module's note on how long an entry must live);
        returns how many. When there is nothing to write and nothing was written for an
        hour, an object with no deletions is written, so that the list always shows how
        recently it was alive. Written first, marked as written after: a failure in
        between writes them once more next time, which does no harm. One writer at a
        time, so that each object has the next number and names the one before it.

        Nothing is written (LedgerError) while a question about the list is open, or while
        the list holds an object this database has not taken in: a database that has not
        caught up with the list must not add to it, and would give its object a number
        that is already taken."""
        written = 0
        while True:
            with self._connect() as conn, conn.transaction():
                conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (PUSH_LOCK,))
                if conn.execute(
                    "SELECT 1 FROM ledger_question WHERE closed_at IS NULL LIMIT 1"
                ).fetchone():
                    raise LedgerError("nothing is written to the list while a question is open")
                taken = {
                    row[0] for row in conn.execute("SELECT name FROM ledger_object").fetchall()
                } | _set_aside(conn)
                if any(name not in taken for name in self._store.names()):
                    raise LedgerError(
                        "the list holds an object this database has not taken in: looked at first"
                    )
                rows = conn.execute(
                    "SELECT kind, id, deleted_at FROM deletion_record WHERE ledgered_at IS NULL"
                    " OR (ledgered_at < now() - make_interval(days => %s)"
                    "     AND deleted_at > now() - make_interval(days => %s))"
                    " ORDER BY deleted_at, kind, id LIMIT %s FOR UPDATE SKIP LOCKED",
                    (REFRESH_DAYS, COVER_DAYS, BATCH),
                ).fetchall()
                last = conn.execute(
                    "SELECT name, seq, written_at FROM ledger_object"
                    " ORDER BY seq DESC, written_at DESC, name DESC LIMIT 1"
                ).fetchone()
                now = self._now()
                alive = last is not None and last[2] > now - timedelta(hours=HEARTBEAT_H)
                if not rows and alive:
                    return written  # nothing to write, and the list was written to lately
                mine = conn.execute("SELECT list_id FROM ledger_list").fetchone()
                if mine is None:
                    if last is not None:
                        raise LedgerError("this database's objects are of no list it knows")
                    mine = (uuid.uuid4().hex,)  # the list begins here
                    conn.execute("INSERT INTO ledger_list (list_id) VALUES (%s)", mine)
                head = {
                    "ledger": FORMAT,
                    "list": mine[0],
                    "seq": (last[1] if last else 0) + 1,
                    "previous": last[0] if last else None,
                    "written_at": now.isoformat(),
                }
                lines = [json.dumps(head)]
                lines += [
                    json.dumps({"kind": kind, "id": str(one), "deleted_at": at.isoformat()})
                    for kind, one, at in rows
                ]
                body = ("\n".join(lines) + "\n").encode()
                # Named by the day and by what it holds: what is read back under this
                # name can be checked against it.
                name = f"{now:%Y-%m-%d}-{hashlib.sha256(body).hexdigest()[:32]}.jsonl"
                self._store.put(name, body)
                conn.execute(
                    "UPDATE deletion_record SET ledgered_at = now() WHERE (kind, id) IN"
                    " (SELECT * FROM unnest(%s::text[], %s::uuid[]))",
                    ([row[0] for row in rows], [row[1] for row in rows]),
                )
                conn.execute(
                    "INSERT INTO ledger_object (name, seq, written_at) VALUES (%s, %s, %s)"
                    " ON CONFLICT DO NOTHING",
                    (name, head["seq"], now),
                )
            written += len(rows)
            if len(rows) < BATCH:
                return written

    def _look(self, ask_end: bool) -> _Look:
        """Read what is new on the list and say what, if anything, is wrong with it.
        Changes nothing. `ask_end`: also ask about an end that is old (at a start, when
        the database may be a restored one; not at the looks of a running service, where
        it only means that writing has not worked lately, which is logged)."""
        now = self._now()
        with self._connect() as conn:
            known = {
                name: (seq, at)
                for name, seq, at in conn.execute(
                    "SELECT name, seq, written_at FROM ledger_object"
                ).fetchall()
            }
            answered: set[str] = set()
            # Only the operator's decision answers a question. One that a later look found
            # put right was true of that look: found wrong again, it is asked again.
            for one, closed in conn.execute(
                "SELECT id, closed_at FROM ledger_question WHERE closed_at IS NOT NULL"
                " AND note LIKE 'accepted by the operator:%'"
            ).fetchall():
                # That the list ends where it does is true of a moment, not for good: an
                # answer to it holds for as long as the end is allowed to be old, and then
                # the question is asked again (a restore after that must not find it
                # answered in the backup).
                lasting = not one.startswith("end:") or closed > now - timedelta(hours=END_SLACK_H)
                if lasting:
                    answered.add(one)
            still = dict(
                conn.execute(
                    "SELECT id, said FROM ledger_question WHERE closed_at IS NULL"
                ).fetchall()
            )
            mine = conn.execute("SELECT list_id FROM ledger_list").fetchone()
            aside = _set_aside(conn)
        list_id: str | None = mine[0] if mine else None
        adopted: str | None = None
        present = self._store.names()
        there = set(present)
        young = now - timedelta(days=PRESENT_DAYS)
        found: dict[str, str] = {}
        # The database ahead of the list: what it took in not long ago must still be there.
        # One question, named after the newest of them (an object is written every hour:
        # one question each would be hundreds).
        gone = sorted(
            (seq, at, name) for name, (seq, at) in known.items() if at > young and name not in there
        )
        if gone:
            seq, at, name = gone[-1]
            found[f"absent:{name}"] = (
                f"{len(gone)} object(s) that this database has taken in are not on the list,"
                f" numbers {gone[0][0]} to {seq}, the newest being {name} (written"
                f" {at:%Y-%m-%d %H:%M} UTC): the list has lost them, or is being looked for in"
                " the wrong place. What they held cannot be known from here"
            )
        places: dict[str, tuple[int, datetime]] = {n: known[n] for n in present if n in known}
        listed: dict[tuple[str, uuid.UUID], tuple[datetime, datetime | None]] = {}
        whole: list[_Object] = []
        # Objects the operator has decided about are not looked at again.
        new = [name for name in present if name not in known and name not in aside]
        for name in new:
            raw = self._store.get(name)
            named = NAMED.match(name)
            good = not named or hashlib.sha256(raw).hexdigest()[:32] == named.group(1)
            lines = [line for line in raw.decode(errors="replace").splitlines() if line.strip()]
            placed: _Object | None = None
            try:
                placed = _head(lines[0])
            except UNREADABLE:
                good = False
                lines = [""] + lines  # no first line to trust: every line is tried as an entry
            if placed is not None:
                if list_id is None and not known:
                    # A database that knows no list takes the one it finds for its own (it
                    # cannot do otherwise); all that it finds must then be of that one.
                    list_id = adopted = placed.list_id
                if placed.list_id != list_id:
                    found[f"foreign:{name}"] = (
                        f"{name} is of another list than this database's: the list is being"
                        " looked for in a place that holds a different one. Nothing of it"
                        " was applied"
                    )
                    continue
            entries: dict[tuple[str, uuid.UUID], datetime] = {}
            for line in lines[1:]:
                try:
                    what, at = _entry(line)
                except UNREADABLE:
                    good = False
                    continue
                entries[what] = at
            # Listed when its object was written. For an object without a first line that
            # time is not known: None, and the entry is written again at the next push, in
            # an object that can be read.
            stamp = placed.written_at if placed is not None else None
            for what, at in entries.items():
                listed[what] = (at, stamp)
            if placed is not None:
                # Where it stands in the list is known even if something in it is not.
                places[name] = (placed.seq, placed.written_at)
            if good and placed is not None:
                whole.append(_Object(name, placed.seq, placed.written_at, placed.list_id))
            else:
                found[f"unreadable:{name}"] = (
                    f"{name} could not be read in full, or is not what was written under that"
                    " name; what could be read of it was applied"
                )
        # Gaps, among the objects young enough that the bucket is not yet removing them.
        written = {seq: at for seq, at in known.values()}  # by number, of what is known
        numbers = {seq for seq, _ in places.values()}
        ordered = sorted(places.items(), key=lambda item: (item[1][0], item[1][1], item[0]))
        for index, (name, (seq, at)) in enumerate(ordered):
            if at <= young:
                continue
            if index == 0:
                # The oldest object there, and not the first ever. Fine if the one before
                # it is known to this database and old enough for the bucket to have
                # removed it; otherwise, being young, it should not be the oldest.
                prior = written.get(seq - 1)
                expired = prior is not None and prior <= young
                if seq > 1 and not expired and at > young + timedelta(days=1):
                    found[f"gap:{name}"] = (
                        f"{name} is number {seq} and the oldest on the list, though it is young:"
                        " the objects before it should still be there, and what they held"
                        " cannot be known from here"
                    )
                continue
            before, (before_seq, _) = ordered[index - 1]
            if seq == before_seq:
                found[f"gap:{name}"] = f"{name} and {before} are both number {seq}: two writers"
            elif seq != before_seq + 1:
                found[f"gap:{name}"] = (
                    f"{seq - before_seq - 1} object(s) are missing before {name} (numbers"
                    f" {before_seq + 1} to {seq - 1}); what they held cannot be known from here"
                )
        # The end: the newest object anywhere, on the list or known to this database.
        stale_h = None
        newest: str | None = None
        times = [(at, name) for name, (_, at) in {**known, **places}.items()]
        if times:
            at, name = max(times)
            newest = name
            hours = (now - at).total_seconds() / 3600
            if hours > END_SLACK_H:
                stale_h = hours
                if ask_end:
                    found[f"end:{name}"] = (
                        f"the list's newest object, {name}, was written {at:%Y-%m-%d %H:%M} UTC,"
                        f" {hours:.1f} hours ago, and one is written every hour while the service"
                        " runs. If the service stopped at about that time, this is the list's"
                        " end and nothing is missing. If it ran on after it, the end of the"
                        " list is lost or writing to it had stopped, and deletions made after"
                        " that time are not on it"
                    )
        # Earlier questions this look finds put right: the thing itself, never its absence
        # or its age. The missing objects are there again; an unreadable one reads; the
        # number before a gap's object is on the list; an old end is not the end any more.
        # A list that is not ours is only the operator's to answer.
        intact = {one.name for one in whole} | {n for n in present if n in known}
        cured: set[str] = set()
        for one in still:
            if one in found:
                continue
            kind, _, name = one.partition(":")
            if (
                (kind == "absent" and name in there and not gone)
                or (kind == "unreadable" and name in intact)
                # No longer the list's end: a newer object has been found (its own age
                # is asked about under its own name, if it is old too).
                or (kind == "end" and newest is not None and name != newest)
                or (
                    kind == "gap"
                    and name in places
                    and (places[name][0] == 1 or places[name][0] - 1 in numbers)
                    and list(seq for seq, _ in places.values()).count(places[name][0]) == 1
                )
            ):
                cured.add(one)
        open_now = {q: said for q, said in still.items() if q not in cured}
        open_now |= {q: said for q, said in found.items() if q not in answered}
        return _Look(
            len(new),
            sorted(whole, key=lambda one: (one.seq, one.written_at, one.name)),
            listed,
            adopted,
            found,
            cured,
            tuple(Question(q, said) for q, said in sorted(open_now.items())),
            stale_h,
        )

    def inspect(self, ask_end: bool = True) -> Replayed:
        """What `replay` would find, without changing anything."""
        look = self._look(ask_end)
        return Replayed(look.new, len(look.listed), 0, 0, look.open, look.stale_h)

    def replay(self, ask_end: bool = True) -> Replayed:
        """Remove from the database whatever the list says was deleted, and note it as
        deleted there too. Only the objects this database has not taken in are read. One
        transaction: everything they list, or nothing.

        What can be read is applied even when something is wrong with the list: a list of
        deletions only ever adds. What is wrong is written down as open questions, and the
        result is then not `verified`: whoever called decides what may be served."""
        look = self._look(ask_end)
        conversations = accounts = 0
        with self._connect() as conn, conn.transaction():
            if look.list_id is not None:
                conn.execute(
                    "INSERT INTO ledger_list (list_id) VALUES (%s) ON CONFLICT DO NOTHING",
                    (look.list_id,),
                )
            # Conversations before accounts, so that each is counted as what it was (an
            # account takes its conversations with it).
            for (kind, one), (at, stamp) in sorted(
                look.listed.items(), key=lambda entry: entry[0][0]
            ):
                if kind == "user":
                    removed = account.remove(conn, one) is not None
                    accounts += removed
                else:
                    removed = bool(
                        conn.execute("DELETE FROM conversation WHERE id = %s", (one,)).rowcount
                    )
                    conversations += removed
                # What was here and had to be removed again goes on the list afresh, as
                # deleted now (ledgered_at NULL): a backup made while it was back needs an
                # entry that outlives it, and that entry's time on the list is counted
                # from now. What was not here is only noted, as listed when the object
                # that names it was written (not "now": that object may be weeks old, and
                # the entry is due to be written again counting from then).
                conn.execute(
                    "INSERT INTO deletion_record AS d (kind, id, deleted_at, ledgered_at)"
                    " VALUES (%(kind)s, %(id)s, CASE WHEN %(removed)s THEN now() ELSE %(at)s END,"
                    " CASE WHEN %(removed)s THEN NULL ELSE %(stamp)s::timestamptz END)"
                    " ON CONFLICT (kind, id) DO UPDATE SET ledgered_at = NULL, deleted_at = now()"
                    " WHERE %(removed)s",
                    {"kind": kind, "id": one, "at": at, "stamp": stamp, "removed": removed},
                )
            for one in look.whole:
                conn.execute(
                    "INSERT INTO ledger_object (name, seq, written_at) VALUES (%s, %s, %s)"
                    " ON CONFLICT DO NOTHING",
                    (one.name, one.seq, one.written_at),
                )
            for one, said in look.found.items():
                # Asked anew if it was answered before and the answer no longer holds (an
                # old end, answered more than a while ago).
                conn.execute(
                    "INSERT INTO ledger_question AS q (id, said) VALUES (%s, %s)"
                    " ON CONFLICT (id) DO UPDATE SET said = EXCLUDED.said, closed_at = NULL,"
                    " note = NULL, first_seen = now(), history = q.history"
                    " || to_char(q.closed_at AT TIME ZONE 'UTC', 'YYYY-MM-DD HH24:MI')"
                    " || ' UTC: ' || coalesce(q.note, '') || E'\n'"
                    " WHERE %s AND q.closed_at IS NOT NULL",
                    (one, said, any(q.id == one for q in look.open)),
                )
            if look.cured:
                conn.execute(
                    "UPDATE ledger_question SET closed_at = now(),"
                    " note = 'put right: found so at a later look' WHERE id = ANY(%s)"
                    " AND closed_at IS NULL",
                    (sorted(look.cured),),
                )
        return Replayed(
            look.new, len(look.listed), conversations, accounts, look.open, look.stale_h
        )

    def accept(self, question: str, note: str) -> None:
        """The operator's decision on one open question, after looking into it: the list
        is to be taken as it is in that respect. Kept with its reason. For something that
        is gone and cannot be recovered, this accepts that deletions it held may be back.

        An object that could not be read in full is then not read again; if its first
        line could be read, it is taken in at its number, so that the next object written
        does not repeat it."""
        note = " ".join(note.split())
        if len(note) < 12:
            raise LedgerError("say why, in words: the decision is kept with its reason")
        # Applied first, not only looked at: an object that is set aside by this decision
        # is never read again, so whatever of it can be read must be applied before.
        asked = {one.id: one.said for one in self.replay().open}
        if question not in asked:
            raise LedgerError("no such open question (permitnav deletions status lists them)")
        placed: _Object | None = None
        kind, _, name = question.partition(":")
        if kind == "unreadable":
            try:
                lines = self._store.get(name).decode(errors="replace").splitlines()
                placed = _head(next(line for line in lines if line.strip()))
            except (LedgerError, StopIteration, OSError, *UNREADABLE):
                placed = None
        with self._connect() as conn, conn.transaction():
            conn.execute(
                "INSERT INTO ledger_question (id, said, closed_at, note) VALUES (%s, %s, now(), %s)"
                " ON CONFLICT (id) DO UPDATE SET closed_at = now(), note = EXCLUDED.note",
                (question, asked[question], f"accepted by the operator: {note}"),
            )
            mine = conn.execute("SELECT list_id FROM ledger_list").fetchone()
            top = conn.execute("SELECT coalesce(max(seq), 0) FROM ledger_object").fetchone()
            # Taken in at its number only where that number and time make sense: its first
            # line is from an object that did not read true, and is not believed further
            # than that (a time in the future would silence the question about the end).
            if (
                placed is not None
                and mine is not None
                and placed.list_id == mine[0]
                and placed.written_at <= self._now()
                and top is not None
                and placed.seq <= top[0] + 1
            ):
                conn.execute(
                    "INSERT INTO ledger_object (name, seq, written_at) VALUES (%s, %s, %s)"
                    " ON CONFLICT DO NOTHING",
                    (name, placed.seq, placed.written_at),
                )

    def used(self) -> bool:
        """Whether this database has ever kept or applied a list."""
        with self._connect() as conn:
            return conn.execute("SELECT 1 FROM ledger_object LIMIT 1").fetchone() is not None

    def waiting(self) -> int:
        """How many deletions are not on the list yet."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT count(*) FROM deletion_record WHERE ledgered_at IS NULL"
            ).fetchone()
        return row[0] if row else 0


def store_from(where: str) -> Store:
    where = where.strip()
    if where.startswith("gs://"):
        bucket, _, prefix = where[5:].partition("/")
        if not bucket:
            raise Misconfigured(f"DELETION_LEDGER names no bucket: {where!r}")
        return Bucket(bucket, prefix)
    if where.startswith("/"):
        return Directory(where)
    raise Misconfigured(f"DELETION_LEDGER must be gs://bucket/prefix or a directory: {where!r}")


OFF = "off"  # DELETION_LEDGER=off: no list, said on purpose (unset is not saying)


def switched_off() -> bool:
    return os.environ.get("DELETION_LEDGER", "").strip().lower() == OFF


def from_environment(connect: Callable[[], psycopg.Connection] | None = None) -> Ledger | None:
    where = os.environ.get("DELETION_LEDGER", "").strip()
    if not where or switched_off():
        return None
    return Ledger(store_from(where), connect)
