"""A person's own account as a whole (permitnav.account): that deleting it removes all of
it, here and at the sign-in service, or none of it; and that the copy of one's data holds
everything kept about the person and nothing of anyone else."""

from __future__ import annotations

import argparse
import json
import stat
import threading
import time
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from permitnav import cli
from permitnav import quota as quotas
from permitnav.account import Account, Unfinished, Unsure, remove
from permitnav.api import (
    DELETION_UNKNOWN,
    EXPORT_TOO_OFTEN,
    NOT_DELETED,
    NOT_FINISHED,
    WRONG_CONFIRMATION,
    create_app,
)
from permitnav.auth.identity import (
    NOT_PERMITTED,
    NOT_REMOVED,
    UNCONFIRMED,
    UNREACHABLE,
    IdentityError,
)
from permitnav.auth.routes import Limiter
from permitnav.conversations import Conversations
from permitnav.evals.judge import Verdict
from permitnav.quota import Quota
from tests.test_api import AUTH, TOKEN
from tests.test_auth import ANNA, PROJECT, SECRET, Provider, platform
from tests.test_conversations import BERIT, FOLLOW_ON, QUESTION, Site, answered, count, person, rows

pytestmark = pytest.mark.db

DAY = date(2026, 6, 1)
TRACE, OTHER_TRACE = "a" * 32, "b" * 32
ISSUER = f"https://securetoken.google.com/{PROJECT}"
OWNED = ("user_session", "conversation", "message", "message_citation", "message_source")


def machine(provider: Provider, token: str = "machine-token") -> None:
    """The machine's own credential, as Google Cloud hands it to a server."""
    provider.replies["token"] = (200, {"access_token": token, "expires_in": 3000})


def filled(url: str) -> tuple[Conversations, uuid.UUID, uuid.UUID]:
    """Anna with two conversations (one answer judged) and Berit with one."""
    store, anna, berit = Conversations(url), person(url), person(url, "uid-berit", BERIT)
    first = store.thread(anna, None)
    store.save(first, QUESTION, answered(url), DAY, TRACE, asked_as_of=DAY)
    store.judged(TRACE, "judge-v1", "completed", Verdict(None, False, ("two years",), "no source"))
    store.save(store.thread(anna, None), FOLLOW_ON, answered(url), DAY, None)
    store.save(store.thread(berit, None), "Berits fråga?", answered(url), DAY, OTHER_TRACE)
    return store, anna, berit


# --- deleting -------------------------------------------------------------------------------


def test_deleting_an_account_removes_everything_it_owns_and_nothing_of_anyone_elses(
    corpus: str,
) -> None:
    _, anna, berit = filled(corpus)
    limit = Quota(SECRET, 5, corpus)
    assert isinstance(limit.take(anna), date)
    shown = count(corpus, "source_shown")
    theirs = rows(corpus, "SELECT id FROM conversation WHERE user_id = %s", anna)
    asked: list[tuple[str, str]] = []

    assert Account(lambda: psycopg.connect(corpus)).delete(anna, lambda *who: asked.append(who))

    assert asked == [("https://idp", "uid-anna")]  # the sign-in service was told whose
    assert rows(corpus, "SELECT email FROM app_user") == [(BERIT,)]
    assert count(corpus, "conversation") == 1 and count(corpus, "message") == 2  # Berit's
    assert count(corpus, "message_judgement") == 0  # the judge's words went with the answer
    assert rows(corpus, "SELECT user_id FROM conversation") == [(berit,)]
    # What stays is not hers: that it was deleted, the legal text shown, the day's count.
    gone = set(rows(corpus, "SELECT kind, id FROM deletion_record"))
    assert gone == {("user", anna)} | {("conversation", one) for (one,) in theirs}
    assert count(corpus, "source_shown") == shown
    assert rows(corpus, "SELECT questions FROM usage_day") == [(1,)]
    # A second time there is nothing to delete, and the service is not asked again.
    assert not Account(lambda: psycopg.connect(corpus)).delete(anna, lambda *who: asked.append(who))
    assert len(asked) == 1


def test_an_account_the_sign_in_service_could_not_remove_is_not_deleted_at_all(
    corpus: str,
) -> None:
    _, anna, _ = filled(corpus)
    before = {table: count(corpus, table) for table in (*OWNED, "app_user", "deletion_record")}

    def refused(issuer: str, subject: str) -> None:
        raise IdentityError(UNREACHABLE)

    with pytest.raises(IdentityError):
        Account(lambda: psycopg.connect(corpus)).delete(anna, refused)
    assert {table: count(corpus, table) for table in before} == before
    # Certainly not removed there: nothing is left waiting to be deleted later.
    assert rows(
        corpus, "SELECT count(*) FROM app_user WHERE deletion_requested_at IS NOT NULL"
    ) == [(0,)]
    account = Account(lambda: psycopg.connect(corpus))
    assert account.finish_pending(lambda *who: None, older_than_s=0) == (0, 0)
    assert count(corpus, "app_user") == before["app_user"]


def pending(url: str) -> list[tuple]:
    return rows(url, "SELECT email FROM app_user WHERE deletion_requested_at IS NOT NULL")


def test_a_deletion_left_half_done_is_completed_without_the_person(corpus: str) -> None:
    """Both directions of a failure between the two systems, and the process stopping in
    between: each leaves the account marked, and the service completes it by itself."""
    _, anna, berit = filled(corpus)
    account = Account(lambda: psycopg.connect(corpus))
    asked: list[str] = []

    # 1. The sign-in service removed its account, then the database went away.
    def removes_then_the_database_goes(issuer: str, subject: str) -> None:
        asked.append(subject)
        raise psycopg.OperationalError("server closed the connection unexpectedly")

    with pytest.raises(Unfinished) as first:
        account.delete(anna, removes_then_the_database_goes)
    assert str(first.value) == "OperationalError"  # the kind of failure, nothing of her
    assert pending(corpus) == [(ANNA,)] and count(corpus, "conversation") == 3  # still here

    # 2. No answer came from the sign-in service: not known whether it removed it.
    def no_answer(issuer: str, subject: str) -> None:
        raise IdentityError(UNCONFIRMED)

    with pytest.raises(Unfinished):
        account.delete(berit, no_answer)
    assert sorted(pending(corpus)) == [(ANNA,), (BERIT,)]

    # A deletion still under way is left alone; one that has waited is completed. The
    # service is asked again, which does no harm: already gone counts as removed.
    assert account.finish_pending(lambda *who: asked.append(who[1])) == (0, 0)
    still_down = account.finish_pending(no_answer, older_than_s=0)
    assert still_down == (0, 2) and count(corpus, "app_user") == 2  # tried again next time
    assert account.finish_pending(lambda *who: asked.append(who[1]), older_than_s=0) == (2, 0)
    assert sorted(asked) == ["uid-anna", "uid-anna", "uid-berit"]
    assert count(corpus, "app_user") == 0 and count(corpus, "message") == 0
    assert {kind for kind, _ in rows(corpus, "SELECT kind, id FROM deletion_record")} == {
        "user",
        "conversation",
    }
    assert account.finish_pending(lambda *who: None, older_than_s=0) == (0, 0)


def test_a_mark_is_taken_off_only_by_the_request_that_set_it(corpus: str) -> None:
    """A first request did not finish (no answer from the sign-in service, which had in
    fact removed its account). A second one is refused outright. The deletion is still
    owed: the second failure must not take the first one's mark off and report that
    nothing was deleted."""
    _, anna, berit = filled(corpus)
    account = Account(lambda: psycopg.connect(corpus))

    def no_answer(issuer: str, subject: str) -> None:
        raise IdentityError(UNCONFIRMED)

    def refused(issuer: str, subject: str) -> None:
        raise IdentityError(NOT_PERMITTED)

    with pytest.raises(Unfinished):
        account.delete(anna, no_answer)
    with pytest.raises(Unfinished):  # not IdentityError: "nothing was deleted" is not said
        account.delete(anna, refused)
    assert pending(corpus) == [(ANNA,)]
    # A request refused from the start leaves no mark, and its account is left alone by
    # the routine even when it had read the list before the mark came off.
    with pytest.raises(IdentityError):
        account.delete(berit, refused)
    with psycopg.connect(corpus) as conn:
        assert remove(conn, berit, marked=True) is None  # no longer asked for: not removed
    assert account.finish_pending(lambda *who: None, older_than_s=0) == (1, 0)
    assert rows(corpus, "SELECT email FROM app_user") == [(BERIT,)]


def test_when_it_is_not_known_whether_the_request_was_written_down_neither_is_said(
    corpus: str,
) -> None:
    site = Site(corpus)
    machine(site.provider)
    real = site.auth.accounts.connect
    state = {"fail": 0}

    def connect() -> psycopg.Connection:
        if state["fail"]:
            state["fail"] -= 1
            raise psycopg.OperationalError("the database went away")
        return real()

    with site.browser(ANNA) as anna:
        site.app = create_app(
            site.service,
            token=TOKEN,
            auth=site.auth,
            store=site.store,
            account=Account(connect),
        )
    with site.browser(ANNA) as anna:
        # The mark could not be written, and could not be looked at again either.
        state["fail"] = 2
        unknown = anna.post("/account/delete", json={"confirm": ANNA})
        assert (unknown.status_code, unknown.json()) == (503, {"detail": DELETION_UNKNOWN})
        # The mark could not be written, and is known not to be there: nothing happened.
        state["fail"] = 1
        nothing = anna.post("/account/delete", json={"confirm": ANNA})
        assert (nothing.status_code, nothing.json()) == (503, {"detail": NOT_DELETED})
        assert pending(corpus) == [] and count(corpus, "app_user") == 1
    with pytest.raises(Unsure):
        state["fail"] = 2
        Account(connect).delete(person(corpus, "uid-x", "x@example.org"), lambda *who: None)


def test_a_deletion_cut_short_by_a_restart_is_completed_by_the_service_itself(
    corpus: str, caplog
) -> None:
    """The process stopped between asking the sign-in service and committing: all that is
    left is the mark. The service completes it, here and at the sign-in service: not at
    the moment it starts (whoever restored a backup has ten minutes to look at the accounts
    it lists as marked), but at its next round."""
    site = Site(corpus)
    machine(site.provider)
    with site.browser(ANNA) as anna, site.browser(BERIT) as berit:
        for one in (anna, berit):
            assert one.post("/ask", json={"question": QUESTION}).status_code == 200
    with psycopg.connect(corpus) as conn:
        conn.execute(
            "UPDATE app_user SET deletion_requested_at = now() - interval '10 minutes'"
            " WHERE email = %s",
            (ANNA,),
        )
        conn.execute("INSERT INTO usage_day (subject_key, day) VALUES ('old', current_date - 90)")
    site.provider.calls.clear()
    with site.browser() as nobody:  # the service starts, and does not wait for this
        assert nobody.get("/health").status_code == 200
        deadline = time.monotonic() + 10
        while count(corpus, "usage_day") and time.monotonic() < deadline:
            time.sleep(0.05)
        assert count(corpus, "usage_day") == 0  # old counts go without anybody asking
        assert count(corpus, "app_user") == 2 and site.provider.calls == []  # not yet
        site.app.state.housekeeping()  # the next round, ten minutes on
    assert ("accounts:delete", {"localId": f"uid-{ANNA}"}) in site.provider.calls
    assert rows(corpus, "SELECT email FROM app_user") == [(BERIT,)]
    assert count(corpus, "conversation") == 1
    assert "account deletions completed: 1; still waiting: 0" in caplog.text
    assert ANNA not in caplog.text


def test_the_operator_exports_and_deletes_by_address_for_a_person_who_cannot_sign_in(
    corpus: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    site = Site(corpus)
    machine(site.provider)
    monkeypatch.setattr("permitnav.auth.routes.from_environment", lambda: site.auth)
    with site.browser(ANNA) as anna, site.browser(BERIT) as berit:
        assert anna.post("/ask", json={"question": QUESTION}).status_code == 200
        assert berit.post("/ask", json={"question": "Berits fråga?"}).status_code == 200

    def run(action: str, email: str, **more) -> int:
        given = {"action": action, "email": email, "role": None, "out": None, "yes": True}
        given |= {"reason": "she wrote in on 30 November asking for it", "operator": "the-operator"}
        return cli.cmd_users(argparse.Namespace(**{**given, **more}))

    out = tmp_path / "copy.json"
    # A copy holds her conversations: not made without a reason and a name, and on record.
    assert run("export", ANNA, out=str(out), reason=None) == 1
    assert run("export", ANNA, out=str(out), operator="") == 1
    assert not out.exists() and count(corpus, "content_access") == 0
    assert run("export", " Anna@Example.org ", out=str(out)) == 0
    assert rows(corpus, "SELECT actor, command, purpose FROM content_access") == [
        ("the-operator", "copy for the person", "request")
    ]
    copy = json.loads(out.read_text(encoding="utf-8"))
    assert copy["account"]["email"] == ANNA and len(copy["conversations"]) == 1
    assert stat.S_IMODE(out.stat().st_mode) == 0o600  # a person's questions: the owner's alone
    with pytest.raises(FileExistsError):
        run("export", ANNA, out=str(out))  # never over a file that is there
    assert json.loads(out.read_text(encoding="utf-8")) == copy
    assert run("export", "nobody@example.org", out=str(tmp_path / "none.json")) == 1
    assert not (tmp_path / "none.json").exists()

    # The sign-in service refuses: said as it is, with how far it got, and nothing is gone.
    site.provider.replies["accounts:delete"] = (429, {})
    assert run("delete", ANNA) == 1
    assert f"0 deleted, 1 not: {NOT_REMOVED} (HTTP 429)" in capsys.readouterr().out
    assert count(corpus, "app_user") == 2
    del site.provider.replies["accounts:delete"]
    assert run("delete", ANNA) == 0
    assert "1 account deleted" in capsys.readouterr().out
    assert rows(corpus, "SELECT email FROM app_user") == [(BERIT,)]
    assert run("delete", ANNA) == 1  # no such account any more


def test_the_sign_in_service_is_asked_to_remove_the_account_with_the_machines_credential() -> None:
    provider = Provider()
    machine(provider)
    removing = platform(provider)
    removing.delete_account(ISSUER, "uid-anna")
    assert provider.calls == [("token", ""), ("accounts:delete", {"localId": "uid-anna"})]
    removing.prepare_removal()
    removing.delete_account(ISSUER, "uid-berit")  # the credential is kept while it is valid
    assert [name for name, _ in provider.calls].count("token") == 1

    seen: list[tuple[str, dict[str, str]]] = []

    def fetch(url: str, body: bytes | None, headers: dict[str, str]):
        seen.append((url, headers))
        return provider(url, body, headers)

    asking = platform(provider)
    asking._fetch = fetch  # type: ignore[attr-defined]
    asking.delete_account(ISSUER, "uid-anna")
    assert seen[0][1] == {"Metadata-Flavor": "Google"}
    url, headers = seen[1]
    assert url == f"https://identitytoolkit.googleapis.com/v1/projects/{PROJECT}/accounts:delete"
    assert headers["Authorization"] == "Bearer machine-token" and "key=" not in url


@pytest.mark.parametrize(
    ("reply", "reason"),
    [
        ((200, {}), None),
        ((400, {"error": {"message": "USER_NOT_FOUND"}}), None),  # already gone: removed
        ((400, {"error": {"message": "INVALID_ID"}}), f"{NOT_REMOVED} (HTTP 400)"),
        ((404, {}), f"{NOT_REMOVED} (HTTP 404)"),  # a wrong project: not "sign-in refused"
        ((429, {}), f"{NOT_REMOVED} (HTTP 429)"),
        ((401, {}), NOT_PERMITTED),
        ((403, {"error": {"status": "PERMISSION_DENIED"}}), NOT_PERMITTED),
        ((503, {}), UNCONFIRMED),  # its own failure: it may or may not have removed it
    ],
)
def test_only_an_account_known_to_be_gone_counts_as_removed(
    reply: tuple[int, dict], reason: str | None
) -> None:
    provider = Provider()
    machine(provider)
    provider.replies["accounts:delete"] = reply
    if reason is None:
        platform(provider).delete_account(ISSUER, "uid-anna")
        return
    with pytest.raises(IdentityError) as refused:
        platform(provider).delete_account(ISSUER, "uid-anna")
    assert refused.value.reason == reason


def test_without_the_machines_credential_nothing_is_asked_and_nothing_counts_as_removed() -> None:
    for reply in ((404, {}), (200, {}), (200, {"access_token": ""}), (200, ["not", "a", "token"])):
        provider = Provider()
        provider.replies["token"] = reply
        with pytest.raises(IdentityError) as refused:
            platform(provider).delete_account(ISSUER, "uid-anna")
        assert refused.value.reason == UNREACHABLE
        assert [name for name, _ in provider.calls] == ["token"]
    provider = Provider()
    provider.down = True
    with pytest.raises(IdentityError) as never_asked:
        platform(provider).delete_account(ISSUER, "uid-anna")
    assert never_asked.value.reason == UNREACHABLE  # no credential: certainly not removed
    # Asked, and the reply never came: not known, which is said as such.
    asked = platform(provider)
    asked._credential = lambda: "machine-token"  # type: ignore[attr-defined]
    with pytest.raises(IdentityError) as no_reply:
        asked.delete_account(ISSUER, "uid-anna")
    assert no_reply.value.reason == UNCONFIRMED
    # An account another provider vouched for is not this one's to remove: left alone.
    other = Provider()
    platform(other).delete_account("https://idp", "uid-anna")
    assert other.calls == []


def test_a_deletion_that_did_not_finish_here_is_finished_and_never_handed_on(corpus: str) -> None:
    """The sign-in service removed its account and the commit here did not happen. The
    person is not told that nothing was deleted; asking again finishes it; and if they sign
    in again instead (the service gives the address a new id), the account left behind is
    removed with all it held, not given to the new one."""
    site = Site(corpus)
    machine(site.provider)
    removed: list[str] = []

    def removes_then_the_database_goes(issuer: str, subject: str) -> None:
        removed.append(subject)
        raise psycopg.OperationalError("server closed the connection unexpectedly")

    with site.browser(ANNA) as anna:
        assert anna.post("/ask", json={"question": QUESTION}).status_code == 200
        site.auth.identity.delete_account = removes_then_the_database_goes  # type: ignore[method-assign]
        failed = anna.post("/account/delete", json={"confirm": ANNA})
        assert (failed.status_code, failed.json()) == (503, {"detail": NOT_FINISHED})
        assert "Nothing was deleted" not in NOT_FINISHED
        assert removed == [f"uid-{ANNA}"] and count(corpus, "conversation") == 1
        assert pending(corpus) == [(ANNA,)]  # written down: it will be completed
    (old,) = rows(corpus, "SELECT id FROM app_user")
    (kept,) = rows(corpus, "SELECT id FROM conversation")
    # She signs in again instead of asking twice: a new id for the same address.
    with site.browser(ANNA, subject="uid-anna-again") as again:
        assert again.get("/conversations").json() == {"conversations": []}
        assert again.get("/me").json()["email"] == ANNA
    ((now_hers,),) = rows(corpus, "SELECT subject FROM app_user")
    assert now_hers == "uid-anna-again" and count(corpus, "message") == 0
    assert set(rows(corpus, "SELECT kind, id FROM deletion_record")) == {
        ("user", old[0]),
        ("conversation", kept[0]),
    }
    # Another person's account under the same service is not touched by her signing in.
    with site.browser(BERIT) as berit:
        assert berit.post("/ask", json={"question": QUESTION}).status_code == 200
    with site.browser(ANNA, subject="uid-anna-again"):
        pass
    assert count(corpus, "app_user") == 2 and count(corpus, "conversation") == 1


# --- through the site -----------------------------------------------------------------------


def test_a_person_deletes_their_own_account_by_typing_its_address(corpus: str) -> None:
    site = Site(corpus)
    machine(site.provider)
    with site.browser(ANNA) as anna, site.browser(BERIT) as berit:
        for one in (anna, berit):
            assert one.post("/ask", json={"question": QUESTION}).status_code == 200
        # Not by a slip: the address must be typed, and it must be this account's.
        for wrong in ("", "berit@example.org", "yes"):
            refused = anna.post("/account/delete", json={"confirm": wrong})
            assert refused.status_code in (400, 422)
        assert anna.post("/account/delete", json={}).status_code == 422
        slip = anna.post("/account/delete", json={"confirm": BERIT})
        assert slip.json() == {"detail": WRONG_CONFIRMATION}
        assert count(corpus, "app_user") == 2 and "accounts:delete" not in dict(site.provider.calls)

        done = anna.post("/account/delete", json={"confirm": " Anna@Example.org "})
        assert (done.status_code, done.json()) == (200, {"deleted": True})
        assert "Max-Age=0" in done.headers["set-cookie"]  # the browser is signed out
        assert ("accounts:delete", {"localId": f"uid-{ANNA}"}) in site.provider.calls
        assert anna.get("/me").status_code == 401
        assert anna.post("/ask", json={"question": QUESTION}).status_code == 401
        assert rows(corpus, "SELECT email FROM app_user") == [(BERIT,)]
        assert count(corpus, "conversation") == 1
        # Nobody else is touched.
        assert berit.get("/me").json()["email"] == BERIT
        assert len(berit.get("/conversations").json()["conversations"]) == 1


def test_an_account_is_not_deleted_from_another_site_or_with_an_access_token(corpus: str) -> None:
    site = Site(corpus)
    machine(site.provider)
    with site.browser(ANNA) as anna:
        elsewhere = {"Origin": "https://evil.example"}
        sent = anna.post("/account/delete", json={"confirm": ANNA}, headers=elsewhere)
        assert sent.status_code == 403
        with_token = anna.post("/account/delete", json={"confirm": ANNA}, headers=AUTH)
        assert with_token.status_code == 403  # a token is nobody in particular
        assert anna.post("/account/export", headers=AUTH).status_code == 403
        # Another site cannot make her browser save her history to its disk either.
        assert anna.post("/account/export", headers=elsewhere).status_code == 403
        assert anna.get("/account/export").status_code == 405
        assert anna.post("/conversations/delete-all", headers=AUTH).status_code == 403
    with site.browser() as nobody:
        assert nobody.post("/account/delete", json={"confirm": ANNA}).status_code == 401
        assert nobody.post("/account/export").status_code == 401
    assert count(corpus, "app_user") == 1


def test_when_the_sign_in_service_fails_the_account_stays_and_the_person_is_told(
    corpus: str, caplog
) -> None:
    site = Site(corpus)  # no credential for the machine: the service cannot be asked
    with site.browser(ANNA) as anna:
        assert anna.post("/ask", json={"question": QUESTION}).status_code == 200
        failed = anna.post("/account/delete", json={"confirm": ANNA})
        assert (failed.status_code, failed.json()) == (503, {"detail": NOT_DELETED})
        assert anna.get("/me").json()["email"] == ANNA  # still signed in, nothing gone
        assert len(anna.get("/conversations").json()["conversations"]) == 1
        assert count(corpus, "deletion_record") == 0
        assert UNREACHABLE in caplog.text and ANNA not in caplog.text
        # The service may not: said in the log for the operator, in the same words to her.
        machine(site.provider)
        site.provider.replies["accounts:delete"] = (403, {"error": {"message": ANNA}})
        assert anna.post("/account/delete", json={"confirm": ANNA}).status_code == 503
        assert NOT_PERMITTED in caplog.text and ANNA not in caplog.text
        assert pending(corpus) == []  # refused twice: nothing waits to be deleted later
        # No answer from the service: not said to have deleted nothing, and written down.
        site.provider.replies["accounts:delete"] = (503, {})
        unsure = anna.post("/account/delete", json={"confirm": ANNA})
        assert (unsure.status_code, unsure.json()) == (503, {"detail": NOT_FINISHED})
        assert pending(corpus) == [(ANNA,)] and anna.get("/me").status_code == 200
        # Removed there on that try after all: she asks again, and it is done.
        site.provider.replies["accounts:delete"] = (400, {"error": {"message": "USER_NOT_FOUND"}})
        assert anna.post("/account/delete", json={"confirm": ANNA}).status_code == 200
    assert count(corpus, "app_user") == 0


def test_deleting_an_account_and_coming_back_does_not_start_a_new_days_count(corpus: str) -> None:
    site = Site(corpus)
    machine(site.provider)
    site.app = create_app(
        site.service,
        token=TOKEN,
        auth=site.auth,
        store=site.store,
        quota=Quota(SECRET, 2, corpus, burst=Limiter(100, 60.0)),
    )
    with site.browser(ANNA) as anna:
        for _ in range(2):
            assert anna.post("/ask", json={"question": QUESTION}).status_code == 200
        assert anna.post("/ask", json={"question": QUESTION}).status_code == 429
        assert anna.post("/account/delete", json={"confirm": ANNA}).status_code == 200
    # The sign-in service gives the same address a new id once its account was removed.
    with site.browser(ANNA, subject="uid-anna-again") as again:
        assert again.get("/conversations").json() == {"conversations": []}  # a new account
        assert again.post("/ask", json={"question": QUESTION}).status_code == 429
    assert rows(corpus, "SELECT questions FROM usage_day") == [(2,)]


def test_all_conversations_can_be_deleted_and_the_account_kept(corpus: str) -> None:
    site = Site(corpus)
    with site.browser(ANNA) as anna, site.browser(BERIT) as berit:
        for one in (anna, anna, berit):
            assert one.post("/ask", json={"question": QUESTION}).status_code == 200
        ids = {c["id"] for c in anna.get("/conversations").json()["conversations"]}
        assert anna.post("/conversations/delete-all").json() == {"deleted": 2}
        assert anna.get("/conversations").json() == {"conversations": []}
        assert anna.get("/me").json()["email"] == ANNA
        assert anna.post("/conversations/delete-all").json() == {"deleted": 0}
        assert len(berit.get("/conversations").json()["conversations"]) == 1
        elsewhere = {"Origin": "https://evil.example"}
        assert berit.post("/conversations/delete-all", headers=elsewhere).status_code == 403
    recorded = {str(one) for (one,) in rows(corpus, "SELECT id FROM deletion_record")}
    assert recorded == ids and count(corpus, "message") == 2


def test_an_answer_still_being_written_does_not_bring_a_conversation_back(corpus: str) -> None:
    """All conversations are deleted while the first answer of a new one is on its way: the
    answer is not stored when it arrives. A question asked afterwards is."""
    store, anna = Conversations(corpus), person(corpus)
    asked_at = datetime.now(UTC) - timedelta(seconds=20)
    under_way = store.thread(anna, None)  # a new conversation, its answer not written yet
    store.save(store.thread(anna, None), QUESTION, answered(corpus), DAY, TRACE)
    assert store.delete_all(anna) == 1
    late = store.save(under_way, FOLLOW_ON, answered(corpus), DAY, OTHER_TRACE, asked_at=asked_at)
    assert late is None and count(corpus, "conversation") == 0 and count(corpus, "message") == 0
    # Asked after the deletion: kept as ever, with or without a stated time.
    after = datetime.now(UTC) + timedelta(seconds=1)
    assert store.save(store.thread(anna, None), QUESTION, answered(corpus), DAY, asked_at=after)
    assert store.save(store.thread(anna, None), QUESTION, answered(corpus), DAY)
    assert count(corpus, "conversation") == 2
    # At the very same moment: the answer's saving waits for the deletion and then sees it.
    asked = datetime.now(UTC)
    waiting = store.thread(anna, None)
    kept: list[object] = []
    with psycopg.connect(corpus) as deleting:
        deleting.execute(  # as things stand, the question was asked after the last deletion
            "UPDATE app_user SET conversations_deleted_at = %s WHERE id = %s",
            (asked - timedelta(seconds=10), anna),
        )
        deleting.commit()
        deleting.execute(  # a "delete all" after the question, not committed yet
            "UPDATE app_user SET conversations_deleted_at = %s WHERE id = %s",
            (asked + timedelta(seconds=10), anna),
        )
        saving = threading.Thread(
            target=lambda: kept.append(
                store.save(waiting, QUESTION, answered(corpus), DAY, asked_at=asked)
            )
        )
        saving.start()
        saving.join(0.7)
        assert saving.is_alive() and kept == []  # it takes its turn at the account
        deleting.commit()
    saving.join(10)
    assert kept == [None] and count(corpus, "conversation") == 2
    with psycopg.connect(corpus) as conn:  # put back: nothing was deleted "in the future"
        conn.execute(
            "UPDATE app_user SET conversations_deleted_at = %s WHERE id = %s", (asked, anna)
        )
    # And the account's deletion: an answer for an account that is gone is not stored.
    gone = store.thread(anna, None)
    assert Account(lambda: psycopg.connect(corpus)).delete(anna)
    assert store.save(gone, QUESTION, answered(corpus), DAY) is None


# --- the copy -------------------------------------------------------------------------------


def test_the_copy_holds_everything_kept_about_the_person_and_nothing_of_anyone_else(
    corpus: str,
) -> None:
    _, anna, berit = filled(corpus)
    Quota(SECRET, 5, corpus).take(anna)
    account = Account(
        lambda: psycopg.connect(corpus), lambda email: quotas.subject_key(SECRET, email)
    )
    text = "".join(account.export(anna))
    copy = json.loads(text)

    assert copy["format"] == 1 and copy["exported_at"]
    assert copy["account"]["email"] == ANNA
    assert copy["account"]["sign_in_identifier"] == "uid-anna"
    assert copy["account"]["created_at"] and copy["account"]["role"] == "user"
    assert copy["account"]["all_conversations_deleted_at"] is None
    assert [day["questions"] for day in copy["questions_per_day"]] == [1]
    # Counts are kept by address and outlast an account: a day before this account was
    # made may be somebody else's who had the address, and is not in her copy.
    with psycopg.connect(corpus) as conn:
        conn.execute(
            "INSERT INTO usage_day (subject_key, day, questions) VALUES (%s, current_date - 20, 9)",
            (quotas.subject_key(SECRET, ANNA),),
        )
    again = json.loads("".join(account.export(anna)))
    assert [day["questions"] for day in again["questions_per_day"]] == [1]
    assert len(copy["not_included"]) == 4
    first, second = copy["conversations"]
    assert first["title"] == QUESTION and second["title"] == FOLLOW_ON
    asked, told = first["messages"]
    assert asked == {
        "role": "question",
        "at": asked["at"],
        "text": QUESTION,
        "asked_about_date": "2026-06-01",
    }
    assert told["role"] == "answer" and told["text"] and told["kind"] == "answered"
    assert told["rules_as_of"] == "2026-06-01" and told["technical_record"] == TRACE
    assert told["quoted_sources"] and told["quoted_sources"][0]["quotation"]
    assert told["sources_shown_to_the_model"][0]["heading"]
    assert told["automatic_check"]["faithful_to_its_sources"] is False
    assert told["automatic_check"]["unsupported"] == ["two years"]
    assert second["messages"][1]["automatic_check"] is None  # not checked: said, not left out
    # Everything of hers that the database holds is in it, by its text.
    for (kept,) in rows(
        corpus,
        "SELECT m.text FROM message m JOIN conversation c ON c.id = m.conversation_id"
        " WHERE c.user_id = %s",
        anna,
    ):
        assert json.dumps(kept, ensure_ascii=False)[1:-1] in text
    # Nothing of Berit's, and no secret of the session.
    assert "Berits fråga?" not in text and BERIT not in text and OTHER_TRACE not in text
    assert str(berit) not in text and "id_hash" not in text
    # The legal text is named, not repeated: the copy stays the size of what she wrote.
    (longest,) = rows(corpus, "SELECT max(length(text)) FROM source_shown")
    assert longest[0] >= 100
    for (passage,) in rows(corpus, "SELECT text FROM source_shown"):
        assert json.dumps(passage, ensure_ascii=False)[1:-1] not in text


def test_the_copy_of_an_account_with_nothing_in_it_is_still_a_whole_document(corpus: str) -> None:
    anna = person(corpus)
    account = Account(lambda: psycopg.connect(corpus))
    copy = json.loads("".join(account.export(anna)))
    assert copy["conversations"] == [] and copy["questions_per_day"] == []
    assert copy["signed_in_browsers"] == []
    with pytest.raises(LookupError):
        account.export(uuid.uuid4())


def test_a_download_that_stalls_holds_nothing_in_the_database(
    corpus: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The copy is read whole and the database let go before the first piece is handed
    out: a client that stops reading keeps no connection and no open transaction."""
    _, anna, _ = filled(corpus)
    opened: list[psycopg.Connection] = []

    def connect() -> psycopg.Connection:
        opened.append(psycopg.connect(corpus))
        return opened[-1]

    account = Account(connect)
    pieces = account.export(anna)  # nothing read from it yet
    assert len(opened) == 1 and opened[0].closed
    whole = "".join(pieces)
    assert len(json.loads(whole)["conversations"]) == 2
    # Larger than what is kept in memory: the same document, in pieces, from a file.
    monkeypatch.setattr("permitnav.account.SPOOL_BYTES", 200)
    monkeypatch.setattr("permitnav.account.CHUNK_CHARS", 500)
    again = list(account.export(anna))
    assert len(again) > 3 and all(o.closed for o in opened)
    assert json.loads("".join(again))["conversations"] == json.loads(whole)["conversations"]
    with pytest.raises(LookupError):
        account.export(uuid.uuid4())
    assert all(o.closed for o in opened)


def test_a_person_downloads_their_own_copy_and_only_so_often(corpus: str) -> None:
    site = Site(corpus)
    with site.browser(ANNA) as anna, site.browser(BERIT) as berit:
        assert anna.post("/ask", json={"question": QUESTION, "as_of": "2026-06-01"}).json()
        assert berit.post("/ask", json={"question": "Berits fråga?"}).status_code == 200
        got = anna.post("/account/export")
        assert got.status_code == 200
        assert got.headers["content-type"] == "application/json"
        assert got.headers["cache-control"] == "no-store"
        assert got.headers["content-disposition"].startswith(
            'attachment; filename="permitnav-my-data-'
        )
        copy = got.json()
        assert copy["account"]["email"] == ANNA
        assert len(copy["signed_in_browsers"]) == 1
        (one,) = copy["conversations"]
        assert [m["role"] for m in one["messages"]] == ["question", "answer"]
        assert "Berits fråga?" not in got.text and BERIT not in got.text
        for _ in range(4):
            assert anna.post("/account/export").status_code == 200
        often = anna.post("/account/export")
        assert (often.status_code, often.json()) == (429, {"detail": EXPORT_TOO_OFTEN})
        assert berit.post("/account/export").status_code == 200  # her own hour


def test_the_page_knows_the_accounts_words() -> None:
    from pathlib import Path

    page = (Path(__file__).parents[1] / "web" / "src" / "api.ts").read_text(encoding="utf-8")
    for said in (WRONG_CONFIRMATION, NOT_DELETED, NOT_FINISHED, DELETION_UNKNOWN, EXPORT_TOO_OFTEN):
        assert f'"{said}"' in page
