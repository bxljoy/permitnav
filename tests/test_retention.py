"""How long Langfuse keeps its records (permitnav.retention): the production site's go
after 21 days, the records of what was deleted go with it, the kept evaluation records
never go, and nothing is deleted when it cannot be known which those are."""

from __future__ import annotations

import argparse
import json
import re
import urllib.parse
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import psycopg
import pytest

from permitnav import cli
from permitnav import retention as module
from permitnav.account import Account
from permitnav.api import create_app
from permitnav.conversations import SCORED_DAYS, Conversations
from permitnav.retention import KEEP_DAYS, Langfuse, Retention, RetentionError
from tests.test_account import machine
from tests.test_api import TOKEN
from tests.test_auth import ANNA
from tests.test_conversations import (
    BERIT,
    FOLLOW_ON,
    QUESTION,
    Site,
    answered,
    count,
    person,
    rows,
)

pytestmark = pytest.mark.db

DAY = date(2026, 6, 1)
NOW = datetime(2026, 12, 20, 2, 30, tzinfo=UTC)
KEPT = "e" * 32


def stamp(days_old: float) -> str:
    return (NOW - timedelta(days=days_old)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class Cloud:
    """Langfuse's side, scripted: observations by trace, scores, and what was asked to be
    deleted."""

    def __init__(self) -> None:
        self.observations: list[dict] = []
        self.scores: list[dict] = []
        self.deleted: list[str] = []
        self.deleted_scores: list[str] = []
        self.batches: list[int] = []
        self.requests: list[tuple[str, str]] = []
        self.spans: list[tuple[str, str]] = []  # the spans of time observations were asked for
        self.fail: int | None = None
        self.fail_deletes: int | None = None
        self.too_fast = 0
        self.endless = False
        self.reply: bytes | None = None  # a scripted answer to every listing

    def add(self, trace: str, days_old: float, environment: str | None = "production", n: int = 3):
        self.observations += [
            {
                "traceId": trace,
                "startTime": stamp(days_old),
                "environment": environment,
                "id": f"{trace}-{len(self.observations) + i}",
            }
            for i in range(n)
        ]

    def score(
        self, name: str, trace: str | None, days_old: float, environment: str | None = "production"
    ) -> None:
        subject = {"kind": "trace", "id": trace} if trace else {"kind": "session", "id": "s"}
        self.scores.append(
            {
                "id": f"{trace}-{name}",
                "name": name,
                "timestamp": stamp(days_old),
                "environment": environment,
                "subject": subject,
            }
        )

    def __call__(self, method: str, url: str, body: bytes | None, headers: dict[str, str]):
        assert headers["Authorization"].startswith("Basic ")
        path = urllib.parse.urlparse(url)
        self.requests.append((method, path.path))
        if self.too_fast:
            self.too_fast -= 1
            return 429, json.dumps({"details": {"retryAfterSeconds": 3}}).encode()
        if self.fail:
            return self.fail, b'{"message": "who@example.org"}'
        if method == "DELETE":
            if self.fail_deletes:
                return self.fail_deletes, b"{}"
            if path.path.startswith("/api/public/scores/"):
                self.deleted_scores.append(urllib.parse.unquote(path.path.rsplit("/", 1)[1]))
                return 202, b'{"message": "queued"}'
            assert path.path == "/api/public/traces"
            ids = json.loads(body or b"{}")["traceIds"]
            self.batches.append(len(ids))
            self.deleted += ids
            return 200, b'{"message": "queued"}'
        if self.reply is not None:
            return 200, self.reply
        query = urllib.parse.parse_qs(path.query)
        if path.path == "/api/public/v3/scores":
            assert query["fields"] == ["core,subject"] and query["limit"] == ["100"]
            start, end = query["fromTimestamp"][0], query["toTimestamp"][0]
            found = [s for s in self.scores if start <= s["timestamp"][:19] + "Z" < end]
        else:
            assert path.path == "/api/public/v2/observations"
            assert query["fields"] == ["core,basic"]
            start, end = query["fromStartTime"][0], query["toStartTime"][0]
            if "cursor" not in query:
                self.spans.append((start, end))
            found = [o for o in self.observations if start <= o["startTime"][:19] + "Z" < end]
        at = int(query.get("cursor", ["0"])[0])
        page = found[at : at + 2]  # two a page, so that paging is exercised
        more = {"cursor": str(at + 2)} if at + 2 < len(found) else {}
        if self.endless:  # the same page offered for ever
            page, more = found[:2], {"cursor": "7"}
        return 200, json.dumps({"data": page, "meta": more}).encode()


def retention(url: str, cloud: Cloud, **more) -> Retention:
    langfuse = Langfuse("pk", "sk", "https://langfuse.example", fetch=cloud, sleep=lambda s: None)
    return Retention(langfuse, lambda: psycopg.connect(url), now=lambda: NOW, **more)


def keep(url: str, trace: str = KEPT) -> None:
    with psycopg.connect(url) as conn:
        conn.execute("INSERT INTO trace_kept (trace_id, why) VALUES (%s, 'a test')", (trace,))


def shadow(url: str, trace: str) -> None:
    with psycopg.connect(url) as conn:
        conn.execute(
            "INSERT INTO judge_shadow (trace_id, prompt_hash, context_hash, token_limit, state,"
            " charged_usd, deployed_model, deployed_faithful, deployed_unsupported,"
            " deployed_calls, deployed_input_tokens, deployed_output_tokens, deployed_latency_ms,"
            " shadow_model) VALUES (%s, 'p', 'c', 1, 'done', 0, 'm', true, 0, 1, 1, 1, 1, 's')",
            (trace,),
        )


def test_the_sites_old_records_are_deleted_and_the_kept_ones_never(corpus: str) -> None:
    cloud = Cloud()
    cloud.add("old-question", KEEP_DAYS + 2)
    cloud.add("old-health-check", KEEP_DAYS + 5, n=1)
    cloud.add("nearly-out-of-reach", 28.9)
    cloud.add("just-old-enough", KEEP_DAYS + 0.01)
    cloud.add("not-quite", KEEP_DAYS - 0.01)
    cloud.add("young", KEEP_DAYS - 1)
    cloud.add("today", 0.1)
    cloud.add("out-of-reach", 29.5)
    cloud.add("old-eval-run", KEEP_DAYS + 3, environment="development")
    cloud.add(KEPT, KEEP_DAYS + 4)
    keep(corpus)

    looked = retention(corpus, cloud).prune(dry_run=True)
    assert cloud.deleted == [] and cloud.deleted_scores == []  # a dry run deletes nothing
    assert (looked.old, looked.kept, looked.deleted, looked.exempt) == (5, 1, 4, 1)

    cloud.spans.clear()
    done = retention(corpus, cloud).prune()
    assert sorted(cloud.deleted) == [
        "just-old-enough",
        "nearly-out-of-reach",
        "old-health-check",
        "old-question",
    ]
    assert (done.listed, done.old, done.kept, done.deleted) == (6, 5, 1, 4)
    assert (done.queued, done.scores, done.unsure) == (0, 0, 0)
    # Asked about exactly the days from 29 back to 21, a day at a time with none left out:
    # nothing younger than it is kept, nothing past where records can be found.
    assert cloud.spans[0][0] == stamp(29)[:19] + "Z" and cloud.spans[-1][1] == stamp(21)[:19] + "Z"
    assert len(cloud.spans) == 8
    assert all(
        before[1] == after[0] for before, after in zip(cloud.spans, cloud.spans[1:], strict=False)
    )


def test_a_record_that_does_not_plainly_say_it_is_the_sites_is_left_and_said(corpus: str) -> None:
    cloud = Cloud()
    cloud.add("old-question", KEEP_DAYS + 2)
    cloud.add("no-environment", KEEP_DAYS + 3, environment=None)
    cloud.add("two-environments", KEEP_DAYS + 3, n=1)
    cloud.add("two-environments", KEEP_DAYS + 3, environment="development", n=1)
    cloud.add("an-eval-run-first", KEEP_DAYS + 4, environment="development", n=1)
    cloud.add("an-eval-run-first", KEEP_DAYS + 4, n=1)
    keep(corpus)
    done = retention(corpus, cloud).prune()
    assert cloud.deleted == ["old-question"] and done.unsure == 3 and done.old == 1


def test_nothing_is_deleted_when_the_kept_records_cannot_be_known(corpus: str) -> None:
    cloud = Cloud()
    cloud.add("old-question", KEEP_DAYS + 2)
    cloud.add(KEPT, KEEP_DAYS + 2)
    cloud.score("helpful", "gone-long-ago", KEEP_DAYS + 2)

    def away() -> psycopg.Connection:
        raise psycopg.OperationalError("the database is away")

    langfuse = Langfuse("pk", "sk", fetch=cloud, sleep=lambda s: None)
    with pytest.raises(psycopg.OperationalError):
        Retention(langfuse, away, now=lambda: NOW).prune()
    assert cloud.requests == []

    # An empty list is what a wrong database looks like, or one from before the list:
    # nothing is deleted on it, by age or from the list of deleted answers.
    with psycopg.connect(corpus) as conn:
        conn.execute("INSERT INTO trace_removal (trace_id) VALUES (%s)", (KEPT,))
    for run in (retention(corpus, cloud).prune, retention(corpus, cloud).flush):
        with pytest.raises(RetentionError) as refused:
            run()
        assert "the list of records to keep is empty" in str(refused.value)
    with pytest.raises(RetentionError):
        retention(corpus, cloud).prune(dry_run=True)
    assert cloud.requests == [] and count(corpus, "trace_removal") == 1

    # Unless the operator has said that this site keeps none.
    done = retention(corpus, cloud, nothing_kept=True).prune()
    assert sorted(cloud.deleted) == sorted([KEPT, KEPT, "old-question"]) and done.exempt == 0


def test_the_kept_list_is_its_own_and_outlives_the_table_it_was_filled_from(corpus: str) -> None:
    """`permitnav shadow clear` empties judge_shadow when its review is over. The records
    stay kept: the list was copied once, by the migration, and is not read from there."""
    shadow(corpus, KEPT)
    migration = Path(__file__).parent.parent / "migrations" / "017_trace_removal.sql"
    copy = re.search(r"INSERT INTO trace_kept.*?;", migration.read_text(), re.S)
    assert copy is not None
    with psycopg.connect(corpus) as conn:
        conn.execute(copy.group(0))  # pyright: ignore[reportCallIssue, reportArgumentType]
        conn.execute("DELETE FROM judge_shadow")
    cloud = Cloud()
    cloud.add(KEPT, KEEP_DAYS + 2)
    cloud.add("old-question", KEEP_DAYS + 2)
    done = retention(corpus, cloud).prune()
    assert cloud.deleted == ["old-question"] and (done.kept, done.exempt) == (1, 1)
    # A later shadow round's records are not kept by being in that table.
    shadow(corpus, "f" * 32)
    cloud.add("f" * 32, KEEP_DAYS + 2)
    assert retention(corpus, cloud).prune().exempt == 1 and "f" * 32 in cloud.deleted


def test_a_failure_part_of_the_way_is_said_and_leaves_the_rest_for_the_next_night(
    corpus: str,
) -> None:
    cloud = Cloud()
    cloud.add("old-question", KEEP_DAYS + 2)
    keep(corpus)
    cloud.fail = 500
    with pytest.raises(RetentionError) as failed:
        retention(corpus, cloud).prune()
    assert str(failed.value) == "Langfuse answered HTTP 500"  # its status, never its words
    cloud.fail = None
    cloud.too_fast = 2  # asked too fast: waited for, not failed on
    assert retention(corpus, cloud).prune().deleted == 1
    for days in (0, 29):  # 29: past where records can be found at all
        with pytest.raises(ValueError):
            retention(corpus, cloud).prune(days=days)
    assert retention(corpus, cloud).prune(days=28, dry_run=True).deleted == 0
    assert retention(corpus, cloud).prune(days=1, dry_run=True).deleted == 1


def test_a_listing_that_does_not_end_or_cannot_be_read_is_an_error_not_a_night(corpus: str) -> None:
    keep(corpus)
    cloud = Cloud()
    cloud.add("old-question", KEEP_DAYS + 2, n=5)
    cloud.endless = True
    with pytest.raises(RetentionError) as failed:
        retention(corpus, cloud).prune()
    assert str(failed.value) == "Langfuse's listing did not come to an end"
    assert cloud.deleted == [] and len(cloud.requests) < 20
    cloud.endless = False
    for reply in (b'{"data": [], "meta": "x"}', b'{"data": ["x"]}', b'{"data": {}}', b"[]", b"<"):
        cloud.reply = reply
        with pytest.raises(RetentionError) as failed:
            retention(corpus, cloud).prune()
        assert str(failed.value) == "Langfuse's answer could not be read"
    assert cloud.deleted == []


def test_a_run_stops_by_itself_when_its_time_is_up(corpus: str) -> None:
    keep(corpus)
    cloud = Cloud()
    cloud.add("oldest", 28.5)
    cloud.add("newer", KEEP_DAYS + 0.5)
    ticks = iter(range(0, 10**6, 400))  # each look at the clock is 400 seconds on
    langfuse = Langfuse("pk", "sk", fetch=cloud, sleep=lambda s: None, clock=lambda: next(ticks))
    with pytest.raises(RetentionError) as failed:
        Retention(langfuse, lambda: psycopg.connect(corpus), now=lambda: NOW).prune()
    assert str(failed.value) == "out of time; the rest is left for the next run"
    assert cloud.deleted == ["oldest"]  # the oldest first: they cannot wait


def test_many_records_are_deleted_a_hundred_at_a_time(corpus: str) -> None:
    keep(corpus)
    cloud = Cloud()
    for n in range(230):
        cloud.add(f"t{n:03}", KEEP_DAYS + 2, n=1)
    assert retention(corpus, cloud).prune().deleted == 230
    assert cloud.batches == [100, 100, 30] and len(set(cloud.deleted)) == 230


def test_a_score_left_without_its_trace_is_deleted_and_no_other(corpus: str) -> None:
    """Deleting a trace takes its scores with it at Langfuse. What can be left is a score
    given after its trace had gone (a late click on "Helpful?")."""
    keep(corpus)
    cloud = Cloud()
    cloud.add("old-question", KEEP_DAYS + 2)
    cloud.add(KEPT, KEEP_DAYS + 2)
    cloud.add("an-eval-run", KEEP_DAYS + 2, environment="development")
    cloud.score("faithful", "old-question", KEEP_DAYS + 2)  # goes with its trace
    cloud.score("helpful", "gone-long-ago", KEEP_DAYS + 3)  # left alone: deleted
    cloud.score("helpful", "gone-yesterday", KEEP_DAYS - 3)  # too young
    cloud.score("faithful", KEPT, KEEP_DAYS + 2)  # kept
    cloud.score("helpful", "a-kept-one-out-of-sight", KEEP_DAYS + 1)
    keep(corpus, "a-kept-one-out-of-sight")
    cloud.score("accuracy", "an-eval-run", KEEP_DAYS + 2, environment="development")
    cloud.score("accuracy", "an-eval-run-gone", KEEP_DAYS + 2, environment="development")
    cloud.score("helpful", "said-nothing", KEEP_DAYS + 2, environment=None)
    cloud.score("of-a-session", None, KEEP_DAYS + 2)

    looked = retention(corpus, cloud).prune(dry_run=True)
    assert looked.scores == 1 and cloud.deleted_scores == []
    done = retention(corpus, cloud).prune()
    assert cloud.deleted_scores == ["gone-long-ago-helpful"] and done.scores == 1
    assert cloud.deleted == ["old-question"]


def test_a_deleted_answers_record_goes_with_it_whichever_way_it_was_deleted(corpus: str) -> None:
    """One conversation, all of them, the account: every deleted answer's trace is put on
    the list by the database itself, and worked off at Langfuse."""
    store, anna, berit = Conversations(corpus), person(corpus), person(corpus, "uid-b", BERIT)
    one, two, three = (store.thread(anna, None) for _ in range(3))
    store.save(one, QUESTION, answered(corpus), DAY, "a" * 32)
    store.save(store.thread(anna, one.id), FOLLOW_ON, answered(corpus), DAY, "b" * 32)
    store.save(two, QUESTION, answered(corpus), DAY, "c" * 32)
    store.save(three, QUESTION, answered(corpus), DAY, None)  # asked while tracing was off
    hers = store.thread(berit, None)
    store.save(hers, QUESTION, answered(corpus), DAY, "d" * 32)
    keep(corpus)
    assert count(corpus, "trace_removal") == 0

    cloud = Cloud()
    keeper = retention(corpus, cloud)
    store.delete(anna, one.id)
    assert sorted(r[0] for r in rows(corpus, "SELECT trace_id FROM trace_removal")) == [
        "a" * 32,
        "b" * 32,
    ]
    assert keeper.flush(dry_run=True) == 2 and cloud.deleted == []
    assert keeper.flush() == 2 and sorted(cloud.deleted) == ["a" * 32, "b" * 32]
    assert count(corpus, "trace_removal") == 0 and keeper.flush() == 0

    store.delete_all(anna)
    assert Account(lambda: psycopg.connect(corpus)).delete(berit)
    cloud.fail = 503  # Langfuse is away: the ids wait, and nothing is lost
    with pytest.raises(RetentionError):
        keeper.flush()
    assert count(corpus, "trace_removal") == 2
    cloud.fail = None
    assert keeper.flush() == 2 and sorted(cloud.deleted)[-2:] == ["c" * 32, "d" * 32]
    # A kept record that reaches the list is taken off it and never asked to be deleted.
    with psycopg.connect(corpus) as conn:
        conn.execute("INSERT INTO trace_removal (trace_id) VALUES ('g'), (%s)", (KEPT,))
    before = len(cloud.deleted)
    assert keeper.flush() == 1
    assert KEPT not in cloud.deleted and len(cloud.deleted) == before + 1
    assert count(corpus, "trace_removal") == 0


def test_a_question_that_left_no_stored_answer_goes_with_its_conversation(corpus: str) -> None:
    """Declined, failed, not saved: its record still carries the conversation's label, so
    it is noted when asked and deleted when the conversation is."""
    store, anna = Conversations(corpus), person(corpus)
    one, other = store.thread(anna, None), store.thread(anna, None)
    store.traced(one.id, "a" * 32)  # the first question failed: no conversation yet
    store.traced(one.id, "b" * 32)
    store.save(one, QUESTION, answered(corpus), DAY, "b" * 32)
    store.traced(one.id, "c" * 32)  # a later one, declined
    store.traced(one.id, "c" * 32)  # noted twice: once
    store.traced(one.id, None)  # asked while tracing was off
    store.traced(other.id, "d" * 32)
    store.save(other, QUESTION, answered(corpus), DAY, "d" * 32)
    never = store.thread(anna, None)
    store.traced(never.id, "f" * 32)  # a conversation that never came to exist
    assert count(corpus, "conversation_trace") == 5
    keep(corpus)

    store.delete(anna, one.id)
    queued = sorted(r[0] for r in rows(corpus, "SELECT trace_id FROM trace_removal"))
    assert queued == ["a" * 32, "b" * 32, "c" * 32]
    assert sorted(r[0] for r in rows(corpus, "SELECT trace_id FROM conversation_trace")) == [
        "d" * 32,
        "f" * 32,
    ]
    cloud = Cloud()
    assert retention(corpus, cloud).flush() == 3 and sorted(cloud.deleted) == queued

    # What is too old to name a record that still exists is dropped from both lists.
    with psycopg.connect(corpus) as conn:
        conn.execute("UPDATE conversation_trace SET created_at = now() - interval '31 days'")
        conn.execute(
            "INSERT INTO trace_removal (trace_id, requested_at) VALUES"
            " ('long-ago', now() - interval '36 days'), ('lately', now() - interval '34 days')"
        )
        module.sweep(conn)
    assert count(corpus, "conversation_trace") == 0
    assert rows(corpus, "SELECT trace_id FROM trace_removal") == [("lately",)]


def test_the_list_of_deleted_answers_failing_does_not_stop_the_rule_of_age(corpus: str) -> None:
    keep(corpus)
    cloud = Cloud()
    cloud.add("old-question", KEEP_DAYS + 2)
    with psycopg.connect(corpus) as conn:
        conn.execute("INSERT INTO trace_removal (trace_id) VALUES ('of-a-deleted-answer')")
    keeper = retention(corpus, cloud)
    refused = []

    def delete(trace_ids: list[str]) -> None:
        if trace_ids == ["of-a-deleted-answer"]:
            refused.append(trace_ids)
            raise RetentionError("Langfuse answered HTTP 400")
        cloud.deleted.extend(trace_ids)

    keeper._langfuse.delete = delete  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(RetentionError) as failed:
        keeper.prune()
    assert str(failed.value) == "Langfuse answered HTTP 400" and refused
    assert cloud.deleted == ["old-question"] and count(corpus, "trace_removal") == 1


def test_the_service_itself_removes_the_records_at_its_next_round(corpus: str, caplog) -> None:
    """Not at night only: the service works the list off every ten minutes, and a Langfuse
    that is away costs nothing but the wait."""
    site = Site(corpus)
    machine(site.provider)
    cloud = Cloud()
    keep(corpus)
    site.app = create_app(
        site.service, token=TOKEN, auth=site.auth, store=site.store, keeper=retention(corpus, cloud)
    )
    with site.browser(ANNA) as anna:
        asked = anna.post("/ask", json={"question": QUESTION}).json()
        assert asked["trace_id"]
        # Noted with its conversation when asked, whatever was to come of it.
        assert rows(corpus, "SELECT trace_id FROM conversation_trace") == [(asked["trace_id"],)]
        assert anna.post("/account/delete", json={"confirm": ANNA}).status_code == 200
        assert rows(corpus, "SELECT trace_id FROM trace_removal") == [(asked["trace_id"],)]
        assert count(corpus, "conversation_trace") == 0
        cloud.fail = 503
        site.app.state.housekeeping()
        assert count(corpus, "trace_removal") == 1 and cloud.deleted == []
        assert "not removed at Langfuse yet: Langfuse answered HTTP 503" in caplog.text
        cloud.fail = None
        site.app.state.housekeeping()
    assert cloud.deleted == [asked["trace_id"]] and count(corpus, "trace_removal") == 0
    assert "records of 1 deleted questions removed at Langfuse" in caplog.text


def test_a_click_is_not_sent_after_a_record_that_is_gone(
    corpus: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A score sent to Langfuse for a trace already deleted stays there on its own. So a
    click on an answer old enough for that, or on one no longer stored, is counted and
    kept with the answer, and not sent."""
    site = Site(corpus)
    sent: list[str | None] = []
    monkeypatch.setattr(site.service, "rate", lambda trace, helpful: sent.append(trace) or True)
    with site.browser(ANNA) as anna, site.browser(BERIT) as berit:
        asked = anna.post("/ask", json={"question": QUESTION}).json()
        click = {"helpful": True, "trace_id": asked["trace_id"], "message_id": asked["message_id"]}
        assert anna.post("/rating", json=click).json() == {"saved": True}
        assert berit.post("/rating", json=click).json() == {"saved": True}  # not hers: counted
        with psycopg.connect(corpus) as conn:
            conn.execute(
                "UPDATE message SET created_at = now() - make_interval(days => %s)",
                (SCORED_DAYS,),
            )
        assert anna.post("/rating", json=click).json() == {"saved": True}
        assert rows(corpus, "SELECT rated FROM message WHERE role = 'assistant'") == [(True,)]
        anna.post("/conversations/delete-all", json={})
        assert anna.post("/rating", json=click).json() == {"saved": True}
        # An answer that was never stored has no age to go by: sent, and removed by age.
        assert anna.post("/rating", json={"helpful": False, "trace_id": "9" * 32}).json()
    assert sent == [asked["trace_id"], None, None, None, "9" * 32]


def test_the_nightly_command_says_what_it_did_and_fails_when_a_person_is_needed(
    corpus: str, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    cloud = Cloud()
    cloud.add("old-question", KEEP_DAYS + 2)
    cloud.add(KEPT, KEEP_DAYS + 2)
    monkeypatch.setenv("DATABASE_URL", corpus)
    monkeypatch.setattr(module, "from_environment", lambda: retention(corpus, cloud))

    def run(action: str = "prune", days: int | None = None, dry_run=False, yes=False) -> int:
        args = argparse.Namespace(action=action, days=days, dry_run=dry_run, yes=yes)
        return cli.cmd_traces(args)

    # Nothing kept, nothing said about it: refused, with the reason on a line of its own.
    monkeypatch.setenv("PERMITNAV_ENV", "production")
    assert run() == 1
    assert "failed: the list of records to keep is empty" in capsys.readouterr().out
    assert run("status") == 0 and "no record is kept" in capsys.readouterr().out
    keep(corpus)

    # A developer's machine has the same keys and another database: it only looks.
    monkeypatch.setenv("PERMITNAV_ENV", "development")
    assert run() == 1 and "only the production site removes records" in capsys.readouterr().out
    assert run(dry_run=True) == 0 and "1 would be deleted" in capsys.readouterr().out
    assert cloud.deleted == []

    monkeypatch.setenv("PERMITNAV_ENV", "production")
    assert run(days=2) == 1 and "say --yes if that is meant" in capsys.readouterr().out
    assert run(days=29) == 1 and run(days=0) == 1
    assert cloud.deleted == [] and "--days must be between 1 and 28" in capsys.readouterr().out
    assert run() == 0
    said = capsys.readouterr().out
    assert said.startswith("TRACES PRUNED: 2 found from 29 to 21 days old; 2 of the site's;")
    assert "1 of them kept (1 on the kept list); 1 deleted; 0 deleted with what" in said
    assert cloud.deleted == ["old-question"]
    assert run("status") == 0
    said = capsys.readouterr().out
    assert "0 records of deleted questions wait" in said
    assert "1 records are kept and never removed: a test" in said

    cloud.add("says-nothing", KEEP_DAYS + 2, environment=None)
    assert run() == 1
    said = capsys.readouterr().out
    assert "TRACES PRUNED:" in said and "failed: 1 records say neither plainly" in said
    cloud.fail = 500
    assert run() == 1 and "failed: Langfuse answered HTTP 500" in capsys.readouterr().out
    monkeypatch.setattr(module, "from_environment", lambda: None)
    assert run() == 0 and "nothing to do (no Langfuse project" in capsys.readouterr().out
