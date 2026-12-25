"""The list of deletions kept outside the database (permitnav.ledger): that every deletion
reaches it, that it holds ids and nothing else, and that a database restored from a backup
made before the deletions does not keep what was deleted."""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from permitnav import cli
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
from tests.test_auth import ANNA, id_token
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


class Unwritable(Outside):
    """The bucket as it is when writing to it fails and reading still works."""

    def put(self, name: str, body: bytes) -> None:
        raise LedgerError("the deletion list was not written (HTTP 503)", 503)


def outside(url: str, where: Path) -> Ledger:
    return Ledger(Outside(where), lambda: psycopg.connect(url))


def soon(done, seconds: float = 5.0) -> bool:
    """Wait a little for something done in the background."""
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if done():
            return True
        time.sleep(0.02)
    return bool(done())


def lines_of(where: Path, name: str) -> list[dict]:
    return [json.loads(line) for line in (where / name).read_text(encoding="utf-8").splitlines()]


def with_deletions(where: Path) -> list[str]:
    """The objects that list a deletion (not the hourly ones that only say the list is alive)."""
    return [name for name in Directory(where).names() if len(lines_of(where, name)) > 1]


def app_with(site: Site, kept: Ledger | None, **more):
    site.app = create_app(
        site.service, token=TOKEN, auth=site.auth, store=site.store, ledger=kept, **more
    )
    return site.app


def start(site: Site) -> None:
    """The service starts (and stops again): what it does at its start is done."""
    with site.browser() as visitor:
        assert visitor.get("/health").status_code == 200


def served(site: Site) -> int:
    """Start the service and ask for an account without a session: 401 when accounts are
    being served, 503 while they are not."""
    with site.browser() as visitor:
        return visitor.get("/me").status_code


def person_id(url: str, email: str = ANNA) -> uuid.UUID:
    return rows(url, "SELECT id FROM app_user WHERE email = %s", email)[0][0]


def entry(kind: str, one: object) -> str:
    return json.dumps(
        {"kind": kind, "id": one if isinstance(one, int) else str(one), "deleted_at": NOW()}
    )


def NOW() -> str:  # noqa: N802
    return datetime.now(UTC).isoformat()


def head(seq: int, previous: str | None = None, written_at: str | None = None) -> str:
    first_line = {"ledger": 3, "list": "the-list", "seq": seq, "previous": previous}
    return json.dumps({**first_line, "written_at": written_at or NOW()})


def questions(kept: Ledger) -> list[str]:
    return [one.id for one in kept.inspect().open]


def at(kept: Ledger, days_ago: float) -> Ledger:
    """The same list and database, as it was that many days ago (for writing old objects)."""
    then = datetime.now(UTC) - timedelta(days=days_ago)
    return Ledger(kept._store, kept._connect, now=lambda: then)  # type: ignore[attr-defined]


# --- the list itself ------------------------------------------------------------------------


def test_every_deletion_reaches_the_list_and_the_list_names_nobody(
    corpus: str, tmp_path: Path
) -> None:
    ids = filled(corpus)
    kept = ledger(corpus, tmp_path)
    # Nothing deleted yet: the first object only says that the list is alive, and from when.
    assert kept.push() == 0
    (alive,) = Directory(tmp_path).names()
    (first_line,) = lines_of(tmp_path, alive)
    assert set(first_line) == {"ledger", "list", "seq", "previous", "written_at"}
    assert len(first_line["list"]) == 32  # this list's own id, made at its first object
    assert (first_line["seq"], first_line["previous"]) == (1, None)
    assert kept.push() == 0 and Directory(tmp_path).names() == [alive]  # one an hour, not a call

    Conversations(corpus).delete(ids["anna"], ids["first"])
    assert Account(lambda: psycopg.connect(corpus)).delete(ids["berit"])
    assert kept.waiting() == 3  # a conversation; an account and the conversation in it
    assert kept.push() == 3 and kept.waiting() == 0 and kept.push() == 0
    (name,) = with_deletions(tmp_path)
    text = (tmp_path / name).read_text(encoding="utf-8")
    first_line, *entries = lines_of(tmp_path, name)
    assert (first_line["seq"], first_line["previous"]) == (2, alive)  # numbered, linked
    assert {(e["kind"], e["id"]) for e in entries} == {
        ("conversation", str(ids["first"])),
        ("conversation", str(ids["hers"])),
        ("user", str(ids["berit"])),
    }
    # Kinds, ids and times: nothing else is ever written to it.
    assert all(set(e) == {"kind", "id", "deleted_at"} for e in entries)
    for theirs in (BERIT, ANNA, QUESTION, "Berits", "uid-berit", "uid-anna", "example.org"):
        assert theirs not in text
    # A later deletion goes into an object of its own: nothing on the list is ever changed.
    Conversations(corpus).delete(ids["anna"], ids["second"])
    assert kept.push() == 1 and len(with_deletions(tmp_path)) == 2
    assert (tmp_path / name).read_text(encoding="utf-8") == text
    (later,) = [n for n in with_deletions(tmp_path) if n != name]
    assert lines_of(tmp_path, later)[0]["previous"] == name
    assert lines_of(tmp_path, later)[0]["seq"] == 3
    # An object is never written over: put again, the one that is there stays.
    Directory(tmp_path).put(name, b"something else")
    assert (tmp_path / name).read_text(encoding="utf-8") == text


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
    # And with nothing to write for a day, an object is written all the same.
    before = len(Directory(tmp_path).names())
    with psycopg.connect(corpus) as conn:
        conn.execute("UPDATE ledger_object SET written_at = written_at - interval '25 hours'")
    assert kept.push() == 0 and len(Directory(tmp_path).names()) == before + 1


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
    # goes on the list afresh, as deleted now: a backup made while it was back must not
    # outlive its entry, and the entry's time on the list is counted from this removal.
    assert count(restored, "deletion_record") == 3
    assert ledger(restored, tmp_path).waiting() == 3
    assert rows(
        restored,
        "SELECT count(*) FROM deletion_record WHERE deleted_at > now() - interval '1 minute'",
    ) == [(3,)]
    assert ledger(restored, tmp_path).push() == 3
    assert len(with_deletions(tmp_path)) == 2
    # Applied again, and again: the objects are known, nothing is read, nothing changes.
    snapshot = rows(
        restored, "SELECT kind, id, deleted_at, ledgered_at FROM deletion_record ORDER BY id"
    )
    for _ in range(3):
        again = ledger(restored, tmp_path).replay()
        assert (again.objects, again.conversations, again.accounts, again.verified) == (
            0,
            0,
            0,
            True,
        )
    assert (
        rows(restored, "SELECT kind, id, deleted_at, ledgered_at FROM deletion_record ORDER BY id")
        == snapshot
    )
    assert rows(restored, "SELECT id FROM conversation") == [(ids["second"],)]
    # The database that was never restored reads only what it did not write itself, and
    # has nothing to remove and nothing to list again.
    untouched = ledger(live, tmp_path).replay()
    assert (untouched.objects, untouched.conversations, untouched.accounts) == (1, 0, 0)
    assert ledger(live, tmp_path).waiting() == 0
    assert count(live, "conversation") == 1 and count(live, "app_user") == 1


def test_objects_taken_in_after_a_restore_leave_the_chain_with_one_end(
    backup: tuple[str, dict[str, uuid.UUID], str], tmp_path: Path
) -> None:
    """Three objects written after the backup, each naming the one before. The restored
    database takes them in and then writes its own: it must name the last of the three,
    not whichever sorts highest, or the real end would be an object nothing refers to."""
    live, ids, restored = backup
    written: list[str] = []
    for one in (ids["first"], ids["second"]):
        Conversations(live).delete(ids["anna"], one)
        assert ledger(live, tmp_path).push() == 1
        written.append(next(n for n in Directory(tmp_path).names() if n not in written))
    assert Account(lambda: psycopg.connect(live)).delete(ids["berit"])
    assert ledger(live, tmp_path).push() == 2
    written.append(next(n for n in Directory(tmp_path).names() if n not in written))
    assert [lines_of(tmp_path, n)[0]["previous"] for n in written] == [None, written[0], written[1]]
    assert [lines_of(tmp_path, n)[0]["seq"] for n in written] == [1, 2, 3]

    assert ledger(restored, tmp_path).replay().verified
    assert ledger(restored, tmp_path).push() == 4  # what was back, listed afresh
    (newest,) = [n for n in Directory(tmp_path).names() if n not in written]
    first_line = lines_of(tmp_path, newest)[0]
    assert (first_line["seq"], first_line["previous"]) == (4, written[2])


def test_more_deletions_than_one_object_holds_are_all_written(
    corpus: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = filled(corpus)
    monkeypatch.setattr("permitnav.ledger.BATCH", 2)
    Conversations(corpus).delete_all(ids["anna"])
    assert Account(lambda: psycopg.connect(corpus)).delete(ids["berit"])
    kept = ledger(corpus, tmp_path)
    assert kept.push() == 4 and kept.waiting() == 0
    assert len(with_deletions(tmp_path)) == 2


# --- the service: nobody's account is served from a database that may be a restored one -------


def test_the_service_removes_what_a_restore_brought_back_before_it_serves_anyone(
    corpus: str, tmp_path: Path, caplog
) -> None:
    site = Site(corpus)
    machine(site.provider)
    with site.browser(ANNA) as anna, site.browser(BERIT) as berit:
        for one in (anna, anna, berit):
            assert one.post("/ask", json={"question": QUESTION}).status_code == 200
        hers = [c["id"] for c in berit.get("/conversations").json()["conversations"]]
    kept = outside(corpus, tmp_path)
    app_with(site, kept)
    start(site)
    with copy_of(corpus) as restored:  # last night's backup, were it restored
        with site.browser(ANNA) as anna:
            assert anna.get("/auth/config").json()["deletions_replayed"] is True
            mine = [c["id"] for c in anna.get("/conversations").json()["conversations"]]
            assert len(mine) == 2 and with_deletions(tmp_path) == []
            # Each way of deleting is on the list right after it has answered (written
            # behind the answer, so that nobody waits for the bucket).
            assert anna.post("/conversations/delete", json={"id": mine[0]}).status_code == 200
            assert soon(lambda: len(with_deletions(tmp_path)) == 1)
            assert anna.post("/conversations/delete-all").json() == {"deleted": 1}
            assert soon(lambda: len(with_deletions(tmp_path)) == 2)
            assert anna.post("/account/delete", json={"confirm": ANNA}).status_code == 200
            assert soon(lambda: len(with_deletions(tmp_path)) == 3 and kept.waiting() == 0)

        # The backup is restored and the service is started over it.
        assert count(restored, "conversation") == 3 and count(restored, "app_user") == 2
        again = Site(restored)
        app_with(again, outside(restored, tmp_path))
        with again.browser() as first_visitor:
            assert first_visitor.get("/health").status_code == 200
            # Already gone when the first request is answered: Anna, and all she had.
            assert rows(restored, "SELECT email FROM app_user") == [(BERIT,)]
            assert [str(c) for (c,) in rows(restored, "SELECT id FROM conversation")] == hers
        assert count(restored, "user_session") == 1  # Berit's own, untouched
    assert "removed what a restore brought back: 2 conversations, 1 accounts" in caplog.text
    assert "the deletion list was applied: " in caplog.text
    assert ANNA not in caplog.text
    # A list kept in a plain directory is not claimed as the safeguard.
    plain = Site(corpus)
    app_with(plain, ledger(corpus, tmp_path))
    with plain.browser() as visitor:
        assert "deletions_replayed" not in visitor.get("/auth/config").json()


class Down:
    """A list that cannot be reached, then can."""

    external = True

    def __init__(self, inner: Directory, status: int | None = None, error: Exception | None = None):
        self.inner, self.down, self.status, self.error = inner, True, status, error

    def _away(self) -> Exception:
        return self.error or LedgerError(
            "the deletion list could not be reached (TimeoutError)", self.status
        )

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


def quick_retries(monkeypatch: pytest.MonkeyPatch) -> threading.Event:
    """The half-minute between tries at an unreachable list, cut short once the test says."""
    go = threading.Event()
    real_wait = threading.Event.wait

    def wait(self: threading.Event, timeout: float | None = None) -> bool:
        if timeout is not None and 30.0 <= timeout < 600.0:
            real_wait(go, 10)
            return real_wait(self, 0.01)
        return real_wait(self, timeout)

    monkeypatch.setattr(threading.Event, "wait", wait)
    return go


# What a signed-out visitor may still be given while accounts are closed: nothing of anyone's.
OPEN_WHILE_CLOSED = {
    "/health",
    "/auth/config",
    "/auth/email/start",  # says the same to everyone, and signs nobody in
    "/auth/logout",  # ends a session; shows nothing
    "/auth/google/start",
    "/auth/google/callback",  # leads back to the page with "unavailable", signed in to nothing
    "/auth/email/finish:GET",  # the page itself
    "/openapi.json",
    "/docs",
    "/docs/oauth2-redirect",
    "/redoc",
}
BODIES = {
    "/ask": {"question": QUESTION},
    "/ask/stream": {"question": QUESTION},
    "/auth/email/finish": {"code": "the-code", "email": BERIT},
    "/rating": {"trace_id": "a" * 32, "helpful": True},
    "/source": {"version_id": 1},
    "/conversations/open": {"id": str(uuid.uuid4())},
    "/conversations/delete": {"id": str(uuid.uuid4())},
    "/account/delete": {"confirm": BERIT},
    "/feedback": {},
    "/feedback/withdraw": {"code": "x" * 20},
}


@pytest.mark.parametrize("failure", ["unreachable", "a crash while reading it"])
def test_nobodys_account_is_served_until_the_list_has_been_applied(
    corpus: str, tmp_path: Path, caplog, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A backup is restored and the list cannot be read as the service starts. It starts,
    and goes on answering questions asked with a token; but no account is served, on any
    route, because what was deleted after the backup is back in the database until the
    list is applied. It is tried again by itself, and then accounts are served, without
    what was deleted."""
    site = Site(corpus)
    machine(site.provider)
    with site.browser(ANNA) as anna, site.browser(BERIT) as berit:
        for one in (anna, berit):
            assert one.post("/ask", json={"question": QUESTION}).status_code == 200
        her_session = dict(berit.cookies)
    with copy_of(corpus) as restored:
        with site.browser(ANNA) as anna:
            assert anna.post("/account/delete", json={"confirm": ANNA}).status_code == 200
        assert ledger(corpus, tmp_path).push() == 2

        again = Site(restored)
        error = None if failure == "unreachable" else KeyError("items")
        store = Down(Directory(tmp_path), error=error)
        go = quick_retries(monkeypatch)
        app = app_with(again, Ledger(store, lambda: psycopg.connect(restored)))
        with again.browser() as berit, again.browser() as with_token:
            berit.cookies.update(her_session)  # her session, as the backup has it
            assert "the deletion list was not applied" in caplog.text
            assert count(restored, "app_user") == 2  # Anna is back in the database
            # Every route there is, asked with a valid session: none gives anything of an
            # account, and none is left out of this by being added later.
            for route in app.routes:
                path = getattr(route, "path", "")
                for method in sorted(getattr(route, "methods", None) or []):
                    if method in ("HEAD", "OPTIONS"):
                        continue
                    if path in OPEN_WHILE_CLOSED or f"{path}:{method}" in OPEN_WHILE_CLOSED:
                        continue
                    if not hasattr(route, "endpoint") or path.startswith("/assets"):
                        continue
                    sent = berit.request(method, path, json=BODIES.get(path, {}))
                    if sent.status_code == 200 and "text/html" in sent.headers["content-type"]:
                        continue  # the page itself (/, /privacy, /account): nothing of hers
                    assert sent.status_code == 503, (method, path, sent.status_code)
                    assert sent.json() == {"detail": PAUSED}, (method, path)
            # Nobody is signed in meanwhile either: no account is made or found.
            again.provider.replies["accounts:signInWithEmailLink"] = (
                200,
                {"idToken": id_token(sub="uid-new", email="new@example.org")},
            )
            assert (
                with_token.post(
                    "/auth/email/finish", json={"code": "c" * 8, "email": "new@example.org"}
                ).status_code
                == 503
            )
            assert count(restored, "app_user") == 2
            # Answering with a token, which is nobody's account, goes on.
            assert (
                with_token.post("/ask", json={"question": QUESTION}, headers=AUTH).status_code
                == 200
            )
            assert with_token.get("/health").status_code == 200
            # The list can be read again: applied by itself, and accounts are served.
            store.down = False
            go.set()
            assert soon(lambda: berit.get("/me").status_code == 200)
            assert rows(restored, "SELECT email FROM app_user") == [(BERIT,)]
            assert len(berit.get("/conversations").json()["conversations"]) == 1


def test_an_app_whose_start_never_ran_serves_no_account(corpus: str, tmp_path: Path) -> None:
    """Closed until the list has been applied, not open until something closes it."""
    site = Site(corpus)
    app_with(site, outside(corpus, tmp_path))
    visitor = site.browser()  # not entered: the start-up has not run
    assert visitor.get("/me").status_code == 503
    assert visitor.get("/health").status_code == 200
    plain = Site(corpus)  # with no list there is nothing to wait for
    assert plain.browser().get("/me").status_code == 401


def test_a_list_that_is_refused_or_not_there_stops_the_start(corpus: str, tmp_path: Path) -> None:
    """A wrong DELETION_LEDGER (no such bucket, no permission) is not mended by waiting:
    the service does not start claiming a safeguard it does not have."""
    site = Site(corpus)
    for status in (401, 403, 404):
        kept = Ledger(Down(Directory(tmp_path), status), lambda: psycopg.connect(corpus))
        app_with(site, kept)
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
    app_with(site, kept)
    start(site)
    with site.browser(ANNA) as anna:
        store.down = True  # the bucket goes away after the start
        assert anna.post("/conversations/delete-all").json() == {
            "deleted": 2
        }  # deleted all the same
        assert soon(lambda: "deletions not written to the list yet" in caplog.text)
        assert kept.waiting() == 2 and with_deletions(tmp_path) == []
        assert anna.get("/me").status_code == 200  # and accounts stay served: it was applied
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
    kept = outside(corpus, tmp_path)
    app_with(site, kept)
    with site.browser() as visitor:  # the service starts: its housekeeping runs
        assert visitor.get("/health").status_code == 200
        assert soon(lambda: kept.waiting() == 0)
    assert len(with_deletions(tmp_path)) == 1


# --- a list that is not all there: closed until the operator has decided ----------------------


def test_a_list_that_cannot_be_read_in_full_serves_no_account_until_the_operator_decides(
    corpus: str, tmp_path: Path, caplog
) -> None:
    """Corrupted or not understood: an object with a broken line, a kind from a later
    version, an id that is not one, or no first line. What can be read is still applied (a
    list of deletions only ever adds), but the list may be short of a deletion, so no
    account is served; not silently, and not for ever: the operator looks, and says so."""
    ids = filled(corpus)
    (tmp_path / "x.jsonl").write_text(
        "\n".join(
            [
                head(1),
                entry("conversation", ids["first"]),
                entry("everything", uuid.uuid4()),
                "{not json",
                entry("user", "not-an-id"),
                entry("user", 5),
                "[1, 2]",
            ]
        ),
        encoding="utf-8",
    )
    (tmp_path / "y.jsonl").write_text(
        "\n".join([head(2, "x.jsonl"), entry("conversation", ids["hers"])]), encoding="utf-8"
    )
    (tmp_path / "z.jsonl").write_text(entry("conversation", ids["second"]), encoding="utf-8")
    kept = outside(corpus, tmp_path)
    assert questions(kept) == ["unreadable:x.jsonl", "unreadable:z.jsonl"]
    assert count(corpus, "conversation") == 3 and count(corpus, "ledger_question") == 0

    site = Site(corpus)
    app_with(site, kept)
    assert served(site) == 503
    assert "2 open question(s) (unreadable:x.jsonl, unreadable:z.jsonl)" in caplog.text
    # Every entry that could be read was applied all the same, the headless object's too.
    assert count(corpus, "conversation") == 0
    # The object read whole is known now; the others are read again each time.
    assert rows(corpus, "SELECT name, seq FROM ledger_object") == [("y.jsonl", 2)]
    assert kept.replay().objects == 2
    # Nothing is written to the list while it is in question.
    assert kept.waiting() == 3
    with pytest.raises(LedgerError, match="while a question is open"):
        kept.push()
    assert sorted(Directory(tmp_path).names()) == ["x.jsonl", "y.jsonl", "z.jsonl"]
    # The operator has looked into each, and says so, with a reason that is kept.
    with pytest.raises(LedgerError, match="say why"):
        kept.accept("unreadable:x.jsonl", "ok")
    with pytest.raises(LedgerError, match="no such open question"):
        kept.accept("unreadable:y.jsonl", "there is nothing wrong with this one")
    kept.accept("unreadable:x.jsonl", "a kind from the version rolled back on 1 December")
    assert served(site) == 503  # one is still open
    kept.accept("unreadable:z.jsonl", "written by hand in a test; its one entry is applied")
    assert questions(kept) == []
    # Decided about, they are not read again: nothing is "new", and the operator's tools
    # are not kept closed by them. The one whose first line could be read holds its number,
    # the other holds none. Looked at before the service starts again: open, it writes to
    # the list at once, in the background.
    assert kept.inspect().objects == 0
    numbered = [("x.jsonl", 1), ("y.jsonl", 2)]
    assert rows(corpus, "SELECT name, seq FROM ledger_object ORDER BY seq") == numbered
    assert served(site) == 401  # accounts are served again
    assert soon(lambda: kept.waiting() == 0)  # and the service, open again, writes on
    newest = max(Directory(tmp_path).names(), key=lambda n: len(n))
    assert lines_of(tmp_path, newest)[0]["seq"] == 3 and questions(kept) == []
    assert rows(corpus, "SELECT name, seq FROM ledger_object ORDER BY seq") == [
        *numbered,
        (newest, 3),
    ]
    assert rows(corpus, "SELECT id, note FROM ledger_question ORDER BY id") == [
        (
            "unreadable:x.jsonl",
            "accepted by the operator: a kind from the version rolled back on 1 December",
        ),
        (
            "unreadable:z.jsonl",
            "accepted by the operator: written by hand in a test; its one entry is applied",
        ),
    ]


def test_an_object_that_is_not_what_was_written_under_its_name_is_not_trusted(
    corpus: str, tmp_path: Path
) -> None:
    """An object is named by a hash of what it holds. One that still reads as lines but has
    lost its last line, or had a character changed, is not "read in full"."""
    ids = filled(corpus)
    live = ledger(corpus, tmp_path)
    Conversations(corpus).delete_all(ids["anna"])
    assert live.push() == 2
    (name,) = with_deletions(tmp_path)
    path = tmp_path / name
    whole = path.read_text(encoding="utf-8")
    with copy_of(corpus) as fresh:  # a database that has not taken the object in
        with psycopg.connect(fresh) as conn:
            conn.execute("DELETE FROM ledger_object")
        kept = outside(fresh, tmp_path)
        assert questions(kept) == []
        path.write_text("\n".join(whole.splitlines()[:-1]) + "\n", encoding="utf-8")  # cut short
        assert questions(kept) == [f"unreadable:{name}"]
        path.write_text(whole.replace('"conversation"', '"user"', 1), encoding="utf-8")
        assert questions(kept) == [f"unreadable:{name}"]
        path.write_text(whole, encoding="utf-8")
        assert questions(kept) == []


def deleted_one_by_one(site: Site, corpus: str, tmp_path: Path, mine: list[str]) -> list[str]:
    """Each of Anna's conversations deleted and written to the list in an object of its own."""
    live, written = ledger(corpus, tmp_path), []
    before = set(Directory(tmp_path).names())
    for one in mine:
        Conversations(corpus).delete(person_id(corpus), uuid.UUID(one))
        assert live.push() == 1
        written.append(next(n for n in Directory(tmp_path).names() if n not in before))
        before.add(written[-1])
    return written


def three_conversations(site: Site) -> list[str]:
    with site.browser(ANNA) as anna:
        for _ in range(3):
            assert anna.post("/ask", json={"question": QUESTION}).status_code == 200
        return [c["id"] for c in anna.get("/conversations").json()["conversations"]]


def test_a_list_with_a_part_missing_serves_no_account_until_the_operator_decides(
    corpus: str, tmp_path: Path, caplog, capsys
) -> None:
    """Three deletions after the backup, in objects numbered one after the other. The
    middle object is gone from the bucket. The restored database cannot know what it held:
    what is there is applied, and no account is served on that footing."""
    site = Site(corpus)
    machine(site.provider)
    mine = three_conversations(site)
    with copy_of(corpus) as restored:
        written = deleted_one_by_one(site, corpus, tmp_path, mine)
        lost = (tmp_path / written[1]).read_bytes()
        (tmp_path / written[1]).unlink()  # the middle one is lost

        kept = outside(restored, tmp_path)
        again = Site(restored)
        app_with(again, kept)
        assert served(again) == 503
        gap = f"gap:{written[2]}"
        assert f"1 open question(s) ({gap})" in caplog.text
        (asked,) = kept.inspect().open
        assert asked.id == gap and "1 object(s) are missing before" in asked.said
        assert "numbers 2 to 2" in asked.said
        assert served(again) == 503  # found again at every start
        assert count(restored, "conversation") == 1  # its deletion was on the lost object
        # The operator is told what accepting would mean.
        cli._unverified(kept.inspect())
        told = capsys.readouterr().out
        assert f"IN QUESTION  {gap}" in told and "may be back" in told
        # The question does not go away with its evidence: the object that showed the gap
        # is removed too (as the bucket would, in time), and it is still open.
        shown = (tmp_path / written[2]).read_bytes()
        (tmp_path / written[2]).unlink()
        assert served(again) == 503 and gap in questions(kept)
        # Put right for real (the lost object recovered): the question closes by itself.
        (tmp_path / written[2]).write_bytes(shown)
        (tmp_path / written[1]).write_bytes(lost)
        assert served(again) == 401 and count(restored, "conversation") == 0
        assert rows(restored, "SELECT note FROM ledger_question WHERE id = %s", gap) == [
            ("put right: found so at a later look",)
        ]


def test_a_gap_the_operator_cannot_mend_is_accepted_for_what_it_is(
    corpus: str, tmp_path: Path
) -> None:
    site = Site(corpus)
    machine(site.provider)
    mine = three_conversations(site)
    with copy_of(corpus) as restored:
        written = deleted_one_by_one(site, corpus, tmp_path, mine)
        (tmp_path / written[1]).unlink()
        kept = outside(restored, tmp_path)
        again = Site(restored)
        app_with(again, kept)
        assert served(again) == 503
        why = "lost from the bucket and past recovery; one deletion may be back"
        kept.accept(f"gap:{written[2]}", why)
        assert served(again) == 401
        assert count(restored, "conversation") == 1  # and it is back: that was accepted


def test_a_list_that_is_not_where_it_is_looked_for_serves_no_account(
    corpus: str, tmp_path: Path, caplog
) -> None:
    """The setting names a place that holds nothing (a mistyped prefix, another bucket, a
    directory that is not mounted). That is not "nothing was deleted": the database knows
    objects it wrote there not long ago, and they are not there."""
    site = Site(corpus)
    machine(site.provider)
    mine = three_conversations(site)
    written = deleted_one_by_one(site, corpus, tmp_path, mine[:1])
    with copy_of(corpus) as restored:  # the backup knows the first object
        deleted_one_by_one(site, corpus, tmp_path, mine[1:])
        elsewhere = tmp_path / "typo"
        kept = outside(restored, elsewhere)
        assert questions(kept) == [f"absent:{written[0]}"]
        again = Site(restored)
        app_with(again, kept)
        assert served(again) == 503
        assert f"absent:{written[0]}" in caplog.text
        assert count(restored, "conversation") == 2  # what was deleted since is still there...
        assert served(again) == 503  # ...and stays unserved, however often it is looked at
        # ...and is gone once the list is looked for in the right place: the object the
        # database knew is there after all, and the question closes by itself.
        app_with(again, outside(restored, tmp_path))
        assert served(again) == 401 and count(restored, "conversation") == 0


def test_an_old_backup_and_a_list_looked_for_in_the_wrong_place_is_not_served_either(
    corpus: str, tmp_path: Path
) -> None:
    """A backup so old that everything it knows of the list is past the age at which the
    bucket removes: none of those objects can be expected to be there, so their absence
    proves nothing. But then the newest object it knows of is weeks old, and one is
    written every day: that is asked about, and does not answer itself by waiting."""
    site = Site(corpus)
    machine(site.provider)
    mine = three_conversations(site)
    old = ledger(corpus, tmp_path)
    Conversations(corpus).delete(person_id(corpus), uuid.UUID(mine[0]))
    assert at(old, 27).push() == 1  # written 27 days ago, and known to the backup
    (name,) = Directory(tmp_path).names()
    with copy_of(corpus) as restored:
        Conversations(corpus).delete(person_id(corpus), uuid.UUID(mine[1]))
        assert old.push() == 1
        kept = outside(restored, tmp_path / "typo")
        assert questions(kept) == [f"end:{name}"]
        again = Site(restored)
        app_with(again, kept)
        assert served(again) == 503 and count(restored, "conversation") == 2
        with psycopg.connect(restored) as conn:  # two more days go by: no younger, no wiser
            conn.execute("UPDATE ledger_object SET written_at = written_at - interval '2 days'")
        assert served(again) == 503
        # Looked for in the right place, the list is found and applied, and its newest
        # object is today's: the old object is not the list's end after all, and the
        # question about it closes by itself.
        app_with(again, outside(restored, tmp_path))
        assert served(again) == 401 and count(restored, "conversation") == 1
        assert rows(restored, "SELECT note FROM ledger_question WHERE id = %s", f"end:{name}") == [
            ("put right: found so at a later look",)
        ]


def test_a_list_that_stopped_being_written_is_asked_about_at_the_next_start(
    corpus: str, tmp_path: Path, caplog, capsys
) -> None:
    """Writing to the list had been failing for three days when the database was lost, so
    nothing after the backup is new on it: the deletions of those days are on no list. The
    newest object anywhere is three days old, and one is written every day: no account is
    served until the operator has said what that means."""
    site = Site(corpus)
    machine(site.provider)
    mine = three_conversations(site)
    kept = outside(corpus, tmp_path)
    assert at(kept, 3).push() == 0  # the last object written: three days ago
    (name,) = Directory(tmp_path).names()
    with copy_of(corpus) as restored:  # the backup knows it
        Conversations(corpus).delete(person_id(corpus), uuid.UUID(mine[0]))  # never listed
        back = outside(restored, tmp_path)
        looked = back.inspect()
        assert looked.objects == 0 and [one.id for one in looked.open] == [f"end:{name}"]
        assert "deletions made after that time are not on it" in looked.open[0].said
        again = Site(restored)
        app_with(again, back)
        assert served(again) == 503
        assert f"end:{name}" in caplog.text
        cli._unverified(back.inspect())
        assert "one is written every hour" in capsys.readouterr().out
        back.accept(f"end:{name}", "writing had failed since 28 November; three days are lost")
        assert served(again) == 401
    # The same age of the list on a service that is running and was verified when it
    # started is said, loudly, and closes nothing: its database is not a restored one.
    running = kept.inspect(ask_end=False)
    assert running.verified and running.stale_h is not None and running.stale_h > 70


def test_an_object_taken_in_when_already_old_is_not_missed_when_the_bucket_removes_it(
    backup: tuple[str, dict[str, uuid.UUID], str], tmp_path: Path
) -> None:
    """What must still be in the bucket is reckoned from when an object was written, not
    from when this database took it in: after a restore the two can be weeks apart."""
    live, ids, restored = backup
    Conversations(live).delete(ids["anna"], ids["first"])
    assert at(ledger(live, tmp_path), 27).push() == 1
    assert ledger(live, tmp_path).push() == 0  # and today's, so that the list is alive
    old = min(Directory(tmp_path).names(), key=lambda n: lines_of(tmp_path, n)[0]["seq"])
    kept = ledger(restored, tmp_path)
    assert kept.replay().verified and count(restored, "ledger_object") == 2
    (tmp_path / old).unlink()  # the bucket removes it at thirty days
    assert questions(kept) == []


def test_an_answer_about_the_lists_end_does_not_hold_for_ever(corpus: str, tmp_path: Path) -> None:
    """Writing to the list fails; the service is restarted; the operator answers that the
    list ends where it does. Writing goes on failing, a backup is made with that answer in
    it, someone deletes a conversation (on no list), and the backup is restored. The
    answer was about a moment: at this start the same question is asked again."""
    site = Site(corpus)
    machine(site.provider)
    mine = three_conversations(site)
    assert at(ledger(corpus, tmp_path), 0.2).push() == 0  # the last object written: hours ago
    (name,) = Directory(tmp_path).names()
    kept = Ledger(Unwritable(tmp_path), lambda: psycopg.connect(corpus))  # and writing fails
    app_with(site, kept)
    assert served(site) == 503 and questions(kept) == [f"end:{name}"]
    kept.accept(f"end:{name}", "writing to the bucket is failing; looking into it")
    assert served(site) == 401
    with copy_of(corpus) as backup:  # the nightly backup, the answer in it
        Conversations(corpus).delete(person_id(corpus), uuid.UUID(mine[0]))  # reaches no list
        with psycopg.connect(backup) as conn:  # restored a day later
            conn.execute("UPDATE ledger_question SET closed_at = closed_at - interval '1 day'")
            conn.execute("UPDATE ledger_object SET written_at = written_at - interval '1 day'")
        back = Ledger(Unwritable(tmp_path), lambda: psycopg.connect(backup))
        assert questions(back) == [f"end:{name}"]
        again = Site(backup)
        app_with(again, back)
        assert served(again) == 503  # asked again, not found answered
        assert rows(backup, "SELECT closed_at IS NULL, note FROM ledger_question") == [(True, None)]
        back.accept(f"end:{name}", "restored from the backup of 2 December; a day may be lost")
        assert served(again) == 401
    # Within the time the end is allowed to be old, the answer stands (a second start
    # minutes later does not ask again).
    assert served(site) == 401


def test_a_gap_is_never_closed_by_its_objects_growing_old(corpus: str, tmp_path: Path) -> None:
    """The list lost everything below an object that is young. Nobody answers for weeks.
    The question must still be there: it is closed by the missing objects coming back, or
    by the operator, and by nothing else."""
    site = Site(corpus)
    machine(site.provider)
    mine = three_conversations(site)
    with copy_of(corpus) as restored:
        written = deleted_one_by_one(site, corpus, tmp_path, mine)
        (tmp_path / written[0]).unlink()
        (tmp_path / written[1]).unlink()  # only the third is left: number 3, the oldest there
        kept = outside(restored, tmp_path)
        again = Site(restored)
        app_with(again, kept)
        gap = f"gap:{written[2]}"
        assert served(again) == 503 and questions(kept) == [gap]
        for days in (23.5, 24.5, 26, 40):  # it ages past every threshold the look has
            with psycopg.connect(restored) as conn:
                conn.execute(
                    "UPDATE ledger_object SET written_at = now() - make_interval(secs => %s)",
                    (days * 86400,),
                )
            assert gap in questions(kept), days
            kept.replay(ask_end=False)
            assert rows(restored, "SELECT closed_at FROM ledger_question WHERE id = %s", gap) == [
                (None,)
            ], days


def test_another_list_found_where_ours_should_be_is_not_taken_for_it(
    corpus: str, tmp_path: Path, caplog
) -> None:
    """The setting names a place where some other list lives (another deployment's prefix).
    It is whole, numbered and written to every hour, and nothing of ours is young enough to
    be missed there. It is still not our list, and nothing on it is applied."""
    site = Site(corpus)
    machine(site.provider)
    mine = three_conversations(site)
    ours = ledger(corpus, tmp_path / "ours")
    assert at(ours, 27).push() == 0  # all this database knows of its list is weeks old
    with copy_of(corpus) as restored, copy_of(corpus) as another:
        with psycopg.connect(another) as conn:  # some other deployment, with a list of its own
            conn.execute("DELETE FROM ledger_object")
            conn.execute("DELETE FROM ledger_list")
        theirs = ledger(another, tmp_path / "theirs")
        Conversations(another).delete(person_id(another), uuid.UUID(mine[0]))
        assert theirs.push() == 1
        (name,) = Directory(tmp_path / "theirs").names()
        kept = outside(restored, tmp_path / "theirs")  # ours, looking in their place
        assert f"foreign:{name}" in questions(kept)
        again = Site(restored)
        app_with(again, kept)
        assert served(again) == 503
        assert count(restored, "conversation") == 3  # nothing of their list was applied to ours
        assert f"foreign:{name}" in caplog.text


def test_nothing_is_written_past_an_object_the_database_has_not_taken_in(
    corpus: str, tmp_path: Path
) -> None:
    """An upload reached the bucket and its answer was lost, so the database does not know
    the object. The next thing written must not take the same number: the object is taken
    in first."""
    ids = filled(corpus)
    kept = ledger(corpus, tmp_path)
    Conversations(corpus).delete(ids["anna"], ids["first"])
    assert kept.push() == 1
    with psycopg.connect(corpus) as conn:  # the answer to the upload never came
        conn.execute("DELETE FROM ledger_object")
        conn.execute("UPDATE deletion_record SET ledgered_at = NULL")
    Conversations(corpus).delete(ids["anna"], ids["second"])
    with pytest.raises(LedgerError, match="has not taken in"):
        kept.push()
    assert len(Directory(tmp_path).names()) == 1
    assert kept.replay().verified  # looked at first: taken in, nothing wrong
    assert kept.push() == 2
    numbers = sorted(lines_of(tmp_path, n)[0]["seq"] for n in Directory(tmp_path).names())
    assert numbers == [1, 2] and questions(kept) == []


def test_two_objects_with_one_number_are_a_question(corpus: str, tmp_path: Path) -> None:
    ids = filled(corpus)
    (tmp_path / "a.jsonl").write_text(head(1), encoding="utf-8")
    (tmp_path / "b.jsonl").write_text(
        "\n".join([head(2, "a.jsonl"), entry("conversation", ids["first"])]), encoding="utf-8"
    )
    (tmp_path / "c.jsonl").write_text(head(2, "a.jsonl"), encoding="utf-8")
    kept = ledger(corpus, tmp_path)
    (asked,) = kept.replay().open
    assert asked.id == "gap:c.jsonl" and "both number 2: two writers" in asked.said
    assert count(corpus, "conversation") == 2  # what could be read was applied


def test_a_service_that_is_running_closes_when_its_list_loses_a_part(
    corpus: str, tmp_path: Path, caplog, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Looked at every ten minutes, not only at the start. And when it closes itself over
    that, it does not also ask about the list's end, which grows old only because nothing
    is written while it is closed."""
    site = Site(corpus)
    machine(site.provider)
    three_conversations(site)
    kept = outside(corpus, tmp_path)
    app = app_with(site, kept)
    start(site)
    go = quick_retries(monkeypatch)
    with site.browser(ANNA) as anna:
        assert soon(lambda: len(Directory(tmp_path).names()) == 1)  # its first object
        (name,) = Directory(tmp_path).names()
        assert anna.get("/me").status_code == 200
        body = (tmp_path / name).read_bytes()
        (tmp_path / name).unlink()  # the bucket has lost it
        app.state.housekeeping()
        assert anna.get("/me").status_code == 503
        assert f"can no longer be verified: 1 open question(s) (absent:{name})" in caplog.text
        with psycopg.connect(corpus) as conn:  # hours pass while it is closed
            conn.execute("UPDATE ledger_object SET written_at = written_at - interval '5 hours'")
        (tmp_path / name).write_bytes(body)  # recovered from the bucket's soft delete
        go.set()
        assert soon(lambda: anna.get("/me").status_code == 200)  # open again, nothing asked
        assert questions(Ledger(Outside(tmp_path), kept._connect)) != []  # a start would ask
        assert rows(corpus, "SELECT id FROM ledger_question WHERE closed_at IS NULL") == []


def test_an_entry_that_was_not_here_is_listed_as_of_its_object_not_of_now(
    backup: tuple[str, dict[str, uuid.UUID], str], tmp_path: Path
) -> None:
    """A deletion the restored database never had the row of is noted as listed when its
    object was written: it is due to be written again counting from then, not from the
    restore, or the object could leave the bucket before the entry is renewed."""
    live, ids, restored = backup
    extra = Conversations(live).thread(ids["anna"], None)
    Conversations(live).save(extra, QUESTION, answered(live), DAY)  # made after the backup
    Conversations(live).delete(ids["anna"], extra.id)
    assert at(ledger(live, tmp_path), 19).push() == 1
    assert ledger(live, tmp_path).push() == 0
    found = ledger(restored, tmp_path).replay()
    assert (found.conversations, found.verified) == (0, True)
    ((age,),) = rows(
        restored,
        "SELECT extract(day FROM now() - ledgered_at)::int FROM deletion_record WHERE id = %s",
        extra.id,
    )
    assert age == 19


def test_the_nightly_check_says_when_the_list_needs_a_person(
    corpus: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    ids = filled(corpus)
    monkeypatch.setenv("DATABASE_URL", corpus)
    monkeypatch.setenv("DELETION_LEDGER", str(tmp_path))
    check = argparse.Namespace(action="check", name=None, reason=None)
    kept = ledger(corpus, tmp_path)
    assert kept.push() == 0 and cli.cmd_deletions(check) == 0
    assert "DELETION LIST OK" in capsys.readouterr().out
    Conversations(corpus).delete(ids["anna"], ids["first"])
    with psycopg.connect(corpus) as conn:
        conn.execute("UPDATE deletion_record SET deleted_at = now() - interval '3 hours'")
    assert cli.cmd_deletions(check) == 1
    assert "1 deletions not written to the list for over an hour" in capsys.readouterr().out
    assert kept.push() == 1 and cli.cmd_deletions(check) == 0
    capsys.readouterr()
    with psycopg.connect(corpus) as conn:
        conn.execute("UPDATE ledger_object SET written_at = written_at - interval '9 hours'")
    assert cli.cmd_deletions(check) == 1
    assert "DELETION LIST NEEDS ATTENTION: end:" in capsys.readouterr().out


def test_a_question_put_right_and_found_wrong_again_is_asked_again(
    corpus: str, tmp_path: Path
) -> None:
    """A wrong place, found out and mended: the question closes by itself. A backup is made
    with that closed question in it. Conversations are deleted, and the backup is restored
    with the setting wrong again. That it was put right once does not answer for now."""
    site = Site(corpus)
    machine(site.provider)
    mine = three_conversations(site)
    written = deleted_one_by_one(site, corpus, tmp_path, mine[:1])
    wrong = outside(corpus, tmp_path / "typo")
    assert wrong.replay().open[0].id == f"absent:{written[0]}"  # a start in the wrong place
    assert outside(corpus, tmp_path).replay().verified  # the setting is mended
    assert rows(corpus, "SELECT note FROM ledger_question") == [
        ("put right: found so at a later look",)
    ]
    with copy_of(corpus) as restored:  # the backup, with the closed question in it
        deleted_one_by_one(site, corpus, tmp_path, mine[1:])
        again = Site(restored)
        back = outside(restored, tmp_path / "typo")  # restored with the setting wrong again
        app_with(again, back)
        assert served(again) == 503 and questions(back) == [f"absent:{written[0]}"]
        assert count(restored, "conversation") == 2  # what was deleted since is not served


def test_accepting_an_unreadable_object_applies_what_can_be_read_of_it_first(
    corpus: str, tmp_path: Path
) -> None:
    """The newest object has a line of junk at its end: its name's hash no longer fits, but
    its deletions still read. The operator accepts it before any look has applied it (the
    list could not be reached as the service started). Set aside, it is never read again:
    so what can be read of it is applied by the accepting itself."""
    site = Site(corpus)
    machine(site.provider)
    mine = three_conversations(site)
    with copy_of(corpus) as restored:
        written = deleted_one_by_one(site, corpus, tmp_path, mine[:2])
        damaged = tmp_path / written[1]
        damaged.write_bytes(damaged.read_bytes() + b"junk\n")
        back = outside(restored, tmp_path)
        assert questions(back) == [f"unreadable:{written[1]}"]
        assert count(restored, "conversation") == 3  # nothing has been applied yet
        back.accept(f"unreadable:{written[1]}", "a line of junk at its end; its two lines read")
        assert count(restored, "conversation") == 1  # applied before it was set aside
        assert questions(back) == [] and back.inspect().objects == 0
        again = Site(restored)
        app_with(again, back)
        assert served(again) == 401


def test_the_operators_own_tools_read_nothing_before_the_list_is_applied(
    backup: tuple[str, dict[str, uuid.UUID], str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
) -> None:
    """After a restore and before the service has started, the database holds what its
    owner deleted. The review tool and the copy made for a person are closed too."""
    live, ids, restored = backup
    Conversations(live).delete(ids["anna"], ids["first"])
    assert ledger(live, tmp_path).push() == 1
    monkeypatch.setenv("DATABASE_URL", restored)
    monkeypatch.setenv("DELETION_LEDGER", str(tmp_path))
    blank = dict.fromkeys(("message", "purpose", "reason", "trace", "address"))
    asked = argparse.Namespace(
        action="show", conversation=str(ids["first"]), operator="the-operator", who=False, days=30,
        **{**blank, "purpose": "incident", "reason": "looking into the restore"},
    )  # fmt: skip
    assert cli.cmd_review(asked) == 1
    assert "the deletion list has not been applied to this database" in capsys.readouterr().out
    assert count(restored, "content_access") == 0
    # Nor is anything written to the list by hand from a database that has not caught up.
    before = Directory(tmp_path).names()
    pushing = argparse.Namespace(action="push", name=None, reason=None)
    assert cli.cmd_deletions(pushing) == 1 and Directory(tmp_path).names() == before
    assert "not written" in capsys.readouterr().out
    # And with the setting gone from the tool's own environment, on a database that has
    # kept a list, the tools stay closed too.
    with psycopg.connect(restored) as conn:
        conn.execute(
            "INSERT INTO ledger_object (name, seq, written_at) VALUES ('kept.jsonl', 1, now())"
        )
    monkeypatch.delenv("DELETION_LEDGER")
    assert cli.cmd_review(asked) == 1
    assert "DELETION_LEDGER is not set here" in capsys.readouterr().out
    monkeypatch.setenv("DELETION_LEDGER", str(tmp_path))
    with psycopg.connect(restored) as conn:
        conn.execute("DELETE FROM ledger_object")
    assert ledger(restored, tmp_path).replay().conversations == 1
    assert cli.cmd_review(asked) == 1  # applied: and the conversation is gone
    assert "no such conversation" in capsys.readouterr().out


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

    def begin(until=lambda: True) -> int:
        from fastapi.testclient import TestClient

        from tests.test_api import FakeService

        with TestClient(create_app(FakeService(), token=TOKEN)) as client:
            assert soon(until)
            return client.get("/health").status_code

    assert begin() == 200  # never kept one: starts, and says it has none
    monkeypatch.setenv("DELETION_LEDGER", str(tmp_path))
    Conversations(corpus).delete_all(person_id(corpus))
    assert begin(lambda: with_deletions(tmp_path)) == 200  # its housekeeping wrote the list
    monkeypatch.delenv("DELETION_LEDGER")
    with pytest.raises(RuntimeError, match="has kept a list of deletions"):
        begin()
    # Not knowing whether it kept one is not "it did not": the start stops then too.
    monkeypatch.setattr(
        Ledger, "used", lambda self: (_ for _ in ()).throw(psycopg.OperationalError("away"))
    )
    with pytest.raises(RuntimeError, match="is not known"):
        begin()
    monkeypatch.undo()
    monkeypatch.setenv("DATABASE_URL", corpus)
    for name, value in (
        ("AUTH_ENABLED", "1"),
        ("IDENTITY_PROJECT_ID", "the-project"),
        ("IDENTITY_API_KEY", "k"),
        ("AUTH_PUBLIC_URL", "https://permitnav.example"),
        ("AUTH_SECRET", "s" * 40),
        ("DELETION_LEDGER", "off"),  # done without, on purpose
    ):
        monkeypatch.setenv(name, value)
    assert begin() == 200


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
