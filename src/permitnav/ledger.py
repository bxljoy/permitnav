"""The list of deletions kept outside the database, and applying it again after a restore
(docs/DESIGN.md, "A restore must not bring back what was deleted").

A backup made yesterday holds what a person deleted today. Restoring it would bring their
conversation or their account back, and the table that says it was deleted
(`deletion_record`) would be yesterday's too. So every deletion is also written to a place
the database's backups do not reach: one small object per batch, each line a kind
("conversation" or "user"), an id and a time. No text, no address: ids that name nobody.

- `push` writes the records not yet written there. It runs right after a deletion and
  again every few minutes, so one that could not be written is written later.
- `replay` reads the whole list and removes whatever on it exists in the database. It runs
  when the service starts, before it serves anyone: after a restore the first start is
  what removes again what had been deleted. Run on a database that was not restored it
  finds nothing to do. It never removes anything that is not on the list, and ids are
  random and never used twice.

Where the list is kept is DELETION_LEDGER: `gs://bucket/prefix` (the backup bucket, where
the server may add and read objects but neither change nor remove them) or a directory.
Unset: there is no list, the service says so when it starts, and a restore brings back
what was deleted after the backup. An entry needs to live as long as any backup older than
it, and it does: the bucket removes both by the same rule, 30 days after each was made.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import ssl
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
METADATA_TOKEN = "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"  # noqa: S105
STORAGE = "https://storage.googleapis.com"
TIMEOUT_S = 15


class LedgerError(Exception):
    """The list could not be written or read. The message is a fixed wording and a status:
    nothing of what is on the list."""


class Store(Protocol):
    def put(self, name: str, body: bytes) -> None:
        """Add an object; never over one that is there."""
        ...

    def names(self) -> list[str]: ...

    def get(self, name: str) -> bytes: ...


class Directory:
    """The list as files in a directory (tests, and a deployment without a bucket)."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    def put(self, name: str, body: bytes) -> None:
        self._path.mkdir(parents=True, exist_ok=True)
        with (self._path / name).open("xb") as file:
            file.write(body)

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

    def __init__(self, bucket: str, prefix: str, fetch: Fetch = _fetch) -> None:
        self._bucket = urllib.parse.quote(bucket, safe="")
        self._prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        self._fetch = fetch

    def _call(self, method: str, url: str, body: bytes | None = None) -> tuple[int, bytes]:
        try:
            status, raw = self._fetch("GET", METADATA_TOKEN, None, {"Metadata-Flavor": "Google"})
            token = json.loads(raw).get("access_token") if status == 200 else None
            if not isinstance(token, str) or not token:
                raise LedgerError("no credential for the deletion list")
            headers = {"Authorization": f"Bearer {token}"}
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
        if status not in (200, 412):  # 412: it is there already (an earlier try got through)
            raise LedgerError(f"the deletion list was not written (HTTP {status})")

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
                raise LedgerError(f"the deletion list was not read (HTTP {status})")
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
            raise LedgerError(f"the deletion list was not read (HTTP {status})")
        return raw


@dataclass(frozen=True)
class Replayed:
    objects: int  # how many objects the list has
    listed: int  # how many deletions are on it
    conversations: int  # how many of them were still in the database, and were removed
    accounts: int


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

    def push(self) -> int:
        """Write the deletions not yet on the list to it; returns how many. Written first,
        marked as written after: a failure in between writes them once more next time,
        which does no harm (applying a deletion twice is applying it once)."""
        written = 0
        while True:
            with self._connect() as conn, conn.transaction():
                rows = conn.execute(
                    "SELECT kind, id, deleted_at FROM deletion_record WHERE ledgered_at IS NULL"
                    " ORDER BY deleted_at LIMIT %s FOR UPDATE SKIP LOCKED",
                    (BATCH,),
                ).fetchall()
                if not rows:
                    return written
                lines = [
                    json.dumps({"kind": kind, "id": str(one), "deleted_at": at.isoformat()})
                    for kind, one, at in rows
                ]
                name = f"{self._now():%Y-%m-%dT%H-%M-%SZ}-{secrets.token_hex(4)}.jsonl"
                self._store.put(name, ("\n".join(lines) + "\n").encode())
                conn.execute(
                    "UPDATE deletion_record SET ledgered_at = now() WHERE (kind, id) IN"
                    " (SELECT * FROM unnest(%s::text[], %s::uuid[]))",
                    ([row[0] for row in rows], [row[1] for row in rows]),
                )
            written += len(rows)
            if len(rows) < BATCH:
                return written

    def replay(self) -> Replayed:
        """Remove from the database whatever the list says was deleted, and note it as
        deleted there too. Everything or nothing: one transaction."""
        names = self._store.names()
        listed: dict[tuple[str, uuid.UUID], datetime] = {}
        for name in names:
            for line in self._store.get(name).decode().splitlines():
                if not line.strip():
                    continue
                entry = json.loads(line)
                kind = entry["kind"]
                if kind not in ("conversation", "user"):
                    raise LedgerError("the deletion list holds a kind this version does not know")
                listed[(kind, uuid.UUID(entry["id"]))] = datetime.fromisoformat(entry["deleted_at"])
        conversations = accounts = 0
        with self._connect() as conn, conn.transaction():
            # Conversations before accounts, so that each is counted as what it was (an
            # account takes its conversations with it).
            for (kind, one), at in sorted(listed.items(), key=lambda entry: entry[0][0]):
                if kind == "user":
                    accounts += account.remove(conn, one) is not None
                else:
                    conversations += conn.execute(
                        "DELETE FROM conversation WHERE id = %s", (one,)
                    ).rowcount
                conn.execute(
                    "INSERT INTO deletion_record (kind, id, deleted_at, ledgered_at)"
                    " VALUES (%s, %s, %s, now()) ON CONFLICT (kind, id) DO UPDATE"
                    " SET ledgered_at = coalesce(deletion_record.ledgered_at, now())",
                    (kind, one, at),
                )
        return Replayed(len(names), len(listed), conversations, accounts)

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
