"""Shared fixtures. Database tests run against a fresh, throwaway database per test session."""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from psycopg import sql
from psycopg.conninfo import make_conninfo

from permitnav import db, tracing

# Tests trace into memory, installed before anything else can configure tracing: a test run
# never exports to Langfuse or a file, whatever keys are set in the developer's shell.
SPANS = InMemorySpanExporter()
_test_provider = TracerProvider(sampler=tracing._questions_only())  # as in production
_test_provider.add_span_processor(SimpleSpanProcessor(SPANS))
trace.set_tracer_provider(_test_provider)
tracing._provider = _test_provider


@pytest.fixture
def spans() -> Iterator[InMemorySpanExporter]:
    SPANS.clear()
    tracing.set_content_mode("metadata")
    yield SPANS
    tracing.set_content_mode("metadata")


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    base = os.environ.get("DATABASE_URL")
    if not base:
        pytest.skip("DATABASE_URL not set; start Postgres with `docker compose up -d db`")
    name = f"permitnav_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    test_url = make_conninfo(base, dbname=name)
    try:
        yield test_url
    finally:
        with psycopg.connect(base, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def conn(database_url: str) -> Iterator[psycopg.Connection]:
    """A migrated database; each test runs in a transaction that is always rolled back.

    Code under test that opens its own transaction gets a savepoint inside it. Deferred
    constraints are made immediate so violations show up in the test, not at a commit
    that never happens.
    """
    with psycopg.connect(database_url) as connection:
        db.migrate(connection)
        connection.commit()
        with connection.transaction(force_rollback=True):
            connection.execute("SET CONSTRAINTS ALL IMMEDIATE")
            yield connection


@pytest.fixture
def fresh_database_url() -> Iterator[str]:
    """A migrated database of its own, for tests that check what is really committed."""
    base = os.environ.get("DATABASE_URL")
    if not base:
        pytest.skip("DATABASE_URL not set; start Postgres with `docker compose up -d db`")
    name = f"permitnav_fresh_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    url = make_conninfo(base, dbname=name)
    try:
        with psycopg.connect(url) as connection:
            db.migrate(connection)
        yield url
    finally:
        with psycopg.connect(base, autocommit=True) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def corpus(fresh_database_url: str) -> str:
    """A database of its own with a statute in it: stored citations and sources must name
    real wordings."""
    from tests.test_ingest import FIXTURE, ingest

    with psycopg.connect(fresh_database_url) as conn:
        ingest(conn, FIXTURE, 20)
    return fresh_database_url


@pytest.fixture(autouse=True)
def _no_answer_settings_from_the_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    """AnswerConfig reads ANSWER_REASONING_EFFORT, ANSWER_STRUCTURED and ANSWER_RULING_NOTES:
    tests must not depend on the shell's .env."""
    monkeypatch.delenv("ANSWER_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("ANSWER_STRUCTURED", raising=False)
    monkeypatch.delenv("ANSWER_RULING_NOTES", raising=False)
    monkeypatch.delenv("OPENROUTER_DATA_POLICY", raising=False)  # read by every OpenRouterLLM
    monkeypatch.delenv("AUTH_ENABLED", raising=False)  # accounts: off unless a test sets them up
    monkeypatch.delenv(
        "MAINTAINER_TOKEN", raising=False
    )  # nobody's text recorded unless a test says
    monkeypatch.delenv("CONVERSATION_STORE", raising=False)
    monkeypatch.delenv("DELETION_LEDGER", raising=False)  # deletions listed outside the database
    monkeypatch.delenv("OPERATOR_NAME", raising=False)  # read by /auth/config
    monkeypatch.delenv("OPERATOR_CONTACT", raising=False)
    monkeypatch.delenv("OPERATOR_POLICY", raising=False)
    # Nor may the developer's own tokens or live-judge setting reach a test's app.
    monkeypatch.delenv("MAINTAINER_TOKEN", raising=False)
    monkeypatch.delenv("LIVE_JUDGE_SHARE", raising=False)
    for name in (
        "SHADOW_JUDGE_MODEL",
        "SHADOW_JUDGE_REASONING_EFFORT",
        "SHADOW_JUDGE_LIMIT",
        "SHADOW_JUDGE_BUDGET_USD",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("PERMITNAV_VERSION", raising=False)
    monkeypatch.setattr(tracing, "_versions", {})  # an app under test sets them at start
