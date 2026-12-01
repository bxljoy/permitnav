"""How long Langfuse keeps its records (permitnav.retention): the production site's go
after 21 days, the records of what was deleted go with it, the kept evaluation records
never go, and nothing is deleted when it cannot be known which those are."""

from __future__ import annotations

import argparse
import json
import re
import threading
import urllib.parse
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

from permitnav import cli
from permitnav import retention as module
from permitnav.account import Account
from permitnav.api import create_app
from permitnav.conversations import SCORED_DAYS, Conversations
from permitnav.retention import KEEP_DAYS, Langfuse, Retention, RetentionError
from tests.test_account import machine
from tests.test_api import TOKEN, FakeService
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
from tests.test_quota import limited

pytestmark = pytest.mark.db

DAY = date(2026, 6, 1)
NOW = datetime(2026, 12, 20, 2, 30, tzinfo=UTC)
KEPT = "e" * 32
PIN = module.pin([KEPT])  # what the site in these tests says it keeps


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
        self.unbounded = False  # the listing ignores the end of the span asked for
        self.hole = False  # an empty page part of the way, with more behind it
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
            found = [
                s
                for s in self.scores
                if start <= s["timestamp"][:19] + "Z"
                and (self.unbounded or s["timestamp"][:19] + "Z" < end)
            ]
        else:
            assert path.path == "/api/public/v2/observations"
            assert query["fields"] == ["core,basic"]
            start, end = query["fromStartTime"][0], query["toStartTime"][0]
            if "cursor" not in query:
                self.spans.append((start, end))
            found = [
                o
                for o in self.observations
                if start <= o["startTime"][:19] + "Z"
                and (self.unbounded or o["startTime"][:19] + "Z" < end)
            ]
        if self.hole and "cursor" not in query:
            return 200, json.dumps({"data": [], "meta": {"cursor": "0"}}).encode()
        at = int(query.get("cursor", ["0"])[0])
        page = found[at : at + 2]  # two a page, so that paging is exercised
        more = {"cursor": str(at + 2)} if at + 2 < len(found) else {}
        if self.endless:  # the same page offered for ever
            page, more = found[:2], {"cursor": "7"}
        return 200, json.dumps({"data": page, "meta": more}).encode()


def retention(url: str, cloud: Cloud, says: str | None = PIN) -> Retention:
    langfuse = Langfuse("pk", "sk", "https://langfuse.example", fetch=cloud, sleep=lambda s: None)
    return Retention(langfuse, lambda: psycopg.connect(url), now=lambda: NOW, kept=says)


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
    cloud.add("langfuses-word-for-nothing", KEEP_DAYS + 4, environment="default")
    keep(corpus)
    done = retention(corpus, cloud).prune()
    assert cloud.deleted == ["old-question"] and done.unsure == 4 and done.old == 1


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

    def refused(says: str | None, why: str) -> None:
        for run in (
            retention(corpus, cloud, says).prune,
            retention(corpus, cloud, says).flush,
            lambda: retention(corpus, cloud, says).prune(dry_run=True),
        ):
            with pytest.raises(RetentionError) as failed:
                run()
            assert why in str(failed.value)
        assert cloud.requests == [] and count(corpus, "trace_removal") == 1

    refused(PIN, "the list of records to keep (0) is not the one this site says it keeps")
    # Neither on a list that is there and is not the site's: part of it, or another.
    keep(corpus, "another")
    refused(PIN, "the list of records to keep (1) is not the one")
    refused(module.pin([KEPT, "another"]), "(1) is not the one")
    refused("none", "(1) is not the one")
    # Nor where the site has not said what it keeps.
    refused(None, "this site has not said which records it keeps")
    refused("1", "is not the one")  # a count is not enough

    # The list the site says it keeps: now it deletes, and never those.
    keep(corpus)
    done = retention(corpus, cloud, module.pin([KEPT, "another"])).prune()
    assert cloud.deleted == ["old-question"] and (done.exempt, done.kept, done.queued) == (2, 1, 0)
    assert count(corpus, "trace_removal") == 0  # the kept one taken off the list unasked


def test_a_site_that_keeps_nothing_says_so(corpus: str) -> None:
    cloud = Cloud()
    cloud.add("old-question", KEEP_DAYS + 2)
    assert retention(corpus, cloud, "none").prune().deleted == 1
    assert module.pin([]) == "none" and module.pin(["b", "a", "a"]) == module.pin({"a", "b"})
    assert module.pin(["a", "b"]).startswith("2:") and len(module.pin(["a"])) == 2 + 64


def test_what_the_site_keeps_is_read_from_its_settings_and_only_production_deletes(
    corpus: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY", "LANGFUSE_KEPT", "PERMITNAV_ENV"):
        monkeypatch.delenv(name, raising=False)
    assert module.from_environment() is None and module.for_service() is None
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk")
    made = module.from_environment()
    assert made is not None and made._pin is None  # pyright: ignore[reportPrivateUsage]
    for said, read in ((" ", None), ("none", "none"), (f" {PIN} ", PIN)):
        monkeypatch.setenv("LANGFUSE_KEPT", said)
        made = module.from_environment()
        assert made is not None and made._pin == read  # pyright: ignore[reportPrivateUsage]
    # A developer's machine holds the same keys: its service takes no part.
    assert module.for_service() is None
    monkeypatch.setenv("PERMITNAV_ENV", "development")
    assert module.for_service() is None
    monkeypatch.setenv("PERMITNAV_ENV", "production")
    assert module.for_service() is not None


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
    assert rows(corpus, "SELECT why FROM trace_kept")[0][0].startswith("the shadow-judge")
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
    # An empty page with more behind it is not the end.
    cloud.hole = True
    assert retention(corpus, cloud).prune(dry_run=True).deleted == 1
    cloud.hole = False
    for reply in (b'{"data": [], "meta": "x"}', b'{"data": ["x"]}', b'{"data": {}}', b"[]", b"<"):
        cloud.reply = reply
        with pytest.raises(RetentionError) as failed:
            retention(corpus, cloud).prune()
        assert str(failed.value) == "Langfuse's answer could not be read"
    assert cloud.deleted == []


def test_what_is_deleted_is_decided_by_each_records_own_time_not_by_the_listing(
    corpus: str,
) -> None:
    """If the listing ever ignored the days it was asked for, it would hand over records of
    today. Each row's own time is looked at, and one outside the span stops the run."""
    keep(corpus)
    cloud = Cloud()
    cloud.add("old-question", KEEP_DAYS + 7.5)
    cloud.add("today", 0.1)
    cloud.unbounded = True
    with pytest.raises(RetentionError) as failed:
        retention(corpus, cloud).prune()
    assert str(failed.value) == "Langfuse listed a record outside the days asked for"
    assert cloud.deleted == []
    cloud.observations = [o for o in cloud.observations if o["traceId"] != "today"]
    cloud.score("helpful", "gone-long-ago", KEEP_DAYS + 2)
    cloud.score("helpful", "of-today", 0.1)
    with pytest.raises(RetentionError):
        retention(corpus, cloud).prune()
    assert cloud.deleted_scores == []
    # A time that cannot be read, or is not there, or lies before the span: the same.
    cloud.scores, cloud.unbounded = [], False
    assert retention(corpus, cloud).prune(dry_run=True).deleted == 1
    row = dict(cloud.observations[0])

    def listing(*_: object) -> tuple[int, bytes]:
        return 200, json.dumps({"data": [row]}).encode()

    one = Langfuse("pk", "sk", fetch=listing, sleep=lambda s: None)
    at = NOW - timedelta(days=KEEP_DAYS + 7.5)
    assert len(one.traces(at, at + timedelta(seconds=1))) == 1
    for start, end in (
        (at + timedelta(seconds=1), NOW),
        (at - timedelta(days=1), at - timedelta(seconds=1)),
    ):
        with pytest.raises(RetentionError):
            one.traces(start, end)
    for bad in ("sometime", None, 17):
        row["startTime"] = bad
        with pytest.raises(RetentionError) as failed:
            one.traces(NOW - timedelta(days=29), NOW)
        assert str(failed.value) == "Langfuse listed a record outside the days asked for"


def test_a_run_stops_by_itself_when_its_time_is_up(corpus: str) -> None:
    keep(corpus)
    cloud = Cloud()
    cloud.add("oldest", 28.5)
    cloud.add("newer", KEEP_DAYS + 0.5)
    ticks = iter(range(0, 10**6, 400))  # each look at the clock is 400 seconds on
    langfuse = Langfuse("pk", "sk", fetch=cloud, sleep=lambda s: None, clock=lambda: next(ticks))
    with pytest.raises(RetentionError) as failed:
        Retention(langfuse, lambda: psycopg.connect(corpus), now=lambda: NOW, kept=PIN).prune()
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
    both = module.pin([KEPT, "a-kept-one-out-of-sight"])
    cloud.score("accuracy", "an-eval-run", KEEP_DAYS + 2, environment="development")
    cloud.score("accuracy", "an-eval-run-gone", KEEP_DAYS + 2, environment="development")
    cloud.score("helpful", "said-nothing", KEEP_DAYS + 2, environment=None)
    cloud.score("of-a-session", None, KEEP_DAYS + 2)

    looked = retention(corpus, cloud, both).prune(dry_run=True)
    assert looked.scores == 1 and cloud.deleted_scores == []
    done = retention(corpus, cloud, both).prune()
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
    store.save(one, QUESTION, answered(corpus), DAY, "b" * 32)
    store.traced(one.id, "b" * 32)
    store.traced(one.id, "c" * 32)  # a later one, declined
    store.traced(one.id, "c" * 32)  # noted twice: once
    store.traced(one.id, None)  # asked while tracing was off
    store.save(other, QUESTION, answered(corpus), DAY, "d" * 32)
    store.traced(other.id, "f" * 32)
    assert count(corpus, "conversation_trace") == 3
    keep(corpus)

    # In the person's own copy: the records of questions that left no stored answer.
    copy = json.loads("".join(Account(lambda: psycopg.connect(corpus)).export(anna)))
    noted = {
        c["id"]: c["technical_records_of_questions_without_a_stored_answer"]
        for c in copy["conversations"]
    }
    assert noted == {str(one.id): ["c" * 32], str(other.id): ["f" * 32]}

    store.delete(anna, one.id)
    queued = sorted(r[0] for r in rows(corpus, "SELECT trace_id FROM trace_removal"))
    assert queued == ["b" * 32, "c" * 32]
    assert rows(corpus, "SELECT trace_id FROM conversation_trace") == [("f" * 32,)]
    cloud = Cloud()
    assert retention(corpus, cloud).flush() == 2 and sorted(cloud.deleted) == queued
    # A question still on its way when its conversation was deleted: nothing would find
    # its record later, so it goes on the list at once. One of a conversation that never
    # came to exist carries a label made from an id that is nowhere: nothing to note.
    store.traced(one.id, "a" * 32)
    assert rows(corpus, "SELECT trace_id FROM trace_removal") == [("a" * 32,)]
    assert count(corpus, "conversation_trace") == 1
    assert Account(lambda: psycopg.connect(corpus)).delete(anna)
    assert count(corpus, "conversation_trace") == 0 and count(corpus, "trace_removal") == 3

    # What is too old to name a record that still exists is dropped from both lists, and
    # an id dropped without Langfuse having taken it is counted, to be said.
    with psycopg.connect(corpus) as conn:
        conn.execute("DELETE FROM trace_removal")
        conn.execute(
            "INSERT INTO conversation_trace (trace_id, conversation_id, created_at) VALUES"
            " ('old', gen_random_uuid(), now() - interval '31 days'),"
            " ('newer', gen_random_uuid(), now() - interval '29 days')"
        )
        conn.execute(
            "INSERT INTO trace_removal (trace_id, requested_at) VALUES"
            " ('long-ago', now() - interval '36 days'), ('lately', now() - interval '34 days')"
        )
        assert module.sweep(conn) == 1
    assert rows(corpus, "SELECT trace_id FROM conversation_trace") == [("newer",)]
    assert rows(corpus, "SELECT trace_id FROM trace_removal") == [("lately",)]


def test_a_question_noted_while_its_conversation_is_being_deleted_is_not_lost(corpus: str) -> None:
    """The note waits for the deletion (it holds the conversation's row), then finds the
    conversation gone and puts the record on the list itself. Without the wait it would be
    written beside a deletion that never saw it."""
    store, anna = Conversations(corpus), person(corpus)
    one = store.thread(anna, None)
    store.save(one, QUESTION, answered(corpus), DAY, "b" * 32)
    deleting = psycopg.connect(corpus)
    try:
        deleting.execute("DELETE FROM conversation WHERE id = %s", (one.id,))
        noting = threading.Thread(target=store.traced, args=(one.id, "c" * 32))
        noting.start()
        noting.join(0.5)
        assert noting.is_alive()  # waiting for the deletion to finish
        deleting.commit()
        noting.join(10)
        assert not noting.is_alive()
    finally:
        deleting.close()
    assert count(corpus, "conversation_trace") == 0
    assert sorted(r[0] for r in rows(corpus, "SELECT trace_id FROM trace_removal")) == [
        "b" * 32,
        "c" * 32,
    ]


def test_a_service_that_is_not_the_production_site_asks_langfuse_for_nothing(
    corpus: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A developer's machine holds the same keys. Its service, built from its settings,
    has records on its own list of deleted answers, and leaves Langfuse alone."""
    cloud = Cloud()
    keep(corpus)
    for name, value in (
        ("AUTH_ENABLED", "1"),
        ("IDENTITY_PROJECT_ID", "the-project"),
        ("IDENTITY_API_KEY", "k"),
        ("AUTH_PUBLIC_URL", "https://permitnav.example"),
        ("AUTH_SECRET", "s" * 40),
        ("DATABASE_URL", corpus),
        ("DELETION_LEDGER", "off"),
    ):
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(module, "from_environment", lambda connect=None: retention(corpus, cloud))

    def run(environment: str | None) -> None:
        if environment is None:
            monkeypatch.delenv("PERMITNAV_ENV", raising=False)
        else:
            monkeypatch.setenv("PERMITNAV_ENV", environment)
        with psycopg.connect(corpus) as conn:
            conn.execute(
                "INSERT INTO trace_removal (trace_id) VALUES ('of-a-deleted-answer')"
                " ON CONFLICT DO NOTHING"
            )
        app = create_app(FakeService(), token=TOKEN)
        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
            app.state.housekeeping()

    run(None)
    run("development")
    assert cloud.requests == [] and count(corpus, "trace_removal") == 1
    run("production")
    # (Asked once or twice: the round at the start and the one called here may overlap,
    # and asking twice for the same record does no harm.)
    assert set(cloud.deleted) == {"of-a-deleted-answer"} and count(corpus, "trace_removal") == 0


def test_one_refused_hundred_does_not_hold_up_the_others(corpus: str) -> None:
    keep(corpus)
    with psycopg.connect(corpus) as conn:
        conn.execute(
            "INSERT INTO trace_removal (trace_id, requested_at)"
            " SELECT 't' || lpad(n::text, 3, '0'), now() - make_interval(secs => 1000 - n)"
            " FROM generate_series(0, 229) n"
        )
    cloud = Cloud()
    keeper = retention(corpus, cloud)
    taken = keeper._langfuse.delete  # pyright: ignore[reportPrivateUsage]

    def delete(trace_ids: list[str]) -> None:
        if "t150" in trace_ids:
            raise RetentionError("Langfuse answered HTTP 400")
        taken(trace_ids)

    keeper._langfuse.delete = delete  # pyright: ignore[reportPrivateUsage]
    with pytest.raises(RetentionError):
        keeper.flush()
    assert len(cloud.deleted) == 130 and count(corpus, "trace_removal") == 100
    left = {r[0] for r in rows(corpus, "SELECT trace_id FROM trace_removal")}
    assert left == {f"t{n:03}" for n in range(100, 200)}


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
    site = limited(corpus, daily=2)
    machine(site.provider)
    cloud = Cloud()
    keep(corpus)
    site.app = create_app(
        site.service,
        token=TOKEN,
        auth=site.auth,
        store=site.store,
        quota=site.quota,  # pyright: ignore[reportAttributeAccessIssue]
        keeper=retention(corpus, cloud),
    )
    with site.browser(ANNA) as anna:
        first = anna.post("/ask", json={"question": QUESTION}).json()
        assert first["trace_id"] and count(corpus, "conversation_trace") == 0
        on = {"conversation_id": first["conversation_id"]}
        second = anna.post("/ask", json={"question": FOLLOW_ON, "turns_seen": 2, **on}).json()
        # Noted with its conversation when asked, whatever was to come of it: the third
        # is declined (the day's limit), leaves no answer, and its record is noted too.
        assert rows(corpus, "SELECT trace_id FROM conversation_trace") == [(second["trace_id"],)]
        declined = anna.post("/ask", json={"question": QUESTION, "turns_seen": 4, **on})
        assert declined.status_code == 429 and count(corpus, "conversation_trace") == 2
        with psycopg.connect(corpus) as conn:
            conn.execute(
                "INSERT INTO conversation_trace (trace_id, conversation_id, created_at)"
                " VALUES ('of-long-ago', gen_random_uuid(), now() - interval '31 days')"
            )
        assert anna.post("/account/delete", json={"confirm": ANNA}).status_code == 200
        queued = {r[0] for r in rows(corpus, "SELECT trace_id FROM trace_removal")}
        assert len(queued) == 3 and {first["trace_id"], second["trace_id"]} < queued
        assert count(corpus, "conversation_trace") == 1
        cloud.fail = 503
        site.app.state.housekeeping()
        assert count(corpus, "trace_removal") == 3 and cloud.deleted == []
        assert "not removed at Langfuse yet: Langfuse answered HTTP 503" in caplog.text
        assert count(corpus, "conversation_trace") == 0  # the old note swept, Langfuse or not
        cloud.fail = None
        site.app.state.housekeeping()
    assert set(cloud.deleted) == queued and count(corpus, "trace_removal") == 0
    assert "records of 3 deleted questions removed at Langfuse" in caplog.text


def test_a_click_is_not_sent_after_a_record_that_is_gone(
    corpus: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A score sent to Langfuse for a trace already deleted stays there on its own. So a
    click on an answer old enough for that, or on one no longer stored, is counted and
    kept with the answer, and not sent."""
    assert SCORED_DAYS < KEEP_DAYS  # stopped before the record goes, not after
    site = Site(corpus)
    sent: list[str | None] = []
    monkeypatch.setattr(site.service, "rate", lambda trace, helpful: sent.append(trace) or True)

    def aged(days: float) -> None:
        with psycopg.connect(corpus) as conn:
            conn.execute(
                "UPDATE message SET created_at = now() - make_interval(secs => %s)",
                (days * 86400,),
            )

    with site.browser(ANNA) as anna, site.browser(BERIT) as berit:
        asked = anna.post("/ask", json={"question": QUESTION}).json()
        click = {"helpful": True, "trace_id": asked["trace_id"], "message_id": asked["message_id"]}
        assert anna.post("/rating", json=click).json() == {"saved": True}
        assert berit.post("/rating", json=click).json() == {"saved": True}  # not hers: counted
        aged(KEEP_DAYS - 2)
        assert anna.post("/rating", json=click).json() == {"saved": True}
        aged(KEEP_DAYS - 0.9)
        assert anna.post("/rating", json=click).json() == {"saved": True}
        assert rows(corpus, "SELECT rated FROM message WHERE role = 'assistant'") == [(True,)]
        aged(1)

        def away(*_: object) -> bool:
            raise psycopg.OperationalError("the database is away")

        with monkeypatch.context() as patched:  # not known whether it may be sent: not sent
            patched.setattr(site.store, "scorable", away)
            assert anna.post("/rating", json=click).status_code == 200
        anna.post("/conversations/delete-all", json={})
        assert anna.post("/rating", json=click).json() == {"saved": True}
        # An answer that was never stored has no age to go by: sent, and removed by age.
        assert anna.post("/rating", json={"helpful": False, "trace_id": "9" * 32}).json()
    assert sent == [asked["trace_id"], None, asked["trace_id"], None, None, None, "9" * 32]


def test_the_nightly_command_says_what_it_did_and_fails_when_a_person_is_needed(
    corpus: str, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    cloud = Cloud()
    cloud.add("old-question", KEEP_DAYS + 2)
    cloud.add(KEPT, KEEP_DAYS + 2)
    monkeypatch.setenv("DATABASE_URL", corpus)
    monkeypatch.setenv("LANGFUSE_KEPT", PIN)
    monkeypatch.setattr(module, "from_environment", lambda: retention(corpus, cloud))

    def run(
        action: str = "prune",
        days: int | None = None,
        dry_run=False,
        yes=False,
        ids=(),
        why=None,
        new=False,
    ) -> int:
        return cli.cmd_traces(
            argparse.Namespace(
                action=action,
                days=days,
                dry_run=dry_run,
                yes=yes,
                ids=list(ids),
                why=why,
                new_records=new,
            )
        )

    # The list here is not the one the site says it keeps: refused, with the reason on a
    # line of its own, and nothing that proposes a way round it.
    monkeypatch.setenv("PERMITNAV_ENV", "production")
    assert run() == 1
    said = capsys.readouterr().out
    assert "failed: the list of records to keep (0) is not the one this site says" in said
    assert "LANGFUSE" not in said
    assert run("status") == 0
    said = capsys.readouterr().out
    assert "no record is on the kept list" in said and "KEPT LIST DIFFERS" in said
    # Put right from the copy kept outside: the ids, and why.
    assert run("keep", ids=["not-an-id"], why="x") == 1 and run("keep", ids=[KEPT]) == 1
    capsys.readouterr()
    # While it is still not the site's list, the command says so and offers no setting:
    # after a restore, a setting made to match a short list would be the way to lose them.
    monkeypatch.setenv("LANGFUSE_KEPT", module.pin([KEPT, "f" * 32]))
    assert run("keep", ids=[KEPT.upper()], why="a test") == 0
    said = capsys.readouterr().out
    assert "1 records are on the kept list" in said and "KEPT LIST DIFFERS: still not" in said
    assert "LANGFUSE_KEPT=" not in said and "Do not change the setting" in said
    assert run("status") == 0
    said = capsys.readouterr().out
    assert "KEPT LIST DIFFERS: the list here (1) is not" in said and PIN not in said
    monkeypatch.setenv("LANGFUSE_KEPT", PIN)
    assert run("keep", ids=[KEPT], why="a test") == 0 and "KEPT LIST OK" in capsys.readouterr().out
    assert run("status") == 0 and "KEPT LIST OK" in capsys.readouterr().out
    monkeypatch.delenv("LANGFUSE_KEPT")
    assert run("status") == 0
    said = capsys.readouterr().out
    assert "KEPT LIST NOT CONFIRMED" in said and PIN not in said
    # Records the site did not keep before: only then is the new setting given.
    assert run("keep", ids=[KEPT], why="a test", new=True) == 0
    assert f"set LANGFUSE_KEPT={PIN}" in capsys.readouterr().out
    monkeypatch.setenv("LANGFUSE_KEPT", PIN)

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
    cloud.add("of-last-week", 7)
    assert run(days=2, yes=True) == 0 and cloud.deleted[-1] == "of-last-week"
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
