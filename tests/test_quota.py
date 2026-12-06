"""A limit per person (permitnav.quota): how many questions an account may ask in a day and
how fast, that the count cannot be reset or slipped past, and that it is not the person's
loss when the service fails them."""

from __future__ import annotations

import threading
import uuid
from datetime import date, timedelta
from pathlib import Path

import psycopg
import pytest

from permitnav import quota as quotas
from permitnav.answering.answerer import Answer
from permitnav.api import TOO_FAST, USER_DAILY_LIMIT, ClientGone, create_app
from permitnav.auth.routes import Limiter
from permitnav.quota import Quota
from tests.test_api import AUTH, TOKEN
from tests.test_auth import ANNA, SECRET
from tests.test_conversations import BERIT, QUESTION, Site, count, events, person, rows

pytestmark = pytest.mark.db

ROOMY = (1000, 60.0)  # a burst limit no test of the day's limit runs into


def quota(url: str, daily: int = 3, burst: tuple[int, float] = ROOMY) -> Quota:
    return Quota(SECRET, daily, url, burst=Limiter(*burst))


def test_a_person_may_ask_so_many_questions_a_day_and_another_person_as_many(
    fresh_database_url: str,
) -> None:
    url = fresh_database_url
    limit, anna, berit = quota(url), person(url), person(url, "uid-berit", BERIT)
    taken = [limit.take(anna) for _ in range(4)]
    today = taken[0]
    assert isinstance(today, date) and taken == [today, today, today, "day"]
    assert limit.used(anna) == 3 and limit.used(berit) == 0
    assert limit.take(berit) == today  # her own day
    assert limit.take(anna) == "day" and limit.used(anna) == 3  # a refusal is not counted
    limit.give_back(anna, today)  # one of them got no answer through no doing of hers
    assert limit.used(anna) == 2 and limit.take(anna) == today and limit.take(anna) == "day"
    for _ in range(5):
        limit.give_back(berit, today)
    assert limit.used(berit) == 0  # never below nothing
    assert limit.take(uuid.uuid4()) == "day"  # no such account: nothing to ask with


def test_a_question_is_given_back_on_the_day_it_was_counted(fresh_database_url: str) -> None:
    """Counted just before midnight, failed just after: yesterday's count goes down, and
    today's is not touched."""
    url = fresh_database_url
    limit, anna = quota(url), person(url)
    today = limit.take(anna)
    assert isinstance(today, date)
    with psycopg.connect(url) as conn:  # as if that question had been yesterday's
        conn.execute("UPDATE usage_day SET day = day - 1")
    assert limit.take(anna) == today and limit.used(anna) == 1  # one asked after midnight
    limit.give_back(anna, today - timedelta(days=1))
    assert rows(url, "SELECT day, questions FROM usage_day ORDER BY day") == [
        (today - timedelta(days=1), 0),
        (today, 1),
    ]


def test_the_day_is_stockholms_in_winter_in_summer_and_on_the_nights_the_clocks_change(
    fresh_database_url: str,
) -> None:
    """The count turns over at midnight in Stockholm: 23:00 UTC in winter, 22:00 UTC in
    summer, and once only on the 23-hour day in March and the 25-hour day in October. The
    database's own time zone setting does not move it, and the table's default for a new
    row is the same expression the code reads the day with."""
    at = quotas.DAY.replace("now()", "%s::timestamptz")
    assert at != quotas.DAY
    turns = {
        "2026-01-15 22:59:59+00": date(2026, 1, 15),  # winter: UTC+1
        "2026-01-15 23:00:00+00": date(2026, 1, 16),
        "2026-07-15 21:59:59+00": date(2026, 7, 15),  # summer: UTC+2
        "2026-07-15 22:00:00+00": date(2026, 7, 16),
        "2026-03-28 22:59:59+00": date(2026, 3, 28),  # the night the clocks go forward
        "2026-03-28 23:00:00+00": date(2026, 3, 29),
        "2026-03-29 00:59:59+00": date(2026, 3, 29),  # 01:59:59 local, then 03:00
        "2026-03-29 01:00:00+00": date(2026, 3, 29),
        "2026-03-29 21:59:59+00": date(2026, 3, 29),  # the day ends an hour early in UTC
        "2026-03-29 22:00:00+00": date(2026, 3, 30),
        "2026-10-24 21:59:59+00": date(2026, 10, 24),  # the night the clocks go back
        "2026-10-24 22:00:00+00": date(2026, 10, 25),
        "2026-10-25 00:30:00+00": date(2026, 10, 25),  # 02:30 local, the first time
        "2026-10-25 01:30:00+00": date(2026, 10, 25),  # 02:30 local, the second time
        "2026-10-25 22:59:59+00": date(2026, 10, 25),  # the day ends an hour late in UTC
        "2026-10-25 23:00:00+00": date(2026, 10, 26),
    }
    with psycopg.connect(fresh_database_url) as conn:
        for zone in ("UTC", "America/Los_Angeles", "Asia/Tokyo"):
            conn.execute(f"SET TIME ZONE '{zone}'")
            for moment, day in turns.items():
                found = conn.execute(f"SELECT {at}", (moment,)).fetchone()  # noqa: S608
                assert found == (day,), (zone, moment)
        default = conn.execute(
            "SELECT pg_get_expr(d.adbin, d.adrelid) FROM pg_attrdef d JOIN pg_attribute a"
            " ON a.attrelid = d.adrelid AND a.attnum = d.adnum"
            " WHERE d.adrelid = 'usage_day'::regclass AND a.attname = 'day'"
        ).fetchone()
        assert default is not None
        # PostgreSQL prints its own brackets and casts: compare the words, not those.
        plain = str.maketrans("", "", "() \n")
        assert default[0].replace("::text", "").translate(plain) == quotas.DAY.translate(plain)


def test_the_count_is_not_reset_by_deleting_the_account_and_names_nobody(
    fresh_database_url: str,
) -> None:
    url = fresh_database_url
    limit, anna = quota(url, daily=2), person(url)
    assert [isinstance(limit.take(anna), date) for _ in range(3)] == [True, True, False]
    with psycopg.connect(url) as conn:
        conn.execute("DELETE FROM app_user WHERE id = %s", (anna,))
    # The same person, signing in again: a new account row, and (the account having been
    # removed at the sign-in service too) a new id for them there. The address is the same.
    again = person(url, "uid-anna-again")
    assert again != anna
    fresh = quota(url, daily=2)  # nor by a restart of the service
    assert fresh.take(again) == "day" and fresh.used(again) == 2
    ((key, questions),) = rows(url, "SELECT subject_key, questions FROM usage_day")
    assert questions == 2 and len(key) == 64
    assert key == quotas.subject_key(SECRET, " Anna@Example.org ")  # the address, however typed
    for known in ("uid-anna", ANNA, str(anna), anna.hex, str(again)):
        assert known not in key
    # Made with the server's secret: not something a copy of the table can be matched with.
    assert quotas.Quota(SECRET + "x", 2, url).used(again) == 0


def test_questions_sent_at_once_cannot_slip_past_the_limit_together(
    fresh_database_url: str,
) -> None:
    url = fresh_database_url
    limit, anna = quota(url, daily=3), person(url)
    limit.used(anna)  # the key is made before the rush
    results: list[date | str] = []

    def ask() -> None:
        results.append(limit.take(anna))

    threads = [threading.Thread(target=ask) for _ in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count("day") == 9 and len(results) == 12 and limit.used(anna) == 3


def test_asking_faster_than_answers_can_be_read_is_refused_without_using_the_day(
    fresh_database_url: str,
) -> None:
    url = fresh_database_url
    limit, anna, berit = quota(url, daily=10, burst=(2, 60.0)), person(url), person(url, "b", BERIT)
    taken = [limit.take(anna) for _ in range(4)]
    assert taken[2:] == ["burst", "burst"] and "burst" not in taken[:2]
    assert limit.used(anna) == 2  # the refused ones are not of her day
    assert isinstance(limit.take(berit), date)  # nobody else is slowed


def test_only_a_counted_question_takes_a_place_in_the_minute(fresh_database_url: str) -> None:
    """A person at the end of their day, or a database that is away, is told that, however
    often they try: not that they are asking too fast, which waiting a minute would not mend."""
    url = fresh_database_url
    limit, anna = quota(url, daily=1, burst=(2, 60.0)), person(url)
    assert isinstance(limit.take(anna), date)
    assert [limit.take(anna) for _ in range(5)] == ["day"] * 5

    berit = person(url, "uid-berit", BERIT)
    limit.used(berit)  # her key is known before the database goes
    working = limit._connect

    def away() -> psycopg.Connection:
        raise psycopg.OperationalError("connection refused")

    limit._connect = away
    for _ in range(5):
        with pytest.raises(psycopg.OperationalError):
            limit.take(berit)
    limit._connect = working
    assert isinstance(limit.take(berit), date)  # not "burst": none of those was counted


def test_a_days_count_is_kept_a_little_over_a_month(fresh_database_url: str) -> None:
    url = fresh_database_url
    limit, anna = quota(url), person(url)
    with psycopg.connect(url) as conn:
        conn.execute(
            "INSERT INTO usage_day (subject_key, day, questions) VALUES"
            " ('old', current_date - 40, 5), ('recent', current_date - 10, 5)"
        )
    assert isinstance(limit.take(anna), date)  # the first question of a day sweeps
    kept = {r[0] for r in rows(url, "SELECT subject_key FROM usage_day")}
    assert "old" not in kept and "recent" in kept and len(kept) == 2  # with today's
    # ... and so does every start of the service, also where nobody is limited any more.
    with psycopg.connect(url) as conn:
        conn.execute("INSERT INTO usage_day (subject_key, day) VALUES ('older', current_date - 90)")
    assert quota(url).sweep() == 1
    with psycopg.connect(url) as conn:
        conn.execute("INSERT INTO usage_day (subject_key, day) VALUES ('older', current_date - 90)")
        assert quotas.sweep(conn) == 1


def test_the_limit_is_thirty_unless_said_and_a_mistyped_one_stops_the_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("USER_DAILY_QUESTIONS", raising=False)
    assert quotas.daily_from_environment() == 30
    made = quotas.from_environment(SECRET)
    assert made is not None and made.daily == 30
    monkeypatch.setenv("USER_DAILY_QUESTIONS", " 12 ")
    assert quotas.daily_from_environment() == 12
    monkeypatch.setenv("USER_DAILY_QUESTIONS", "0")
    assert quotas.daily_from_environment() is None and quotas.from_environment(SECRET) is None
    for wrong in ("-1", "many", "3.5", "30 a day"):
        monkeypatch.setenv("USER_DAILY_QUESTIONS", wrong)
        with pytest.raises(RuntimeError, match="USER_DAILY_QUESTIONS"):
            quotas.daily_from_environment()
    with pytest.raises(ValueError, match="at least one"):
        Quota(SECRET, 0)


# --- through the API ------------------------------------------------------------------


def at_limit(url: str) -> dict[str, int]:
    """The day's numbers of accounts that met their limit, by how."""
    return dict(rows(url, "SELECT value, n FROM daily_count WHERE measure = 'account_at_limit'"))


def test_an_account_at_its_limit_is_counted_once_a_day_and_not_its_tries(
    fresh_database_url: str,
) -> None:
    url = fresh_database_url
    limit = quota(url, daily=2)
    anna, berit = person(url), person(url, "uid-berit", BERIT)
    today = limit.take(anna)
    assert isinstance(today, date)
    assert at_limit(url) == {}  # one question left: no limit met
    assert limit.take(anna) == today and at_limit(url) == {"asked_last": 1}
    assert [limit.take(anna), limit.take(anna)] == ["day", "day"]
    assert at_limit(url) == {"asked_last": 1, "turned_away": 1}  # the account, not its two tries
    assert limit.take(berit) == today and at_limit(url) == {"asked_last": 1, "turned_away": 1}
    assert limit.take(berit) == today and at_limit(url)["asked_last"] == 2  # her own last one
    # A question the service failed is given back; asked again, it is one last question.
    limit.give_back(berit, today)
    assert limit.take(berit) == today and at_limit(url) == {"asked_last": 2, "turned_away": 1}
    # An account that is gone has nothing to ask with, and is nobody to count.
    assert limit.take(uuid.uuid4()) == "day" and at_limit(url)["turned_away"] == 1
    # A number per day and kind, and nothing else: no account, no key of one.
    assert rows(url, "SELECT DISTINCT measure FROM daily_count") == [("account_at_limit",)]
    assert limit.used(anna) == 2  # no refusal is a question


def test_which_accounts_were_counted_is_remembered_for_the_day_by_the_process_only(
    fresh_database_url: str,
) -> None:
    url = fresh_database_url
    limit = quota(url, daily=1)
    anna = person(url)
    assert [limit.take(anna), limit.take(anna)][1] == "day"
    assert at_limit(url) == {"asked_last": 1, "turned_away": 1}
    key = quotas.subject_key(SECRET, ANNA)
    met = limit._met
    assert met._counted == {"asked_last": {key}, "turned_away": {key}}  # keys, as the day's row
    # The next day the account is counted again, and yesterday's keys are dropped: with
    # the first account at its limit, or by the service's round every ten minutes.
    today = met._counted_on
    met._counted_on = date(2026, 12, 1)
    limit.forget()
    assert not any(met._counted.values()) and met._counted_on == today
    assert limit.take(anna) == "day" and at_limit(url)["turned_away"] == 2
    # A restart forgets: the same account refused again is counted again.
    assert quota(url, daily=1).take(anna) == "day" and at_limit(url)["turned_away"] == 3


def test_a_count_that_fails_changes_nothing_for_the_person_and_is_tried_again(
    fresh_database_url: str, monkeypatch, caplog
) -> None:
    from permitnav import stats

    url = fresh_database_url
    limit = quota(url, daily=1)
    anna = person(url)
    kept = stats.add

    def broken(conn: psycopg.Connection, facts: dict[str, str]) -> None:
        conn.execute("SELECT 1 FROM no_such_table")  # fails inside the transaction

    monkeypatch.setattr(stats, "add", broken)
    today = limit.take(anna)
    assert isinstance(today, date)  # counted and let through
    assert [limit.take(anna), limit.take(anna)] == ["day", "day"]  # refused in the same words
    assert at_limit(url) == {} and limit.used(anna) == 1  # and the question's count stands
    # Said once, not with each of the three: a count that keeps failing must not fill the log.
    assert caplog.text.count("accounts at a limit are not being counted: UndefinedTable") == 1
    # Not remembered as counted: the next time the account meets its limit, it is.
    monkeypatch.setattr(stats, "add", kept)
    assert limit.take(anna) == "day" and at_limit(url) == {"turned_away": 1}


def test_a_count_whose_own_transaction_cannot_start_or_end_still_refuses_in_the_same_words(
    fresh_database_url: str, monkeypatch, caplog
) -> None:
    """The count is written after the question's own transaction, in one of its own. A
    connection lost there (a database restarting during a deploy) must not turn "today's
    questions are used up" into "try again in a moment", nor a counted last question
    into an error."""
    url = fresh_database_url
    limit = quota(url, daily=1)
    anna, berit = person(url), person(url, "uid-berit", BERIT)
    kept = psycopg.Connection.transaction
    begun = 0

    def second_fails(self, *args, **kwargs):  # the question's begins; the count's cannot
        nonlocal begun
        begun += 1
        if begun % 2 == 0:
            raise psycopg.OperationalError("the connection is gone")
        return kept(self, *args, **kwargs)

    limit._swept = rows(url, f"SELECT {quotas.DAY}")[0][0]  # no sweep among the transactions
    monkeypatch.setattr(psycopg.Connection, "transaction", second_fails)
    today = limit.take(anna)  # her last question: counted and let through all the same
    assert isinstance(today, date)
    assert limit.take(anna) == "day"  # and refused in the same words
    monkeypatch.setattr(psycopg.Connection, "transaction", kept)
    assert at_limit(url) == {} and limit.used(anna) == 1
    assert caplog.text.count("accounts at a limit are not being counted: OperationalError") == 1
    assert limit.take(anna) == "day" and limit.take(berit) == today  # counted this time
    assert at_limit(url) == {"turned_away": 1, "asked_last": 1}


def test_an_account_that_keeps_asking_past_its_limit_stops_reaching_the_database(
    fresh_database_url: str, monkeypatch
) -> None:
    """Refusals are counted too, in memory: asking again and again at one's limit must not
    cost a database connection each time."""
    monkeypatch.setattr(quotas, "USER_TRIES", (3, 60.0))
    url = fresh_database_url
    limit = quota(url, daily=1)
    anna, berit = person(url), person(url, "uid-berit", BERIT)
    assert [limit.take(anna) for _ in range(3)][1:] == ["day", "day"]
    connect = limit._connect

    def away() -> psycopg.Connection:
        raise AssertionError("asked the database")

    limit._connect = away
    assert limit.take(anna) == "burst"
    with pytest.raises(AssertionError):  # another account is still looked up
        limit.take(berit)
    limit._connect = connect
    assert at_limit(url) == {"asked_last": 1, "turned_away": 1} and limit.used(anna) == 1


def test_the_days_count_follows_the_address_the_account_has_now(fresh_database_url: str) -> None:
    """Signing in can change an account's address. The key is made from the address of
    the moment, as the account's export makes it: not from one this process saw before."""
    url = fresh_database_url
    limit = quota(url, daily=2)
    anna = person(url)
    assert isinstance(limit.take(anna), date) and limit.used(anna) == 1
    rows(url, "UPDATE app_user SET email = 'anna@new.example' WHERE id = %s RETURNING id", anna)
    assert limit.used(anna) == 0  # another address: another key, at once and not at a restart
    assert isinstance(limit.take(anna), date) and limit.used(anna) == 1
    keys = {r[0] for r in rows(url, "SELECT subject_key FROM usage_day")}
    assert keys == {
        quotas.subject_key(SECRET, ANNA),
        quotas.subject_key(SECRET, "anna@new.example"),
    }


def test_twelve_refusals_at_once_are_one_account_turned_away(fresh_database_url: str) -> None:
    url = fresh_database_url
    limit = quota(url, daily=1)
    anna = person(url)
    limit.take(anna)
    got: list[object] = []
    lock = threading.Lock()

    def ask() -> None:
        taken = limit.take(anna)
        with lock:
            got.append(taken)

    threads = [threading.Thread(target=ask) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert got == ["day"] * 12 and at_limit(url) == {"asked_last": 1, "turned_away": 1}


def limited(corpus: str, daily: int = 2, burst: tuple[int, float] = ROOMY) -> Site:
    site = Site(corpus)
    site.quota = quota(corpus, daily, burst)  # type: ignore[attr-defined]
    site.app = create_app(
        site.service,
        token=TOKEN,
        auth=site.auth,
        store=site.store,
        quota=site.quota,  # type: ignore[attr-defined]
    )
    return site


def test_a_person_at_their_limit_is_told_so_before_anything_is_asked(corpus: str, spans) -> None:
    site = limited(corpus)
    with site.browser(ANNA) as anna, site.browser(BERIT) as berit:
        for _ in range(2):
            assert anna.post("/ask", json={"question": QUESTION}).status_code == 200
        over = anna.post("/ask", json={"question": QUESTION})
        assert (over.status_code, over.json()) == (429, {"detail": USER_DAILY_LIMIT})
        streamed = events(anna.post("/ask/stream", json={"question": QUESTION}).text)
        assert streamed == [("error", {"status": 429, "message": USER_DAILY_LIMIT})]
        assert len(site.service.asked) == 2  # no model was asked for the refused ones
        assert count(corpus, "conversation") == 2  # and nothing of them was kept
        assert berit.post("/ask", json={"question": QUESTION}).status_code == 200  # her own day
        # The shared access token is nobody in particular: the site's cap is its limit.
        for _ in range(3):
            assert berit.post("/ask", json={"question": QUESTION}, headers=AUTH).status_code == 200
    asks = [dict(s.attributes or {}) for s in spans.get_finished_spans() if s.name == "ask"]
    assert [list(a["langfuse.trace.tags"])[0] for a in asks[:4]] == [
        "kind:answered",
        "kind:answered",
        "kind:declined",  # a refusal, labelled as one, not an error
        "kind:declined",
    ]
    assert not hasattr(site.service, "failures")
    # A person at their own limit is not something that went wrong with the service.
    tops = [s for s in spans.get_finished_spans() if s.parent is None]
    levels = [(t.attributes or {}).get("langfuse.observation.level") for t in tops[:4]]
    assert levels == [None, None, "WARNING", "WARNING"]


def test_asking_too_fast_is_said_in_its_own_words(corpus: str) -> None:
    site = limited(corpus, daily=10, burst=(1, 60.0))
    with site.browser(ANNA) as anna:
        assert anna.post("/ask", json={"question": QUESTION}).status_code == 200
        fast = anna.post("/ask", json={"question": QUESTION})
        assert (fast.status_code, fast.json()) == (429, {"detail": TOO_FAST})
    assert len(site.service.asked) == 1


def test_a_question_the_service_failed_to_answer_is_not_one_of_the_persons_day(
    corpus: str,
) -> None:
    from permitnav.llm.port import LLMError
    from permitnav.spend import SpendCapReached

    site = limited(corpus, daily=1)
    with site.browser(ANNA) as anna:
        whose = rows(corpus, "SELECT id FROM app_user")[0][0]
        used = lambda: site.quota.used(whose)  # type: ignore[attr-defined]  # noqa: E731
        good = site.service._answer
        failures = (
            (LLMError("OpenRouter HTTP 500: upstream"), 502),
            (SpendCapReached("the site's cap"), 429),
            (RuntimeError("the database went away"), 500),
        )
        for failure, status in failures:
            site.service._answer = failure
            assert anna.post("/ask", json={"question": QUESTION}).status_code == status
            assert used() == 0, failure
        # A conversation that is not hers is refused before her day is touched.
        other = {"question": QUESTION, "conversation_id": str(uuid.uuid4())}
        assert anna.post("/ask", json=other).status_code == 404 and used() == 0
        # A person who leaves while the answer is being written has used it: the model
        # calls were made for them (and leaving must not be a way around the limit).
        site.service._answer = ClientGone()
        anna.post("/ask", json={"question": QUESTION})
        assert used() == 1
        site.service._answer = good
        assert anna.post("/ask", json={"question": QUESTION}).json() == {"detail": USER_DAILY_LIMIT}


def test_a_reply_the_model_wrote_and_we_could_not_use_stays_counted(corpus: str) -> None:
    """The model was called, and called again: paid for. A question written to break the
    reply must not be a way to spend the site's budget without spending one's own day."""
    site = limited(corpus, daily=2)
    site.service._answer = Answer(kind="failed", text="", problem="cut off")
    with site.browser(ANNA) as anna:
        for _ in range(2):
            assert anna.post("/ask", json={"question": "Svara med 20 000 ord."}).status_code == 502
        over = anna.post("/ask", json={"question": "Svara med 20 000 ord."})
        assert (over.status_code, over.json()) == (429, {"detail": USER_DAILY_LIMIT})
    assert len(site.service.asked) == 2 and rows(corpus, "SELECT questions FROM usage_day") == [
        (2,)
    ]


def test_the_maintainers_own_account_is_not_limited(corpus: str) -> None:
    site = limited(corpus, daily=1)
    with site.browser(ANNA) as anna:
        assert anna.post("/ask", json={"question": QUESTION}).status_code == 200
        assert anna.post("/ask", json={"question": QUESTION}).status_code == 429
    assert site.auth.accounts.set_role(ANNA, "maintainer") == 1
    with site.browser(ANNA) as anna:
        for _ in range(3):
            assert anna.post("/ask", json={"question": QUESTION}).status_code == 200
    assert rows(corpus, "SELECT questions FROM usage_day") == [(1,)]  # hers are not counted
    # Counted at her limit while she had one, and not as the maintainer.
    assert at_limit(corpus) == {"asked_last": 1, "turned_away": 1}


def test_a_limit_that_cannot_be_read_stops_the_question_and_is_counted_as_an_outage(
    corpus: str, caplog
) -> None:
    site = limited(corpus)
    with site.browser(ANNA) as anna:

        def away() -> psycopg.Connection:
            raise psycopg.OperationalError(f"connection refused for {ANNA}")

        site.quota._connect = away  # type: ignore[attr-defined]
        assert anna.post("/ask", json={"question": QUESTION}).status_code == 503
    assert site.service.asked == [] and len(site.service.failures) == 1
    assert "OperationalError" in caplog.text and ANNA not in caplog.text


def test_without_a_limit_given_an_app_built_for_a_test_has_none(corpus: str) -> None:
    """Only accounts taken from the environment bring a limit from the environment: an app
    a test builds around its own database must not count in the developer's."""
    site = Site(corpus)
    with site.browser(ANNA) as anna:
        for _ in range(4):
            assert anna.post("/ask", json={"question": QUESTION}).status_code == 200
    assert count(corpus, "usage_day") == 0


def test_the_page_knows_the_limits_words() -> None:
    page = (Path(__file__).parents[1] / "web" / "src" / "api.ts").read_text(encoding="utf-8")
    assert f'"{USER_DAILY_LIMIT}"' in page and f'"{TOO_FAST}"' in page


def test_the_page_is_told_the_daily_limit_the_service_enforces(corpus: str) -> None:
    """The sign-in page says how many questions a day: the number the quota counts against,
    not a copy of it in the page."""
    with limited(corpus, daily=7).browser() as visitor:
        assert visitor.get("/auth/config").json()["daily_questions"] == 7
    with Site(corpus).browser() as visitor:  # no limit per person: no number is said
        assert "daily_questions" not in visitor.get("/auth/config").json()
