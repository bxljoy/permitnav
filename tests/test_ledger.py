"""The list of deletions kept outside the database (permitnav.ledger): that every deletion
reaches it, that it holds ids and nothing else, and that a database restored from a backup
made before the deletions does not keep what was deleted."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from permitnav.account import Account
from permitnav.api import create_app
from permitnav.conversations import Conversations
from permitnav.ledger import Bucket, Directory, Ledger, LedgerError, store_from
from tests.test_account import machine
from tests.test_api import TOKEN
from tests.test_auth import ANNA
from tests.test_conversations import BERIT, FOLLOW_ON, QUESTION, Site, answered, count, person, rows

pytestmark = pytest.mark.db

DAY = date(2026, 6, 1)


def filled(url: str) -> dict[str, uuid.UUID]:
    """Anna with two conversations, Berit with one."""
    store, anna, berit = Conversations(url), person(url), person(url, "uid-berit", BERIT)
    first, second, hers = (
        store.thread(anna, None),
        store.thread(anna, None),
        store.thread(berit, None),
    )
    store.save(first, QUESTION, answered(url), DAY)
    store.save(second, FOLLOW_ON, answered(url), DAY)
    store.save(hers, "Berits fråga?", answered(url), DAY)
    return {"anna": anna, "berit": berit, "first": first.id, "second": second.id, "hers": hers.id}


@contextmanager
def copy_of(url: str) -> Iterator[str]:
    """A copy of a database as it is now: what restoring a backup made at this moment
    would give."""
    base = os.environ["DATABASE_URL"]
    name = f"permitnav_restored_{uuid.uuid4().hex[:8]}"
    source = conninfo_to_dict(url)["dbname"]
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(
            sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
                sql.Identifier(name), sql.Identifier(str(source))
            )
        )
    try:
        yield make_conninfo(base, dbname=name)
    finally:
        with psycopg.connect(base, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def backup(corpus: str) -> Iterator[tuple[str, dict[str, uuid.UUID], str]]:
    """A database with people's conversations, and a copy of it as it was: what restoring
    last night's backup would give. Yields (the live database, the ids, the copy)."""
    ids = filled(corpus)
    with copy_of(corpus) as restored:
        yield corpus, ids, restored


def ledger(url: str, where: Path) -> Ledger:
    return Ledger(Directory(where), lambda: psycopg.connect(url))


def test_every_deletion_reaches_the_list_and_the_list_names_nobody(
    corpus: str, tmp_path: Path
) -> None:
    ids = filled(corpus)
    kept = ledger(corpus, tmp_path)
    assert kept.push() == 0 and Directory(tmp_path).names() == []
    Conversations(corpus).delete(ids["anna"], ids["first"])
    assert Account(lambda: psycopg.connect(corpus)).delete(ids["berit"])
    assert kept.waiting() == 3  # a conversation; an account and the conversation in it
    assert kept.push() == 3 and kept.waiting() == 0 and kept.push() == 0
    (name,) = Directory(tmp_path).names()
    text = (tmp_path / name).read_text(encoding="utf-8")
    entries = [json.loads(line) for line in text.splitlines()]
    assert {(e["kind"], e["id"]) for e in entries} == {
        ("conversation", str(ids["first"])),
        ("conversation", str(ids["hers"])),
        ("user", str(ids["berit"])),
    }
    assert all(set(e) == {"kind", "id", "deleted_at"} for e in entries)
    for theirs in (BERIT, ANNA, QUESTION, "Berits", "uid-berit"):
        assert theirs not in text
    # A later deletion goes into an object of its own: nothing on the list is ever changed.
    Conversations(corpus).delete(ids["anna"], ids["second"])
    assert kept.push() == 1 and len(Directory(tmp_path).names()) == 2
    assert (tmp_path / name).read_text(encoding="utf-8") == text


def test_a_restored_backup_does_not_keep_what_was_deleted_after_it(
    backup: tuple[str, dict[str, uuid.UUID], str], tmp_path: Path
) -> None:
    live, ids, restored = backup
    # After the backup: Anna deletes a conversation, Berit deletes her account.
    Conversations(live).delete(ids["anna"], ids["first"])
    assert Account(lambda: psycopg.connect(live)).delete(ids["berit"])
    assert ledger(live, tmp_path).push() == 3
    # The backup is restored: all of it is back, and its own note of deletions is empty.
    assert count(restored, "conversation") == 3 and count(restored, "app_user") == 2
    assert count(restored, "deletion_record") == 0

    found = ledger(restored, tmp_path).replay()

    assert (found.objects, found.listed, found.accounts) == (1, 3, 1)
    assert rows(restored, "SELECT id FROM conversation") == [(ids["second"],)]
    assert rows(restored, "SELECT email FROM app_user") == [(ANNA,)]
    assert count(restored, "message") == 2  # the one conversation Anna kept
    # It is noted as deleted there too, and as already on the list.
    assert count(restored, "deletion_record") == 3
    assert ledger(restored, tmp_path).waiting() == 0
    # Applied again, and applied to the database that was never restored: nothing to do.
    again = ledger(restored, tmp_path).replay()
    assert (again.conversations, again.accounts) == (0, 0)
    untouched = ledger(live, tmp_path).replay()
    assert (untouched.conversations, untouched.accounts) == (0, 0)
    assert count(live, "conversation") == 1 and count(live, "app_user") == 1


def test_the_service_removes_what_a_restore_brought_back_before_it_serves_anyone(
    corpus: str, tmp_path: Path, caplog
) -> None:
    site = Site(corpus)
    machine(site.provider)
    kept = ledger(corpus, tmp_path)
    site.app = create_app(site.service, token=TOKEN, auth=site.auth, store=site.store, ledger=kept)
    with site.browser(ANNA) as anna, site.browser(BERIT) as berit:
        for one in (anna, anna, berit):
            assert one.post("/ask", json={"question": QUESTION}).status_code == 200
        hers = [c["id"] for c in berit.get("/conversations").json()["conversations"]]
    with copy_of(corpus) as restored:  # last night's backup, were it restored
        with site.browser(ANNA) as anna:
            assert anna.get("/auth/config").json()["deletions_replayed"] is True
            mine = [c["id"] for c in anna.get("/conversations").json()["conversations"]]
            assert len(mine) == 2 and Directory(tmp_path).names() == []
            # Each way of deleting is on the list as soon as it has answered.
            assert anna.post("/conversations/delete", json={"id": mine[0]}).status_code == 200
            assert len(Directory(tmp_path).names()) == 1
            assert anna.post("/conversations/delete-all").json() == {"deleted": 1}
            assert len(Directory(tmp_path).names()) == 2
            assert anna.post("/account/delete", json={"confirm": ANNA}).status_code == 200
            assert len(Directory(tmp_path).names()) == 3 and kept.waiting() == 0

        # The backup is restored and the service is started over it.
        assert count(restored, "conversation") == 3 and count(restored, "app_user") == 2
        again = Site(restored)
        again.app = create_app(
            again.service,
            token=TOKEN,
            auth=again.auth,
            store=again.store,
            ledger=ledger(restored, tmp_path),
        )
        with again.browser() as first_visitor:
            assert first_visitor.get("/health").status_code == 200
            # Already gone when the first request is answered: Anna, and all she had.
            assert rows(restored, "SELECT email FROM app_user") == [(BERIT,)]
            assert [str(c) for (c,) in rows(restored, "SELECT id FROM conversation")] == hers
        assert count(restored, "user_session") == 1  # Berit's own, untouched
    assert "removed what a restore brought back: 2 conversations, 1 accounts" in caplog.text
    assert ANNA not in caplog.text


class Down:
    """A list that cannot be reached, then can."""

    def __init__(self, inner: Directory) -> None:
        self.inner, self.down = inner, True

    def put(self, name: str, body: bytes) -> None:
        if self.down:
            raise LedgerError("the deletion list could not be reached (TimeoutError)")
        self.inner.put(name, body)

    def names(self) -> list[str]:
        if self.down:
            raise LedgerError("the deletion list could not be reached (TimeoutError)")
        return self.inner.names()

    def get(self, name: str) -> bytes:
        return self.inner.get(name)


def test_a_list_that_cannot_be_reached_never_stops_a_deletion_or_the_start(
    corpus: str, tmp_path: Path, caplog
) -> None:
    site = Site(corpus)
    with site.browser(ANNA) as anna:
        for _ in range(2):
            assert anna.post("/ask", json={"question": QUESTION}).status_code == 200
    store = Down(Directory(tmp_path))
    kept = Ledger(store, lambda: psycopg.connect(corpus))
    site.app = create_app(site.service, token=TOKEN, auth=site.auth, store=site.store, ledger=kept)
    with site.browser(ANNA) as anna:  # the service starts although the list cannot be read
        assert "the deletion list was not applied" in caplog.text
        assert anna.post("/conversations/delete-all").json() == {
            "deleted": 2
        }  # deleted all the same
        assert kept.waiting() == 2 and Directory(tmp_path).names() == []
        assert "deletions not written to the list yet" in caplog.text
    store.down = False
    assert kept.push() == 2 and kept.waiting() == 0  # written by the next try
    assert ANNA not in caplog.text and QUESTION not in caplog.text


def test_a_list_this_version_cannot_read_removes_nothing(corpus: str, tmp_path: Path) -> None:
    ids = filled(corpus)
    lines = [
        {
            "kind": "conversation",
            "id": str(ids["first"]),
            "deleted_at": "2026-11-30T10:00:00+00:00",
        },
        {"kind": "everything", "id": str(uuid.uuid4()), "deleted_at": "2026-11-30T10:00:00+00:00"},
    ]
    (tmp_path / "x.jsonl").write_text("\n".join(json.dumps(e) for e in lines), encoding="utf-8")
    with pytest.raises(LedgerError):
        ledger(corpus, tmp_path).replay()
    assert count(corpus, "conversation") == 3


def test_the_bucket_is_only_ever_added_to_with_the_machines_credential() -> None:
    calls: list[tuple[str, str, bytes | None, dict[str, str]]] = []
    replies: dict[str, tuple[int, bytes]] = {}

    def fetch(method: str, url: str, body: bytes | None, headers: dict[str, str]):
        calls.append((method, url, body, headers))
        if url.startswith("http://169.254.169.254/"):
            return replies.get("token", (200, b'{"access_token": "machine-token"}'))
        for part, reply in replies.items():
            if part in url:
                return reply
        return 200, b"{}"

    bucket = Bucket("the-bucket", "deletions/", fetch)
    bucket.put("a.jsonl", b"{}\n")
    method, url, body, headers = calls[-1]
    assert method == "POST" and body == b"{}\n"
    assert url.startswith("https://storage.googleapis.com/upload/storage/v1/b/the-bucket/o?")
    assert "name=deletions%2Fa.jsonl" in url and "ifGenerationMatch=0" in url  # never over one
    assert headers["Authorization"] == "Bearer machine-token"
    assert calls[-2][3] == {"Metadata-Flavor": "Google"}
    replies["upload"] = (412, b"")  # there already: an earlier try got through
    bucket.put("a.jsonl", b"{}\n")
    replies["upload"] = (403, b'{"error": "who@example.org may not"}')
    with pytest.raises(LedgerError) as refused:
        bucket.put("b.jsonl", b"{}\n")
    assert str(refused.value) == "the deletion list was not written (HTTP 403)"  # not its words
    # Listing follows the pages, and gives the names without the prefix.
    pages = iter(
        [
            (
                200,
                json.dumps(
                    {"items": [{"name": "deletions/b.jsonl"}], "nextPageToken": "p2"}
                ).encode(),
            ),
            (
                200,
                json.dumps(
                    {"items": [{"name": "deletions/a.jsonl"}, {"name": "deletions/x.txt"}]}
                ).encode(),
            ),
        ]
    )

    def paged(method: str, url: str, body: bytes | None, headers: dict[str, str]):
        if url.startswith("http://169.254.169.254/"):
            return 200, b'{"access_token": "machine-token"}'
        return next(pages)

    assert Bucket("the-bucket", "deletions", paged).names() == ["a.jsonl", "b.jsonl"]
    replies.clear()
    replies["token"] = (404, b"")
    with pytest.raises(LedgerError, match="no credential"):
        bucket.names()

    def unreachable(method: str, url: str, body: bytes | None, headers: dict[str, str]):
        raise OSError("no route to host for who@example.org")

    with pytest.raises(LedgerError) as away:
        Bucket("the-bucket", "deletions", unreachable).get("a.jsonl")
    assert str(away.value) == "the deletion list could not be reached (OSError)"


def test_where_the_list_is_kept_is_said_or_the_start_stops() -> None:
    assert isinstance(store_from("gs://the-bucket/deletions"), Bucket)
    assert isinstance(store_from(" /var/lib/permitnav/deletions "), Directory)
    for wrong in ("deletions", "gs://", "s3://bucket/x", "http://example.org"):
        with pytest.raises(RuntimeError):
            store_from(wrong)
