"""The list of deletions kept outside the database (permitnav.ledger): that every deletion
reaches it, that it holds ids and nothing else, and that a database restored from a backup
made before the deletions does not keep what was deleted."""

from __future__ import annotations

import json
import os
import threading
import time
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
from permitnav.auth.routes import PAUSED
from permitnav.conversations import Conversations
from permitnav.ledger import (
    COVER_DAYS,
    REFRESH_DAYS,
    Bucket,
    Directory,
    Ledger,
    LedgerError,
    store_from,
)
from tests.test_account import machine
from tests.test_api import AUTH, TOKEN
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


class Outside(Directory):
    """A directory standing in for the bucket: kept where the database's backups do not
    reach, which a plain directory is not taken to be."""

    external = True


def soon(done, seconds: float = 5.0) -> bool:
    """Wait a little for something done in the background."""
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if done():
            return True
        time.sleep(0.02)
    return bool(done())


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
    head, *entries = [json.loads(line) for line in text.splitlines()]
    assert head == {"ledger": 1, "previous": None}  # the first object ever: nothing before it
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
    (later,) = [n for n in Directory(tmp_path).names() if n != name]
    first_line = (tmp_path / later).read_text(encoding="utf-8").splitlines()[0]
    assert json.loads(first_line) == {"ledger": 1, "previous": name}  # each names the one before
    # The same batch has the same name: written twice, it is there once.
    Directory(tmp_path).put(name, text.encode())
    assert len(Directory(tmp_path).names()) == 2


def test_a_deletion_stays_on_the_list_past_every_backup_that_could_hold_it(
    corpus: str, tmp_path: Path
) -> None:
    """The bucket removes an object 30 days after it was made, entries and backups alike
    and in no promised order. So a deletion is written again while it is young enough for
    a backup to hold what it names, and no longer."""
    ids = filled(corpus)
    kept = ledger(corpus, tmp_path)
    Conversations(corpus).delete(ids["anna"], ids["first"])
    assert kept.push() == 1 and kept.push() == 0

    def aged(deleted_days: int, written_days: int) -> None:
        with psycopg.connect(corpus) as conn:
            conn.execute(
                "UPDATE deletion_record SET deleted_at = now() - make_interval(days => %s),"
                " ledgered_at = now() - make_interval(days => %s)",
                (deleted_days, written_days),
            )

    aged(REFRESH_DAYS - 1, REFRESH_DAYS - 1)
    assert kept.push() == 0  # written recently enough
    aged(REFRESH_DAYS + 1, REFRESH_DAYS + 1)
    assert kept.push() == 1 and kept.push() == 0  # written again, in a new object
    aged(COVER_DAYS + 1, REFRESH_DAYS + 1)
    assert kept.push() == 0  # older than any backup that could hold it: no longer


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

    assert (found.objects, found.listed, found.accounts, found.verified) == (1, 3, 1, True)
    assert found.conversations == 2  # Anna's one, and Berit's with her account
    assert rows(restored, "SELECT id FROM conversation") == [(ids["second"],)]
    assert rows(restored, "SELECT email FROM app_user") == [(ANNA,)]
    assert count(restored, "message") == 2  # the one conversation Anna kept
    # It is noted as deleted there too. And because it was back and had to be removed, it
    # goes on the list afresh: a backup made while it was back must not outlive its entry.
    assert count(restored, "deletion_record") == 3
    assert ledger(restored, tmp_path).waiting() == 3
    assert ledger(restored, tmp_path).push() == 3
    assert len(Directory(tmp_path).names()) == 2
    # Applied again: the objects are known, nothing is read and nothing removed. And the
    # database that was never restored reads only what it did not write itself.
    again = ledger(restored, tmp_path).replay()
    assert (again.objects, again.conversations, again.accounts) == (0, 0, 0)
    untouched = ledger(live, tmp_path).replay()
    assert (untouched.objects, untouched.conversations, untouched.accounts) == (1, 0, 0)
    assert ledger(live, tmp_path).waiting() == 0  # nothing was back there: nothing to re-list
    assert count(live, "conversation") == 1 and count(live, "app_user") == 1


def test_the_service_removes_what_a_restore_brought_back_before_it_serves_anyone(
    corpus: str, tmp_path: Path, caplog
) -> None:
    site = Site(corpus)
    machine(site.provider)
    kept = Ledger(Outside(tmp_path), lambda: psycopg.connect(corpus))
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
            # Each way of deleting is on the list right after it has answered (written
            # behind the answer, so that nobody waits for the bucket).
            assert anna.post("/conversations/delete", json={"id": mine[0]}).status_code == 200
            assert soon(lambda: len(Directory(tmp_path).names()) == 1)
            assert anna.post("/conversations/delete-all").json() == {"deleted": 1}
            assert soon(lambda: len(Directory(tmp_path).names()) == 2)
            assert anna.post("/account/delete", json={"confirm": ANNA}).status_code == 200
            assert soon(lambda: len(Directory(tmp_path).names()) == 3 and kept.waiting() == 0)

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
    assert "the deletion list was applied: 3 new objects, 3 deletions on them" in caplog.text
    assert ANNA not in caplog.text
    # A list kept in a plain directory is not claimed as the safeguard.
    plain = Site(corpus)
    plain.app = create_app(
        plain.service,
        token=TOKEN,
        auth=plain.auth,
        store=plain.store,
        ledger=ledger(corpus, tmp_path),
    )
    with plain.browser() as visitor:
        assert "deletions_replayed" not in visitor.get("/auth/config").json()


class Down:
    """A list that cannot be reached, then can."""

    external = True

    def __init__(self, inner: Directory, status: int | None = None) -> None:
        self.inner, self.down, self.status = inner, True, status

    def _away(self) -> LedgerError:
        return LedgerError("the deletion list could not be reached (TimeoutError)", self.status)

    def put(self, name: str, body: bytes) -> None:
        if self.down:
            raise self._away()
        self.inner.put(name, body)

    def names(self) -> list[str]:
        if self.down:
            raise self._away()
        return self.inner.names()

    def get(self, name: str) -> bytes:
        return self.inner.get(name)


def test_nobodys_account_is_served_until_the_list_has_been_applied(
    corpus: str, tmp_path: Path, caplog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A backup is restored and the list cannot be read as the service starts. It starts,
    and goes on answering questions asked with a token; but no account is served, because
    what was deleted after the backup is back in the database until the list is applied.
    It is tried again by itself, and then accounts are served, without what was deleted."""
    site = Site(corpus)
    machine(site.provider)
    with site.browser(ANNA) as anna, site.browser(BERIT) as berit:
        for one in (anna, berit):
            assert one.post("/ask", json={"question": QUESTION}).status_code == 200
    with copy_of(corpus) as restored:
        with site.browser(ANNA) as anna:
            assert anna.post("/account/delete", json={"confirm": ANNA}).status_code == 200
        assert ledger(corpus, tmp_path).push() == 2

        again = Site(restored)
        store = Down(Directory(tmp_path))
        kept = Ledger(store, lambda: psycopg.connect(restored))
        retry = threading.Event()
        real_wait = threading.Event.wait

        def wait(self: threading.Event, timeout: float | None = None) -> bool:
            # The half-minute between tries, cut short for the test once it says so.
            if timeout == 30.0:
                retry.wait(10)
                return real_wait(self, 0.01)
            return real_wait(self, timeout)

        monkeypatch.setattr(threading.Event, "wait", wait)
        again.app = create_app(
            again.service, token=TOKEN, auth=again.auth, store=again.store, ledger=kept
        )
        with again.browser(BERIT) as berit, again.browser() as with_token:
            assert "the deletion list was not applied" in caplog.text
            assert count(restored, "app_user") == 2  # Anna is back in the database
            # No account is served: not hers (were her cookie still valid), not anyone's.
            for path in ("/me", "/conversations"):
                paused = berit.get(path)
                assert (paused.status_code, paused.json()) == (503, {"detail": PAUSED})
            assert berit.post("/ask", json={"question": QUESTION}).status_code == 503
            assert berit.post("/account/export").status_code == 503
            # Answering with a token, which is nobody's account, goes on.
            assert (
                with_token.post("/ask", json={"question": QUESTION}, headers=AUTH).status_code
                == 200
            )
            assert with_token.get("/health").status_code == 200
            # The list can be read again: applied by itself, and accounts are served.
            store.down = False
            retry.set()
            assert soon(lambda: berit.get("/me").status_code == 200)
            assert rows(restored, "SELECT email FROM app_user") == [(BERIT,)]
            assert len(berit.get("/conversations").json()["conversations"]) == 1


def test_a_list_that_is_refused_or_not_there_stops_the_start(corpus: str, tmp_path: Path) -> None:
    """A wrong DELETION_LEDGER (no such bucket, no permission) is not mended by waiting:
    the service does not start claiming a safeguard it does not have."""
    site = Site(corpus)
    for status in (401, 403, 404):
        kept = Ledger(Down(Directory(tmp_path), status), lambda: psycopg.connect(corpus))
        site.app = create_app(
            site.service, token=TOKEN, auth=site.auth, store=site.store, ledger=kept
        )
        with pytest.raises(RuntimeError, match="DELETION_LEDGER cannot be used"), site.browser():
            pass


def test_a_list_that_cannot_be_reached_never_stops_a_deletion(
    corpus: str, tmp_path: Path, caplog
) -> None:
    site = Site(corpus)
    with site.browser(ANNA) as anna:
        for _ in range(2):
            assert anna.post("/ask", json={"question": QUESTION}).status_code == 200
    store = Down(Directory(tmp_path))
    store.down = False
    kept = Ledger(store, lambda: psycopg.connect(corpus))
    site.app = create_app(site.service, token=TOKEN, auth=site.auth, store=site.store, ledger=kept)
    with site.browser(ANNA) as anna:
        store.down = True  # the bucket goes away after the start
        assert anna.post("/conversations/delete-all").json() == {
            "deleted": 2
        }  # deleted all the same
        assert soon(lambda: "deletions not written to the list yet" in caplog.text)
        assert kept.waiting() == 2 and Directory(tmp_path).names() == []
    store.down = False
    assert kept.push() == 2 and kept.waiting() == 0  # written by the next try
    assert ANNA not in caplog.text and QUESTION not in caplog.text


def test_the_housekeeping_writes_what_was_not_written_and_what_the_service_deleted_itself(
    corpus: str, tmp_path: Path
) -> None:
    """Not every deletion comes from a request that writes it at once: an account left
    under an old id is removed at sign-in, and an unfinished deletion by the service. The
    housekeeping, which runs as the service starts and every ten minutes, writes them."""
    site = Site(corpus)
    machine(site.provider)
    with site.browser(ANNA) as anna:
        assert anna.post("/ask", json={"question": QUESTION}).status_code == 200
    with site.browser(ANNA, subject="uid-anna-again"):  # a new id: the old account goes
        pass
    assert count(corpus, "deletion_record") == 2 and Directory(tmp_path).names() == []
    kept = Ledger(Outside(tmp_path), lambda: psycopg.connect(corpus))
    site.app = create_app(site.service, token=TOKEN, auth=site.auth, store=site.store, ledger=kept)
    with site.browser() as visitor:  # the service starts: its housekeeping runs
        assert visitor.get("/health").status_code == 200
        assert soon(lambda: kept.waiting() == 0)
    assert len(Directory(tmp_path).names()) == 1


def entry(kind: str, one: object) -> str:
    return json.dumps({"kind": kind, "id": str(one), "deleted_at": "2026-11-30T10:00:00+00:00"})


def head(previous: str | None = None) -> str:
    return json.dumps({"ledger": 1, "previous": previous})


def served(site: Site) -> int:
    """What a signed-out visitor's request for an account is answered with: 401 when
    accounts are being served, 503 while they are not."""
    with site.browser() as visitor:
        return visitor.get("/me").status_code


def test_a_list_that_cannot_be_read_in_full_serves_no_account_until_the_operator_decides(
    corpus: str, tmp_path: Path, caplog
) -> None:
    """Corrupted or not understood: an object with a broken line, a kind from a later
    version, or no first line. What can be read is still applied (a list of deletions only
    ever adds), but the list may be short of a deletion, so no account is served; not
    silently, and not for ever: the operator looks, and says so."""
    ids = filled(corpus)
    (tmp_path / "x.jsonl").write_text(
        "\n".join(
            [
                head(),
                entry("conversation", ids["first"]),
                entry("everything", uuid.uuid4()),
                "{not json",
                entry("user", "not-an-id"),
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "y.jsonl").write_text(
        "\n".join([head("x.jsonl"), entry("conversation", ids["hers"])]), encoding="utf-8"
    )
    (tmp_path / "z.jsonl").write_text(entry("conversation", ids["second"]), encoding="utf-8")
    kept = Ledger(Outside(tmp_path), lambda: psycopg.connect(corpus))
    looked = kept.inspect()
    assert count(corpus, "conversation") == 3  # looking changes nothing
    assert (looked.unreadable, looked.missing, looked.verified) == (
        ("x.jsonl", "z.jsonl"),
        (),
        False,
    )

    site = Site(corpus)
    site.app = create_app(site.service, token=TOKEN, auth=site.auth, store=site.store, ledger=kept)
    assert served(site) == 503
    assert "the deletion list could not be verified: 2 objects unreadable, 0 missing" in caplog.text
    # Every entry that could be read was applied all the same, the headless object's too.
    assert count(corpus, "conversation") == 0
    # The object read whole is known now; the others are read again each time.
    assert rows(corpus, "SELECT name FROM ledger_object") == [("y.jsonl",)]
    assert kept.replay().objects == 2
    # The operator has looked into each, and says so, with a reason that is kept.
    with pytest.raises(LedgerError, match="say why"):
        kept.accept("x.jsonl", "ok")
    kept.accept("x.jsonl", "a kind from the version rolled back on 1 December")
    assert served(site) == 503  # one is still unread
    kept.accept("z.jsonl", "written by hand in a test of the restore; its one entry is applied")
    assert kept.inspect().verified and served(site) == 401  # accounts are served again
    assert rows(
        corpus,
        "SELECT name, note IS NOT NULL FROM ledger_object WHERE name = ANY(%s) ORDER BY name",
        ["x.jsonl", "y.jsonl", "z.jsonl"],
    ) == [("x.jsonl", True), ("y.jsonl", False), ("z.jsonl", True)]


def test_a_list_with_a_part_missing_serves_no_account_until_the_operator_decides(
    corpus: str, tmp_path: Path, caplog
) -> None:
    """Three deletions after the backup, each in an object that names the one before. The
    middle object is gone from the bucket. The restored database cannot know what it held:
    what is there is applied, and no account is served on that footing."""
    site = Site(corpus)
    machine(site.provider)
    with site.browser(ANNA) as anna:
        for _ in range(3):
            assert anna.post("/ask", json={"question": QUESTION}).status_code == 200
        mine = [c["id"] for c in anna.get("/conversations").json()["conversations"]]
    live = ledger(corpus, tmp_path)
    with copy_of(corpus) as restored:
        written = []
        for one in mine:
            Conversations(corpus).delete(person_id(corpus), uuid.UUID(one))
            assert live.push() == 1
            written.append(next(n for n in Directory(tmp_path).names() if n not in written))
        (tmp_path / written[1]).unlink()  # the middle one is lost

        kept = Ledger(Outside(tmp_path), lambda: psycopg.connect(restored))
        again = Site(restored)
        again.app = create_app(
            again.service, token=TOKEN, auth=again.auth, store=again.store, ledger=kept
        )
        assert served(again) == 503
        assert "could not be verified: 0 objects unreadable, 1 missing" in caplog.text
        assert kept.inspect().missing == (written[1],)
        assert served(again) == 503  # found again at every start: not forgotten once seen
        assert count(restored, "conversation") == 1  # the one whose deletion was on the lost object
        # The operator finds out what it held (here: from the live database's own record),
        # deals with it, and says so.
        Conversations(restored).delete(person_id(restored), uuid.UUID(mine[1]))
        kept.accept(written[1], "lost from the bucket; its one deletion was applied by hand")
        assert served(again) == 401 and count(restored, "conversation") == 0


def person_id(url: str) -> uuid.UUID:
    return rows(url, "SELECT id FROM app_user WHERE email = %s", ANNA)[0][0]


def test_a_database_that_has_kept_a_list_does_not_start_without_one(
    corpus: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rebuilt server whose settings were written again without DELETION_LEDGER would
    serve a restored database with nothing applied. The database remembers that it kept a
    list; without one the service does not start, unless that is said on purpose."""
    filled(corpus)
    for name, value in (
        ("AUTH_ENABLED", "1"),
        ("IDENTITY_PROJECT_ID", "the-project"),
        ("IDENTITY_API_KEY", "k"),
        ("AUTH_PUBLIC_URL", "https://permitnav.example"),
        ("AUTH_SECRET", "s" * 40),
        ("DATABASE_URL", corpus),
    ):
        monkeypatch.setenv(name, value)

    def start(until=lambda: True) -> int:
        from fastapi.testclient import TestClient

        from tests.test_api import FakeService

        with TestClient(create_app(FakeService(), token=TOKEN)) as client:
            assert soon(until)
            return client.get("/health").status_code

    assert start() == 200  # never kept one: starts, and says it has none
    monkeypatch.setenv("DELETION_LEDGER", str(tmp_path))
    Conversations(corpus).delete_all(person_id(corpus))
    assert start(lambda: Directory(tmp_path).names()) == 200  # its housekeeping wrote the list
    monkeypatch.delenv("DELETION_LEDGER")
    with pytest.raises(RuntimeError, match="has kept a list of deletions"):
        start()
    monkeypatch.setenv("DELETION_LEDGER", "off")  # done without, on purpose
    assert start() == 200


def test_more_deletions_than_one_object_holds_are_all_written(
    corpus: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = filled(corpus)
    monkeypatch.setattr("permitnav.ledger.BATCH", 2)
    Conversations(corpus).delete_all(ids["anna"])
    assert Account(lambda: psycopg.connect(corpus)).delete(ids["berit"])
    kept = ledger(corpus, tmp_path)
    assert kept.push() == 4 and kept.waiting() == 0
    assert len(Directory(tmp_path).names()) == 2


def test_the_bucket_is_only_ever_added_to_with_the_machines_credential() -> None:
    calls: list[tuple[str, str, bytes | None, dict[str, str]]] = []
    replies: dict[str, tuple[int, bytes]] = {}

    def fetch(method: str, url: str, body: bytes | None, headers: dict[str, str]):
        calls.append((method, url, body, headers))
        if url.startswith("http://169.254.169.254/"):
            granted = b'{"access_token": "machine-token", "expires_in": 3600}'
            return replies.get("token", (200, granted))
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
    replies["upload"] = (412, b"")  # there already: the name is the content, written before
    bucket.put("a.jsonl", b"{}\n")
    assert [url for _, url, _, _ in calls].count(calls[0][1]) == 1  # the credential is kept
    replies["upload"] = (403, b'{"error": "who@example.org may not"}')
    with pytest.raises(LedgerError) as refused:
        bucket.put("b.jsonl", b"{}\n")
    assert str(refused.value) == "the deletion list was not written (HTTP 403)"  # not its words
    assert refused.value.status == 403 and refused.value.misconfigured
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
        Bucket("the-bucket", "deletions/", fetch).names()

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
