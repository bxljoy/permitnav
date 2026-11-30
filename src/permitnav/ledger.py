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
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

import certifi
import psycopg

from permitnav import account, db

log = logging.getLogger("permitnav.ledger")

BATCH = 5000  # records in one object
REFRESH_DAYS = 20  # a deletion is written to the list again this often...
COVER_DAYS = 45  # ...until it is this old: past any backup that could hold what it names
METADATA_TOKEN = "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"  # noqa: S105
STORAGE = "https://storage.googleapis.com"
TIMEOUT_S = 15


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
class Replayed:
    objects: int  # how many objects of the list were new to this database, and read
    listed: int  # how many deletions they hold
    conversations: int  # how many of those were still in the database, and were removed
    accounts: int
    skipped: int = 0  # entries this version could not read (left for one that can)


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
        returns how many. Written first, marked as written after: a failure in between
        writes them once more next time, which does no harm (applying a deletion twice is
        applying it once)."""
        written = 0
        while True:
            with self._connect() as conn, conn.transaction():
                rows = conn.execute(
                    "SELECT kind, id, deleted_at FROM deletion_record WHERE ledgered_at IS NULL"
                    " OR (ledgered_at < now() - make_interval(days => %s)"
                    "     AND deleted_at > now() - make_interval(days => %s))"
                    " ORDER BY deleted_at, kind, id LIMIT %s FOR UPDATE SKIP LOCKED",
                    (REFRESH_DAYS, COVER_DAYS, BATCH),
                ).fetchall()
                if not rows:
                    return written
                lines = [
                    json.dumps({"kind": kind, "id": str(one), "deleted_at": at.isoformat()})
                    for kind, one, at in rows
                ]
                body = ("\n".join(lines) + "\n").encode()
                # Named by the day and by what it holds: the same batch has the same name.
                name = f"{self._now():%Y-%m-%d}-{hashlib.sha256(body).hexdigest()[:32]}.jsonl"
                self._store.put(name, body)
                conn.execute(
                    "UPDATE deletion_record SET ledgered_at = now() WHERE (kind, id) IN"
                    " (SELECT * FROM unnest(%s::text[], %s::uuid[]))",
                    ([row[0] for row in rows], [row[1] for row in rows]),
                )
                conn.execute(
                    "INSERT INTO ledger_object (name) VALUES (%s) ON CONFLICT DO NOTHING", (name,)
                )
            written += len(rows)
            if len(rows) < BATCH:
                return written

    def replay(self) -> Replayed:
        """Remove from the database whatever the list says was deleted, and note it as
        deleted there too. Only the objects this database has not taken in are read. One
        transaction: everything they list, or nothing.

        An entry this version cannot read (a kind from a later one, a line that is not
        what it should be) is counted and left: the entries that can be read are applied
        all the same, because a list of deletions only ever adds, and its object is read
        again at the next start."""
        with self._connect() as conn:
            known = {row[0] for row in conn.execute("SELECT name FROM ledger_object").fetchall()}
        names = [name for name in self._store.names() if name not in known]
        listed: dict[tuple[str, uuid.UUID], datetime] = {}
        whole: list[str] = []  # objects read without anything left over
        skipped = 0
        for name in names:
            before = skipped
            for line in self._store.get(name).decode(errors="replace").splitlines():
                if not line.strip():
                    continue
                try:
                    entry = json.loads(line)
                    kind, one = entry["kind"], uuid.UUID(entry["id"])
                    at = datetime.fromisoformat(entry["deleted_at"])
                    if kind not in ("conversation", "user"):
                        raise ValueError(kind)
                except (ValueError, KeyError, TypeError):
                    skipped += 1
                    continue
                listed[(kind, one)] = at
            if skipped == before:
                whole.append(name)
        conversations = accounts = 0
        with self._connect() as conn, conn.transaction():
            # Conversations before accounts, so that each is counted as what it was (an
            # account takes its conversations with it).
            for (kind, one), at in sorted(listed.items(), key=lambda entry: entry[0][0]):
                if kind == "user":
                    removed = account.remove(conn, one) is not None
                    accounts += removed
                else:
                    removed = bool(
                        conn.execute("DELETE FROM conversation WHERE id = %s", (one,)).rowcount
                    )
                    conversations += removed
                # What was here and had to be removed again goes on the list afresh
                # (ledgered_at NULL): a backup made while it was back needs an entry that
                # outlives it. What was not here is only noted, as already listed.
                conn.execute(
                    "INSERT INTO deletion_record AS d (kind, id, deleted_at, ledgered_at)"
                    " VALUES (%(kind)s, %(id)s, %(at)s,"
                    " CASE WHEN %(removed)s THEN NULL ELSE now() END)"
                    " ON CONFLICT (kind, id) DO UPDATE SET ledgered_at = NULL WHERE %(removed)s",
                    {"kind": kind, "id": one, "at": at, "removed": removed},
                )
            for name in whole:
                conn.execute(
                    "INSERT INTO ledger_object (name) VALUES (%s) ON CONFLICT DO NOTHING", (name,)
                )
        return Replayed(len(names), len(listed), conversations, accounts, skipped)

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
            raise RuntimeError(f"DELETION_LEDGER names no bucket: {where!r}")
        return Bucket(bucket, prefix)
    if where.startswith("/"):
        return Directory(where)
    raise RuntimeError(f"DELETION_LEDGER must be gs://bucket/prefix or a directory: {where!r}")


def from_environment(connect: Callable[[], psycopg.Connection] | None = None) -> Ledger | None:
    where = os.environ.get("DELETION_LEDGER", "").strip()
    return Ledger(store_from(where), connect) if where else None
