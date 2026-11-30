"""How long Langfuse keeps its records (permitnav.retention): the production site's go
after 21 days, a deleted answer's goes with it, the kept evaluation records never go, and
nothing is deleted when it cannot be known which those are."""

from __future__ import annotations

import json
import urllib.parse
from datetime import UTC, date, datetime, timedelta

import psycopg
import pytest

from permitnav.account import Account
from permitnav.api import create_app
from permitnav.conversations import Conversations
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


class Cloud:
    """Langfuse's side, scripted: observations by trace, and what was asked to be deleted."""

    def __init__(self) -> None:
        self.observations: list[dict] = []
        self.deleted: list[str] = []
        self.requests: list[tuple[str, str]] = []
        self.fail: int | None = None
        self.too_fast = 0

    def add(self, trace: str, days_old: float, environment: str | None = "production", n: int = 3):
        at = (NOW - timedelta(days=days_old)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        self.observations += [
            {"traceId": trace, "startTime": at, "environment": environment, "id": f"{trace}-{i}"}
            for i in range(n)
        ]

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
            assert path.path == "/api/public/traces"
            self.deleted += json.loads(body or b"{}")["traceIds"]
            return 200, b'{"message": "queued"}'
        query = urllib.parse.parse_qs(path.query)
        assert path.path == "/api/public/v2/observations" and query["fields"] == ["core,basic"]
        start, end = query["fromStartTime"][0], query["toStartTime"][0]
        found = [o for o in self.observations if start <= o["startTime"][:19] + "Z" < end]
        at = int(query.get("cursor", ["0"])[0])
        page = found[at : at + 2]  # two a page, so that paging is exercised
        more = {"cursor": str(at + 2)} if at + 2 < len(found) else {}
        return 200, json.dumps({"data": page, "meta": more}).encode()


def retention(url: str, cloud: Cloud) -> Retention:
    langfuse = Langfuse("pk", "sk", "https://langfuse.example", fetch=cloud, sleep=lambda s: None)
    return Retention(langfuse, lambda: psycopg.connect(url), now=lambda: NOW)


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
    cloud.add("nearly-out-of-reach", 28.5)
    cloud.add("young", KEEP_DAYS - 1)
    cloud.add("today", 0.1)
    cloud.add("old-eval-run", KEEP_DAYS + 3, environment="development")
    cloud.add("old-no-environment", KEEP_DAYS + 3, environment=None)
    cloud.add("shadow-comparison", KEEP_DAYS + 4)
    shadow(corpus, "shadow-comparison")

    looked = retention(corpus, cloud).prune(dry_run=True)
    assert cloud.deleted == []  # a dry run deletes nothing
    assert (looked.old, looked.kept, looked.deleted) == (4, 1, 3)

    done = retention(corpus, cloud).prune()
    assert sorted(cloud.deleted) == ["nearly-out-of-reach", "old-health-check", "old-question"]
    assert (done.listed, done.old, done.kept, done.deleted, done.queued) == (6, 4, 1, 3, 0)
    # Never asked about anything younger than it is kept, nor past where records can be found.
    asked = [r for r in cloud.requests if r[0] == "GET"]
    assert len(asked) >= 8  # a day at a time, and the pages of each


def test_nothing_is_deleted_when_the_kept_records_cannot_be_known(corpus: str) -> None:
    cloud = Cloud()
    cloud.add("old-question", KEEP_DAYS + 2)

    def away() -> psycopg.Connection:
        raise psycopg.OperationalError("the database is away")

    langfuse = Langfuse("pk", "sk", fetch=cloud, sleep=lambda s: None)
    with pytest.raises(psycopg.OperationalError):
        Retention(langfuse, away, now=lambda: NOW).prune()
    assert cloud.deleted == [] and cloud.requests == []


def test_a_failure_part_of_the_way_is_said_and_leaves_the_rest_for_the_next_night(
    corpus: str,
) -> None:
    cloud = Cloud()
    cloud.add("old-question", KEEP_DAYS + 2)
    cloud.fail = 500
    with pytest.raises(RetentionError) as failed:
        retention(corpus, cloud).prune()
    assert str(failed.value) == "Langfuse answered HTTP 500"  # its status, never its words
    cloud.fail = None
    cloud.too_fast = 2  # asked too fast: waited for, not failed on
    assert retention(corpus, cloud).prune().deleted == 1
    with pytest.raises(ValueError):
        retention(corpus, cloud).prune(days=29)  # past where records can be found at all
    with pytest.raises(ValueError):
        retention(corpus, cloud).prune(days=0)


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
    kept = "e" * 32
    shadow(corpus, kept)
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
    # Too old for its record still to be found: dropped from the list, not kept for ever.
    with psycopg.connect(corpus) as conn:
        conn.execute(
            "INSERT INTO trace_removal (trace_id, requested_at) VALUES"
            " ('long-ago', now() - interval '40 days'), (%s, now())",
            (kept,),
        )
    before = len(cloud.deleted)
    assert keeper.flush() == 1  # 'long-ago' is asked for once more, then dropped either way
    assert kept not in cloud.deleted and len(cloud.deleted) == before + 1
    assert count(corpus, "trace_removal") == 0


def test_the_service_itself_removes_a_deleted_answers_record_at_its_next_round(
    corpus: str, caplog
) -> None:
    """Not at night only: the service works the list off every ten minutes, and a Langfuse
    that is away costs nothing but the wait."""
    site = Site(corpus)
    machine(site.provider)
    cloud = Cloud()
    site.app = create_app(
        site.service, token=TOKEN, auth=site.auth, store=site.store, keeper=retention(corpus, cloud)
    )
    with site.browser(ANNA) as anna:
        asked = anna.post("/ask", json={"question": QUESTION}).json()
        assert asked["trace_id"]
        assert anna.post("/account/delete", json={"confirm": ANNA}).status_code == 200
        assert rows(corpus, "SELECT trace_id FROM trace_removal") == [(asked["trace_id"],)]
        cloud.fail = 503
        site.app.state.housekeeping()
        assert count(corpus, "trace_removal") == 1 and cloud.deleted == []
        assert "not removed at Langfuse yet: Langfuse answered HTTP 503" in caplog.text
        cloud.fail = None
        site.app.state.housekeeping()
    assert cloud.deleted == [asked["trace_id"]] and count(corpus, "trace_removal") == 0
    assert "records of 1 deleted answers removed at Langfuse" in caplog.text
