"""Questions without an account (permitnav.quota.Guests): a few a day per internet address,
so many a day for all of them together, nothing of theirs kept, and nothing an account has
within their reach."""

from __future__ import annotations

import threading
from datetime import date

import psycopg
import pytest

from permitnav import quota as quotas
from permitnav.answering.answerer import Answer
from permitnav.api import (
    GUEST_DAILY_LIMIT,
    GUEST_HEADER,
    GUESTS_FULL,
    TOO_FAST,
    ClientGone,
    create_app,
)
from permitnav.auth.routes import Limiter
from permitnav.evals.judge import Judge
from permitnav.llm.fake import ScriptedLLM
from permitnav.online import Online
from permitnav.quota import GUESTS, Guests, guest_key, network
from tests.test_api import AUTH, TOKEN, SlowService, leave_at, served, wait_for
from tests.test_auth import ANNA, SECRET
from tests.test_conversations import QUESTION, SITE, Site, answered, count, events, rows
from tests.test_online import FAITHFUL, totals
from tests.test_quota import ROOMY, quota

pytestmark = pytest.mark.db

HOME, OFFICE = "203.0.113.7", "198.51.100.20"
GUEST = {GUEST_HEADER: "1"}


def guests(url: str, daily: int = 3, total: int = 100, burst: tuple[int, float] = ROOMY) -> Guests:
    return Guests(SECRET, daily, total, url, burst=Limiter(*burst))


def test_an_address_may_ask_so_many_a_day_and_another_address_as_many(
    fresh_database_url: str,
) -> None:
    url = fresh_database_url
    limit = guests(url)
    taken = [limit.take(HOME) for _ in range(4)]
    today = taken[0][0]
    assert isinstance(today, date)
    assert taken == [(today, 2), (today, 1), (today, 0), "day"]  # with what is left each time
    assert limit.take(OFFICE) == (today, 2)  # its own day
    assert limit.take(HOME) == "day" and limit.asked() == 4  # a refusal is not counted
    limit.give_back(HOME, today)  # one of them got no answer through no doing of the asker's
    assert limit.asked() == 3 and limit.take(HOME) == (today, 0) and limit.take(HOME) == "day"
    for _ in range(9):
        limit.give_back(OFFICE, today)
    assert limit.take(OFFICE) == (today, 2)  # never below nothing


def test_all_without_an_account_share_a_number_and_a_refusal_there_costs_the_address_nothing(
    fresh_database_url: str,
) -> None:
    url = fresh_database_url
    limit = guests(url, daily=2, total=3)
    today = limit.take(HOME)[0]  # the Stockholm day, which is not always the machine's
    assert isinstance(today, date)
    assert limit.take(HOME)[1] == 0
    assert limit.take(OFFICE)[1] == 1  # the third of all
    assert limit.take(OFFICE) == "full" and limit.take("192.0.2.1") == "full"
    assert limit.take(HOME) == "day"  # its own limit is what an address at it is told
    assert limit.asked() == 3
    # Refused for the number all share: the address's own count stayed where it was.
    key = guest_key(SECRET, OFFICE)
    assert rows(url, "SELECT questions FROM usage_day WHERE subject_key = %s", key) == [(1,)]
    assert count(url, "usage_day") == 3  # two addresses and the row all share: no third address
    limit.give_back(HOME, today)
    assert limit.take(OFFICE)[1] == 0  # room again


def at_limit(url: str) -> dict[str, int]:
    """The day's numbers of addresses that met a limit, by how."""
    return dict(rows(url, "SELECT value, n FROM daily_count WHERE measure = 'at_limit'"))


def test_an_address_at_a_limit_is_counted_once_a_day_and_not_its_tries(
    fresh_database_url: str,
) -> None:
    url = fresh_database_url
    limit = guests(url, daily=2, total=3)
    today = limit.take(HOME)[0]
    assert isinstance(today, date)
    assert at_limit(url) == {}  # one question left: no limit met
    assert limit.take(HOME) == (today, 0) and at_limit(url) == {"asked_last": 1}
    assert [limit.take(HOME), limit.take(HOME)] == ["day", "day"]
    assert at_limit(url) == {"asked_last": 1, "turned_away": 1}  # the address, not its two tries
    assert limit.take(OFFICE)[1] == 1  # the third of all: the day's total is used up
    assert [limit.take(OFFICE), limit.take(OFFICE), limit.take("192.0.2.1")] == ["full"] * 3
    assert at_limit(url) == {"asked_last": 1, "turned_away": 1, "day_full": 2}  # two addresses
    # Refused for the total, the address's own count is rolled back, and this number is not.
    assert count(url, "usage_day") == 3  # two addresses and the row all share
    limit.give_back(HOME, today)  # room for one again
    assert limit.take(OFFICE) == (today, 0) and limit.take(OFFICE) == "day"
    # Refused once already today: under the reason it met first. Its last question is new.
    assert at_limit(url) == {"asked_last": 2, "turned_away": 1, "day_full": 2}
    # HOME, with a question given back, is now refused for the total: an address already
    # counted as refused today is not counted again under another reason.
    assert limit.take(HOME) == "full" and at_limit(url)["day_full"] == 2
    # A number per day and kind, and nothing else: no address, no key of one.
    assert rows(url, "SELECT DISTINCT measure FROM daily_count") == [("at_limit",)]
    assert limit.asked() == 3  # no refusal is a question


def test_a_question_given_back_and_asked_again_is_one_last_question(
    fresh_database_url: str,
) -> None:
    url = fresh_database_url
    limit = guests(url, daily=1)
    today = limit.take(HOME)[0]
    assert isinstance(today, date)
    limit.give_back(HOME, today)  # the service failed it
    assert limit.take(HOME) == (today, 0) and at_limit(url) == {"asked_last": 1}


def test_twelve_refusals_at_once_are_one_address_turned_away(fresh_database_url: str) -> None:
    url = fresh_database_url
    limit = guests(url, daily=1)
    limit.take(HOME)
    got: list[object] = []
    lock = threading.Lock()

    def ask() -> None:
        taken = limit.take(HOME)
        with lock:
            got.append(taken)

    threads = [threading.Thread(target=ask) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert got == ["day"] * 12 and at_limit(url) == {"asked_last": 1, "turned_away": 1}


def test_which_addresses_were_counted_is_remembered_for_the_day_by_the_process_only(
    fresh_database_url: str, monkeypatch
) -> None:
    from datetime import datetime

    url = fresh_database_url
    limit = guests(url, daily=1)
    assert [limit.take(HOME), limit.take(HOME)][1] == "day"
    assert at_limit(url) == {"asked_last": 1, "turned_away": 1}
    key = guest_key(SECRET, HOME)
    # Keys, and no address.
    met = limit._met
    assert met._counted == {"asked_last": {key}, "turned_away": {key}, "day_full": set()}
    # The next day the address is counted again, and yesterday's keys are dropped: with
    # the first address at a limit, or by the service's round every ten minutes.
    today = met._counted_on
    met._counted_on = date(2026, 12, 1)
    limit.forget()
    assert not any(met._counted.values()) and met._counted_on == today
    assert limit.take(HOME) == "day" and at_limit(url)["turned_away"] == 2
    limit.forget()  # the same day: nothing is forgotten
    assert limit.take(HOME) == "day" and at_limit(url)["turned_away"] == 2

    # A thread that read the clock before midnight cannot undo what was remembered after it.
    class Earlier(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return datetime(2026, 12, 1, 23, 59, tzinfo=tz)

    with monkeypatch.context() as clock:
        clock.setattr(quotas, "datetime", Earlier)
        assert limit.take(HOME) == "day" and at_limit(url)["turned_away"] == 2
    # A restart forgets: the same address refused again is counted again. Said in DESIGN.md.
    assert guests(url, daily=1).take(HOME) == "day" and at_limit(url)["turned_away"] == 3


def test_each_kind_remembers_so_many_addresses_and_a_flood_of_one_does_not_silence_another(
    fresh_database_url: str, monkeypatch
) -> None:
    url = fresh_database_url
    monkeypatch.setattr(quotas, "MOST_REMEMBERED", 2)
    limit = guests(url, daily=1, total=2)
    limit.take(HOME)
    limit.take(OFFICE)  # the day's total is used up
    flood = [f"192.0.2.{n}" for n in range(1, 6)]
    assert [limit.take(address) for address in flood] == ["full"] * 5
    # No more are remembered than so many: past that none is added, and none counted.
    assert at_limit(url) == {"asked_last": 2, "day_full": 2}
    # An address refused at its own limit is still counted: that kind has its own room.
    assert limit.take(HOME) == "day" and limit.take(OFFICE) == "day"
    assert at_limit(url) == {"asked_last": 2, "day_full": 2, "turned_away": 2}
    assert limit.take(flood[0]) == "full" and at_limit(url)["day_full"] == 2  # once, as before


def test_a_count_that_fails_changes_nothing_for_the_asker_and_is_tried_again(
    fresh_database_url: str, monkeypatch, caplog
) -> None:
    from permitnav import stats

    url = fresh_database_url
    limit = guests(url, daily=1, total=2)
    kept = stats.add

    def broken(conn: psycopg.Connection, facts: dict[str, str]) -> None:
        conn.execute("SELECT 1 FROM no_such_table")  # fails inside the transaction

    monkeypatch.setattr(stats, "add", broken)
    today = limit.take(HOME)[0]
    assert isinstance(today, date)
    assert limit.take(HOME) == "day"  # refused in the same words
    assert limit.take(OFFICE) == (today, 0)  # counted and answered; the total is now used up
    assert limit.take("192.0.2.1") == "full"
    assert at_limit(url) == {} and limit.asked() == 2  # and the questions' counts stand
    # Said once, not with each of the four: a count that keeps failing must not fill the log.
    assert caplog.text.count("addresses at a limit are not being counted: UndefinedTable") == 1
    assert "203.0.113.7" not in caplog.text and guest_key(SECRET, HOME) not in caplog.text
    monkeypatch.setattr(stats, "add", kept)
    assert limit.take(HOME) == "day" and limit.take("192.0.2.1") == "full"
    assert at_limit(url) == {"turned_away": 1, "day_full": 1}  # not remembered as counted


def test_a_count_whose_own_transaction_cannot_start_or_end_still_refuses_in_the_same_words(
    fresh_database_url: str, monkeypatch, caplog
) -> None:
    """The count is written after the question's own transaction, in one of its own. A
    connection lost there (a database restarting during a deploy) must not turn "the
    day's questions are used up" into "try again in a moment"."""
    url = fresh_database_url
    limit = guests(url, daily=1, total=1)
    limit.take(HOME)
    kept = psycopg.Connection.transaction
    begun = 0

    def second_fails(self, *args, **kwargs):  # the question's begins; the count's cannot
        nonlocal begun
        begun += 1
        if begun % 2 == 0:
            raise psycopg.OperationalError("the connection is gone")
        return kept(self, *args, **kwargs)

    monkeypatch.setattr(psycopg.Connection, "transaction", second_fails)
    assert limit.take(OFFICE) == "full" and limit.take(HOME) == "day"
    monkeypatch.setattr(psycopg.Connection, "transaction", kept)
    assert at_limit(url) == {"asked_last": 1}  # HOME's last question, before the fault
    assert caplog.text.count("addresses at a limit are not being counted: OperationalError") == 1
    assert limit.take(OFFICE) == "full" and limit.take(HOME) == "day"  # counted this time
    assert at_limit(url) == {"asked_last": 1, "day_full": 1, "turned_away": 1}


def test_an_ipv6_network_is_one_asker_and_what_is_no_address_is_one_too() -> None:
    assert network("2001:db8:1:2:aaaa:bbbb:cccc:dddd") == network("2001:db8:1:2::1")
    assert network("2001:db8:1:3::1") != network("2001:db8:1:2::1")
    assert network("::ffff:203.0.113.7") == network(" 203.0.113.7 ") == HOME
    assert network("testclient") == network("") == network("1.2.3.4, 5.6.7.8") == "unknown"
    assert guest_key(SECRET, "2001:db8:1:2::9") == guest_key(SECRET, "2001:db8:1:2::1")
    assert guest_key(SECRET, HOME) != guest_key("another-secret-of-thirty-two-chars", HOME)


def test_the_table_holds_no_address(fresh_database_url: str) -> None:
    url = fresh_database_url
    guests(url).take(HOME)
    keys = {r[0] for r in rows(url, "SELECT subject_key FROM usage_day")}
    assert keys == {guest_key(SECRET, HOME), GUESTS}
    assert not any(HOME in key for key in keys)
    assert len(guest_key(SECRET, HOME)) == len("guest:") + 64


def test_twelve_questions_at_once_take_their_turns(fresh_database_url: str) -> None:
    url = fresh_database_url
    limit = guests(url, daily=3)
    got: list[object] = []
    lock = threading.Lock()

    def ask() -> None:
        taken = limit.take(HOME)
        with lock:
            got.append(taken)

    threads = [threading.Thread(target=ask) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sum(1 for g in got if not isinstance(g, str)) == 3 and got.count("day") == 9
    assert limit.asked() == 3


def test_an_addresss_count_goes_when_its_day_is_over_and_the_days_number_stays(
    fresh_database_url: str,
) -> None:
    url = fresh_database_url
    limit = guests(url)
    limit.take(HOME)
    with psycopg.connect(url) as conn:
        conn.execute("INSERT INTO usage_day (subject_key, questions) VALUES ('an-account', 4)")
        conn.execute("UPDATE usage_day SET day = day - 1")
    limit.take(OFFICE)
    with psycopg.connect(url) as conn:
        assert quotas.sweep(conn) == 1
    # the Stockholm day, as the counts are kept: the database's current_date is UTC's, a
    # day behind for the first hour or two after midnight in Sweden
    kept = set(rows(url, f"SELECT subject_key, day < {quotas.DAY} FROM usage_day"))
    assert kept == {
        (GUESTS, True),  # how many were asked yesterday: no address in it
        ("an-account", True),  # an account's count is kept its 35 days
        (GUESTS, False),
        (guest_key(SECRET, OFFICE), False),  # today's is still needed
    }
    with psycopg.connect(url) as conn:
        conn.execute("UPDATE usage_day SET day = day - 40")
        assert quotas.sweep(conn) == 4  # and by age, like every other count


def test_the_days_numbers_are_read_for_the_last_days_and_no_addresss_count_with_them(
    fresh_database_url: str,
) -> None:
    url = fresh_database_url
    limit = guests(url)
    with psycopg.connect(url) as conn:
        assert quotas.guests_by_day(conn, 30) == []
    limit.take(HOME)
    limit.take(OFFICE)
    with psycopg.connect(url) as conn:
        conn.execute("UPDATE usage_day SET day = day - 3")
    today = limit.take(HOME)[0]
    assert isinstance(today, date)
    limit.take(OFFICE)
    limit.give_back(OFFICE, today)
    with psycopg.connect(url) as conn:
        conn.execute("INSERT INTO usage_day (subject_key, questions) VALUES ('an-account', 9)")
        by_day = quotas.guests_by_day(conn, 30)
        # What all asked, per day and oldest first: not the addresses' rows beside it, and
        # not an account's.
        assert [n for _, n in by_day] == [2, 1] and by_day[1][0] == today
        back = (today - by_day[0][0]).days  # 3, or 4 when midnight came in between
        assert quotas.guests_by_day(conn, back) == [(today, 1)]  # today and the days before
        assert quotas.guests_by_day(conn, back + 1) == by_day
    limit.give_back(HOME, today)
    with psycopg.connect(url) as conn:  # a day whose every question was given back: none
        assert [n for _, n in quotas.guests_by_day(conn, 30)] == [2]


def test_asking_without_an_account_is_off_unless_the_environment_says_how_much(
    monkeypatch,
) -> None:
    monkeypatch.delenv("GUEST_DAILY_QUESTIONS", raising=False)
    monkeypatch.delenv("GUEST_DAILY_TOTAL", raising=False)
    assert quotas.guests_from_environment(SECRET) is None and not quotas.guests_wanted()
    monkeypatch.setenv("GUEST_DAILY_QUESTIONS", "0")
    assert quotas.guests_from_environment(SECRET) is None and not quotas.guests_wanted()
    monkeypatch.setenv("GUEST_DAILY_QUESTIONS", " 5 ")
    made = quotas.guests_from_environment(SECRET)
    assert made is not None and (made.daily, made.total) == (5, 100) and quotas.guests_wanted()
    monkeypatch.setenv("GUEST_DAILY_TOTAL", "40")
    made = quotas.guests_from_environment(SECRET)
    assert made is not None and made.total == 40
    for name, wrong in (
        ("GUEST_DAILY_TOTAL", "0"),  # open on the page and answering nobody
        ("GUEST_DAILY_TOTAL", "many"),
        ("GUEST_DAILY_QUESTIONS", "-1"),
        ("GUEST_DAILY_QUESTIONS", "five"),
        ("GUEST_DAILY_QUESTIONS", "2.5"),
    ):
        monkeypatch.setenv("GUEST_DAILY_QUESTIONS", "5")
        monkeypatch.setenv("GUEST_DAILY_TOTAL", "40")
        monkeypatch.setenv(name, wrong)
        with pytest.raises(RuntimeError, match=name):
            quotas.guests_from_environment(SECRET)
    with pytest.raises(ValueError):
        Guests(SECRET, 0)
    with pytest.raises(ValueError):
        Guests(SECRET, 5, 0)


def test_the_environment_cannot_ask_for_guests_without_accounts(monkeypatch) -> None:
    monkeypatch.setenv("GUEST_DAILY_QUESTIONS", "5")
    monkeypatch.delenv("AUTH_ENABLED", raising=False)
    with pytest.raises(RuntimeError, match="GUEST_DAILY_QUESTIONS is set and AUTH_ENABLED is not"):
        create_app(token=TOKEN)
    monkeypatch.delenv("GUEST_DAILY_QUESTIONS")
    with pytest.raises(RuntimeError, match="beside accounts"):
        create_app(token=TOKEN, guests=Guests(SECRET, 5))


# --- through the API ------------------------------------------------------------------


def opened(corpus: str, daily: int = 2, total: int = 100, burst: tuple[int, float] = ROOMY) -> Site:
    site = Site(corpus)
    site.guests = guests(corpus, daily, total, burst)  # type: ignore[attr-defined]
    site.quota = quota(corpus, 2)  # type: ignore[attr-defined]
    site.app = create_app(
        site.service,
        token=TOKEN,
        auth=site.auth,
        store=site.store,
        quota=site.quota,  # type: ignore[attr-defined]
        guests=site.guests,  # type: ignore[attr-defined]
    )
    return site


def of(address: str) -> dict[str, str]:
    """A request without an account, as the proxy passes it on from this address."""
    return {**GUEST, "X-Forwarded-For": address}


def test_a_visitor_asks_without_an_account_and_nothing_of_it_is_kept(
    corpus: str, spans, caplog
) -> None:
    site = opened(corpus)
    with site.browser() as visitor:
        assert visitor.get("/auth/config").json()["guest_questions"] == 2
        asked = {
            "question": QUESTION,
            "history": ["En tidigare fråga"],
            "conversation": "0f8fad5b-d9cb-469f-a165-70867728950e",
        }
        first = visitor.post("/ask", json=asked, headers=of(HOME))
        assert first.status_code == 200
        body = first.json()
        assert body["kind"] == "answered" and body["guest_left"] == 1
        assert body["conversation_id"] is None and body["message_id"] is None
        assert body["recorded"] is False
        streamed = events(visitor.post("/ask/stream", json=asked, headers=of(HOME)).text)
        assert streamed[-1][0] == "answer" and streamed[-1][1]["guest_left"] == 0
        # The earlier questions are the browser's own to send: the server has none.
        assert site.service.histories == [["En tidigare fråga"]] * 2
    for table in ("conversation", "message", "app_user", "user_session"):
        assert count(corpus, table) == 0
    asks = [dict(s.attributes or {}) for s in spans.get_finished_spans() if s.name == "ask"]
    assert [sorted(a["langfuse.trace.tags"]) for a in asks] == [
        ["kind:answered", "topic:family", "traffic:guest"]
    ] * 2
    # The address is what the count is made from, and goes nowhere else.
    for span in spans.get_finished_spans():
        assert HOME not in str(dict(span.attributes or {}))
    assert HOME not in caplog.text
    assert not any(HOME in str(row) for row in rows(corpus, "SELECT * FROM usage_day"))


def test_a_visitor_at_the_limit_is_told_to_sign_in_before_anything_is_asked(
    corpus: str, spans
) -> None:
    site = opened(corpus)
    with site.browser() as visitor:
        for _ in range(2):
            assert (
                visitor.post("/ask", json={"question": QUESTION}, headers=of(HOME)).status_code
                == 200
            )
        over = visitor.post("/ask", json={"question": QUESTION}, headers=of(HOME))
        assert (over.status_code, over.json()) == (429, {"detail": GUEST_DAILY_LIMIT})
        streamed = events(
            visitor.post("/ask/stream", json={"question": QUESTION}, headers=of(HOME)).text
        )
        assert streamed == [("error", {"status": 429, "message": GUEST_DAILY_LIMIT})]
        assert len(site.service.asked) == 2  # no model was asked for the refused ones
        # Another address has its own day; so has an address in another IPv6 network.
        assert (
            visitor.post("/ask", json={"question": QUESTION}, headers=of(OFFICE)).status_code == 200
        )
        v6 = [of("2001:db8:1:2::1"), of("2001:db8:1:2:9:9:9:9"), of("2001:db8:1:2::3")]
        codes = [
            visitor.post("/ask", json={"question": QUESTION}, headers=h).status_code for h in v6
        ]
        assert codes == [200, 200, 429]  # one /64 is one asker
    asks = [dict(s.attributes or {}) for s in spans.get_finished_spans() if s.name == "ask"]
    assert [sorted(a["langfuse.trace.tags"])[0] for a in asks[:4]] == [
        "kind:answered",
        "kind:answered",
        "kind:declined",
        "kind:declined",
    ]
    assert not hasattr(site.service, "failures")  # a visitor at the limit is no outage
    # Two addresses asked their last question and asked again (one of them twice, one a
    # /64): addresses are what is counted, not their tries. OFFICE has one left.
    assert at_limit(corpus) == {"asked_last": 2, "turned_away": 2}
    tops = [s for s in spans.get_finished_spans() if s.parent is None]
    levels = [(t.attributes or {}).get("langfuse.observation.level") for t in tops[:4]]
    assert levels == [None, None, "WARNING", "WARNING"]


def test_the_address_is_the_one_the_proxy_saw_not_one_the_request_claims(corpus: str) -> None:
    site = opened(corpus, daily=1)
    with site.browser() as visitor:
        # Caddy puts the address it saw last; what a client wrote before it does not count.
        first = {**GUEST, "X-Forwarded-For": f"10.0.0.1, {HOME}"}
        again = {**GUEST, "X-Forwarded-For": f"10.9.9.9, {HOME}"}
        assert visitor.post("/ask", json={"question": QUESTION}, headers=first).status_code == 200
        assert visitor.post("/ask", json={"question": QUESTION}, headers=again).status_code == 429


def test_when_all_guests_have_asked_as_much_as_may_be_accounts_still_ask(corpus: str) -> None:
    site = opened(corpus, daily=2, total=2)
    with site.browser() as visitor, site.browser(ANNA) as anna:
        for address in (HOME, OFFICE):
            assert (
                visitor.post("/ask", json={"question": QUESTION}, headers=of(address)).status_code
                == 200
            )
        full = visitor.post("/ask", json={"question": QUESTION}, headers=of(HOME))
        assert (full.status_code, full.json()) == (429, {"detail": GUESTS_FULL})
        other = visitor.post("/ask", json={"question": QUESTION}, headers=of("192.0.2.1"))
        assert other.json() == {"detail": GUESTS_FULL}
        assert len(site.service.asked) == 2
        # What accounts may ask is their own: nobody without one uses it up.
        answered = anna.post("/ask", json={"question": QUESTION})
        assert answered.status_code == 200 and answered.json()["guest_left"] is None
    assert site.guests.asked() == 2  # type: ignore[attr-defined]


def test_asking_too_fast_without_an_account_is_said_in_its_own_words(corpus: str) -> None:
    site = opened(corpus, daily=10, burst=(1, 60.0))
    with site.browser() as visitor:
        assert (
            visitor.post("/ask", json={"question": QUESTION}, headers=of(HOME)).status_code == 200
        )
        fast = visitor.post("/ask", json={"question": QUESTION}, headers=of(HOME))
        assert (fast.status_code, fast.json()) == (429, {"detail": TOO_FAST})
    assert len(site.service.asked) == 1 and site.guests.asked() == 1  # type: ignore[attr-defined]


def test_only_our_own_pages_ask_without_an_account(corpus: str) -> None:
    from fastapi.testclient import TestClient

    site = opened(corpus)
    for origin in ({}, {"Origin": "https://elsewhere.example"}):
        with TestClient(site.app, base_url=SITE, headers=origin) as elsewhere:
            refused = elsewhere.post("/ask", json={"question": QUESTION}, headers=of(HOME))
            assert refused.status_code == 403
            stream = elsewhere.post("/ask/stream", json={"question": QUESTION}, headers=of(HOME))
            assert stream.status_code == 403
            assert (
                elsewhere.post("/source", json={"version_id": 7}, headers=of(HOME)).status_code
                == 403
            )
            click = {"helpful": True, "trace_id": "0" * 32}
            assert elsewhere.post("/rating", json=click, headers=of(HOME)).status_code == 403
            assert elsewhere.post("/feedback", json={}, headers=of(HOME)).status_code == 403
            assert (
                elsewhere.post(
                    "/feedback/withdraw", json={"withdraw_code": "x" * 32}, headers=of(HOME)
                ).status_code
                == 403
            )
    assert site.service.asked == [] and count(corpus, "usage_day") == 0


def test_without_the_word_for_it_nobody_is_let_in_without_an_account(corpus: str) -> None:
    """The page says it asks without an account; the server does not take a request that
    carries no session for one. A page that believes it is signed in is told it is not."""
    site = opened(corpus)
    with site.browser() as visitor:
        assert visitor.post("/ask", json={"question": QUESTION}).status_code == 401
        # A token that is wrong is wrong, also beside the word.
        wrong = {**of(HOME), "Authorization": "Bearer nope"}
        assert visitor.post("/ask", json={"question": QUESTION}, headers=wrong).status_code == 401
        # And a right one is the token's way in, not counted as anybody's address.
        right = {**of(HOME), **AUTH}
        assert visitor.post("/ask", json={"question": QUESTION}, headers=right).status_code == 200
    assert count(corpus, "usage_day") == 0


def test_where_guests_are_not_offered_the_word_opens_nothing(corpus: str) -> None:
    site = Site(corpus)
    with site.browser() as visitor, site.browser(ANNA) as anna:
        assert "guest_questions" not in visitor.get("/auth/config").json()
        assert (
            visitor.post("/ask", json={"question": QUESTION}, headers=of(HOME)).status_code == 401
        )
        assert visitor.post("/source", json={"version_id": 7}, headers=of(HOME)).status_code == 401
        assert visitor.post("/feedback", json={}, headers=of(HOME)).status_code == 401
        assert (
            visitor.post(
                "/feedback/withdraw", json={"withdraw_code": "x" * 32}, headers=of(HOME)
            ).status_code
            == 401
        )
        # Not for a signed-in browser either: the word is never quietly taken for a session.
        assert anna.post("/ask", json={"question": QUESTION}, headers=of(HOME)).status_code == 401
        assert anna.post("/ask", json={"question": QUESTION}).status_code == 200
    assert len(site.service.asked) == 1


def test_nothing_of_an_account_is_within_reach_without_one(corpus: str) -> None:
    site = opened(corpus)
    with site.browser(ANNA) as anna:
        kept = anna.post("/ask", json={"question": QUESTION}).json()["conversation_id"]
    with site.browser() as visitor:
        refused = [
            visitor.get("/conversations", headers=of(HOME)),
            visitor.post("/conversations/open", json={"id": kept}, headers=of(HOME)),
            visitor.post("/conversations/delete", json={"id": kept}, headers=of(HOME)),
            visitor.post("/conversations/delete-all", json={}, headers=of(HOME)),
            visitor.post("/account/export", json={}, headers=of(HOME)),
            visitor.post("/account/delete", json={"confirm": ANNA}, headers=of(HOME)),
            visitor.get("/auth-check", headers=of(HOME)),
            visitor.get("/me", headers=of(HOME)),
        ]
        assert [r.status_code for r in refused] == [401] * len(refused)
        # A question that names a stored conversation is asked as any other: nothing of
        # the conversation is read, and nothing is added to it.
        named = {"question": QUESTION, "conversation_id": kept, "turns_seen": 2}
        answered = visitor.post("/ask", json=named, headers=of(HOME)).json()
        assert answered["conversation_id"] is None and site.service.histories[-1] == []
    assert count(corpus, "conversation") == 1 and count(corpus, "message") == 2


def test_a_signed_in_browser_that_asks_without_its_account_is_counted_as_a_visitor(
    corpus: str,
) -> None:
    """Another tab signed in meanwhile: the page that asks without an account is answered
    as it asked, and nothing lands in the account behind its back."""
    site = opened(corpus)
    with site.browser(ANNA) as anna:
        answered = anna.post("/ask", json={"question": QUESTION}, headers=of(HOME)).json()
        assert answered["guest_left"] == 1 and answered["conversation_id"] is None
    assert count(corpus, "conversation") == 0
    assert (
        rows(corpus, "SELECT subject_key FROM usage_day WHERE subject_key NOT LIKE 'guest%%'") == []
    )


def test_a_question_the_service_failed_to_answer_is_not_counted_for_the_address(
    corpus: str,
) -> None:
    from permitnav.llm.port import LLMError
    from permitnav.spend import SpendCapReached

    site = opened(corpus, daily=1)
    key = guest_key(SECRET, HOME)
    used = lambda: rows(  # noqa: E731
        corpus, "SELECT subject_key, questions FROM usage_day ORDER BY subject_key"
    )
    with site.browser() as visitor:
        good = site.service._answer
        failures = (
            (LLMError("OpenRouter HTTP 500: upstream"), 502),
            (SpendCapReached("the site's cap"), 429),
            (RuntimeError("the database went away"), 500),
        )
        for failure, status in failures:
            site.service._answer = failure
            assert (
                visitor.post("/ask", json={"question": QUESTION}, headers=of(HOME)).status_code
                == status
            )
            assert used() == [(key, 0), (GUESTS, 0)], failure
        # Leaving while the answer is written, or a reply the model wrote that could not be
        # used: the calls were made, and neither is a way to ask for nothing.
        site.service._answer = ClientGone()
        visitor.post("/ask", json={"question": QUESTION}, headers=of(HOME))
        assert used() == [(key, 1), (GUESTS, 1)]
        site.service._answer = good
        over = visitor.post("/ask", json={"question": QUESTION}, headers=of(HOME))
        assert over.json() == {"detail": GUEST_DAILY_LIMIT}
        site.service._answer = Answer(kind="failed", text="", problem="cut off")
        assert (
            visitor.post("/ask", json={"question": QUESTION}, headers=of(OFFICE)).status_code == 502
        )
        assert (GUESTS, 2) in used()


def test_a_limit_that_cannot_be_read_stops_the_question(corpus: str, caplog) -> None:
    site = opened(corpus)
    with site.browser() as visitor:

        def away() -> psycopg.Connection:
            raise psycopg.OperationalError(f"connection refused for {HOME}")

        site.guests._connect = away  # type: ignore[attr-defined]
        assert (
            visitor.post("/ask", json={"question": QUESTION}, headers=of(HOME)).status_code == 503
        )
    assert site.service.asked == [] and len(site.service.failures) == 1
    assert "OperationalError" in caplog.text and HOME not in caplog.text


def test_a_visitor_opens_the_sources_of_an_answer_and_clicks_under_it_within_limits(
    corpus: str, monkeypatch
) -> None:
    from permitnav import api

    monkeypatch.setattr(api, "GUEST_SOURCES", (2, 3600.0))
    monkeypatch.setattr(api, "GUEST_RATINGS", (2, 86400.0))
    site = opened(corpus)
    version = 7  # the one wording the scripted service has
    with site.browser() as visitor:
        for _ in range(2):
            assert (
                visitor.post("/source", json={"version_id": version}, headers=of(HOME)).status_code
                == 200
            )
        assert (
            visitor.post("/source", json={"version_id": version}, headers=of(HOME)).status_code
            == 429
        )
        assert (
            visitor.post("/source", json={"version_id": version}, headers=of(OFFICE)).status_code
            == 200
        )
        click = {"helpful": True, "trace_id": "ab" * 16}
        saved = [visitor.post("/rating", json=click, headers=of(HOME)).json() for _ in range(3)]
        assert saved == [{"saved": True}, {"saved": True}, {"saved": False}]
        assert len(site.service.ratings) == 2  # the third was not counted anywhere
    with site.browser(ANNA) as anna:  # an account is not held to an address's limits
        for _ in range(4):
            assert anna.post("/source", json={"version_id": version}).status_code == 200


def test_the_page_knows_the_servers_words_for_these_limits_and_says_the_same_word() -> None:
    """The page shows a server's message only when it is one it knows, and offers the way
    to sign in beside these two; and it says "without an account" as the server reads it."""
    from pathlib import Path

    page = (Path(__file__).parents[1] / "web" / "src" / "api.ts").read_text(encoding="utf-8")
    for words in (GUEST_DAILY_LIMIT, GUESTS_FULL):
        assert f'"{words}"' in page
    assert '"X-PermitNav-Guest"' in page and GUEST_HEADER == "x-permitnav-guest"


def test_an_address_that_keeps_asking_past_its_limit_stops_reaching_the_database(
    fresh_database_url: str, monkeypatch
) -> None:
    """Refusals are counted too, in memory: asking again and again at one's limit must not
    cost a database connection each time."""
    monkeypatch.setattr(quotas, "GUEST_TRIES", (3, 60.0))
    limit = guests(fresh_database_url, daily=1)
    assert [limit.take(HOME) for _ in range(3)][1:] == ["day", "day"]

    def away() -> psycopg.Connection:
        raise AssertionError("asked the database")

    limit._connect = away
    assert limit.take(HOME) == "burst" and limit.take(" 203.0.113.7") == "burst"
    with pytest.raises(AssertionError):  # another address is still looked up
        limit.take(OFFICE)


def test_many_addresses_do_not_shut_the_next_visitor_out(corpus: str, monkeypatch) -> None:
    """A limiter that holds as many addresses as it can lets a new one through uncounted:
    it was built to stop a flood at sign-in, and here a flood must not close the sources
    or the question box to everybody else."""
    monkeypatch.setattr(Limiter, "MOST_KEYS", 1)
    site = opened(corpus, daily=1, burst=(6, 60.0))
    with site.browser() as visitor:
        assert visitor.post("/source", json={"version_id": 7}, headers=of(HOME)).status_code == 200
        for _ in range(3):  # the table is full of HOME: OFFICE is let through all the same
            opened_ = visitor.post("/source", json={"version_id": 7}, headers=of(OFFICE))
            assert opened_.status_code == 200
        assert (
            visitor.post("/ask", json={"question": QUESTION}, headers=of(HOME)).status_code == 200
        )
        asked = visitor.post("/ask", json={"question": QUESTION}, headers=of(OFFICE))
        assert asked.status_code == 200  # counted in the database, which is the limit that holds
        again = visitor.post("/ask", json={"question": QUESTION}, headers=of(OFFICE))
        assert again.json() == {"detail": GUEST_DAILY_LIMIT}


def test_clicks_without_an_account_are_on_a_traced_answer_and_bounded_for_all(
    corpus: str, monkeypatch
) -> None:
    from permitnav import api

    monkeypatch.setattr(api, "GUEST_RATINGS_ALL", (2, 86400.0))
    site = opened(corpus)
    with site.browser() as visitor:
        nothing = visitor.post("/rating", json={"helpful": False}, headers=of(HOME))
        assert nothing.json() == {"saved": False}  # no answer named: not counted anywhere
        click = {"helpful": True, "trace_id": "ab" * 16}
        saved = [
            visitor.post("/rating", json=click, headers=of(address)).json()["saved"]
            for address in (HOME, OFFICE, "192.0.2.1")
        ]
        assert saved == [True, True, False]  # the third address meets the number all share
    assert len(site.service.ratings) == 2
    with site.browser(ANNA) as anna:  # an account's click is its own, as before
        answer = anna.post("/ask", json={"question": QUESTION}).json()
        mine = {"helpful": True, "trace_id": answer["trace_id"], "message_id": answer["message_id"]}
        assert anna.post("/rating", json=mine).json() == {"saved": True}


GUEST_FEEDBACK = {
    "consent": True,
    "question": "Lönekrav?",
    "answer": "Svar [S1].",
    "kind": "answered",
    "as_of": "2026-12-24",
}


def test_a_visitor_saves_and_withdraws_feedback_within_per_address_limits(
    corpus: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    from permitnav import api

    monkeypatch.setattr(api, "GUEST_FEEDBACK_SAVES", (2, 86400.0))
    monkeypatch.setattr(api, "GUEST_FEEDBACK_RETRIES", (2, 86400.0))
    site = opened(corpus)

    def save(who, address: str, code: str, **changed: str) -> tuple[int, object]:
        body = {**GUEST_FEEDBACK, "withdraw_code": code * 43, **changed}
        r = who.post("/feedback", json=body, headers=of(address))
        return r.status_code, r.json()

    with site.browser() as visitor, site.browser(ANNA) as anna:
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            assert save(visitor, HOME, "a") == (200, {"saved": True})
            # What is refused for its text is counted too: looking at it is work.
            assert save(visitor, HOME, "b", comment="mejla a@b.se")[0] == 422
            # Past the per-address cap: nothing new is stored, in guest words.
            assert save(visitor, HOME, "c") == (429, {"detail": api.GUEST_FEEDBACK_TOO_OFTEN})
            # An unconfirmed save retried with the same code still replaces and succeeds.
            assert save(visitor, HOME, "a", comment="igen") == (200, {"saved": True})
            assert site.service.feedback["a" * 43].comment == "igen"
            # Past retries as well: stopped before looking at the text.
            assert save(visitor, HOME, "a", comment="mejla a@b.se") == (
                429,
                {"detail": api.FEEDBACK_STOPPED},
            )
            # Another address (and another IPv6 /64) has its own cap; same /64 shares one.
            assert save(visitor, OFFICE, "d") == (200, {"saved": True})
            assert save(visitor, "2001:db8:1:2::1", "e") == (200, {"saved": True})
            assert save(visitor, "2001:db8:1:2:9:9:9:9", "f") == (200, {"saved": True})
            assert save(visitor, "2001:db8:1:2::3", "g") == (
                429,
                {"detail": api.GUEST_FEEDBACK_TOO_OFTEN},
            )
            # Withdrawing works for guests and removes the row.
            gone = visitor.post(
                "/feedback/withdraw", json={"withdraw_code": "a" * 43}, headers=of(HOME)
            )
            assert gone.status_code == 200 and gone.json() == {"withdrawn": True}
            assert "a" * 43 not in site.service.feedback
        ours = [r.getMessage() for r in caplog.records if r.name.startswith("permitnav")]
        assert not any("feedback" in said.lower() or HOME in said for said in ours)
        # Signed-in accounts keep their own limits.
        assert (
            anna.post("/feedback", json={**GUEST_FEEDBACK, "withdraw_code": "z" * 43}).status_code
            == 200
        )


def test_guest_feedback_is_bounded_for_all_visitors_without_affecting_accounts(
    corpus: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from permitnav import api

    monkeypatch.setattr(api, "GUEST_FEEDBACK_SAVES", (5, 86400.0))
    monkeypatch.setattr(api, "GUEST_FEEDBACK_SAVES_ALL", (2, 86400.0))
    monkeypatch.setattr(api, "GUEST_FEEDBACK_RETRIES_ALL", (2, 86400.0))
    site = opened(corpus)

    with site.browser() as visitor, site.browser(ANNA) as anna:
        for address, code in ((HOME, "a"), (OFFICE, "b")):
            r = visitor.post(
                "/feedback",
                json={**GUEST_FEEDBACK, "withdraw_code": code * 43},
                headers=of(address),
            )
            assert r.status_code == 200
        # A third address meets the shared guest save cap without consuming its own save limit.
        full = visitor.post(
            "/feedback",
            json={**GUEST_FEEDBACK, "withdraw_code": "c" * 43},
            headers=of("192.0.2.1"),
        )
        assert (full.status_code, full.json()) == (429, {"detail": api.GUEST_FEEDBACK_FULL})
        # An unconfirmed save retried with an existing code still replaces when global cap is full.
        retry = visitor.post(
            "/feedback",
            json={**GUEST_FEEDBACK, "withdraw_code": "a" * 43, "comment": "updated"},
            headers=of(HOME),
        )
        assert retry.status_code == 200 and site.service.feedback["a" * 43].comment == "updated"
        # Past global retries too: stopped before inspecting text, in global (not per-IP) words.
        stopped = visitor.post(
            "/feedback",
            json={**GUEST_FEEDBACK, "withdraw_code": "b" * 43, "comment": "mejla a@b.se"},
            headers=of(OFFICE),
        )
        assert (stopped.status_code, stopped.json()) == (
            429,
            {"detail": api.GUEST_FEEDBACK_STOPPED_ALL},
        )
        # Signed-in accounts are unaffected by the shared guest cap.
        assert (
            anna.post("/feedback", json={**GUEST_FEEDBACK, "withdraw_code": "z" * 43}).status_code
            == 200
        )


def test_concurrent_guest_feedback_saves_do_not_bypass_per_address_cap(
    corpus: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from permitnav import api

    monkeypatch.setattr(api, "GUEST_FEEDBACK_SAVES", (3, 86400.0))
    monkeypatch.setattr(api, "GUEST_FEEDBACK_SAVES_ALL", (20, 86400.0))
    site = opened(corpus)
    workers = 15
    start = threading.Barrier(workers)
    statuses: list[int] = []
    lock = threading.Lock()

    def send(index: int) -> None:
        with site.browser() as client:
            start.wait()
            r = client.post(
                "/feedback",
                json={**GUEST_FEEDBACK, "withdraw_code": f"{index:02d}" + "c" * 41},
                headers=of(HOME),
            )
            with lock:
                statuses.append(r.status_code)

    threads = [threading.Thread(target=send, args=(i,)) for i in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert statuses.count(200) == 3 and statuses.count(429) == workers - 3
    assert len(site.service.feedback) == 3
    # Another address can still save: HOME's concurrent burst did not drain the global cap.
    with site.browser() as visitor:
        assert (
            visitor.post(
                "/feedback", json={**GUEST_FEEDBACK, "withdraw_code": "z" * 43}, headers=of(OFFICE)
            ).status_code
            == 200
        )


def test_guest_feedback_withdrawals_are_bounded_per_address_and_for_all(
    corpus: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from permitnav import api

    assert api.GUEST_FEEDBACK_WITHDRAWALS[0] >= 2 * api.GUEST_FEEDBACK_SAVES[0]
    assert api.GUEST_FEEDBACK_WITHDRAWALS_ALL[0] >= 2 * api.GUEST_FEEDBACK_SAVES_ALL[0]
    monkeypatch.setattr(api, "GUEST_FEEDBACK_WITHDRAWALS", (2, 3600.0))
    monkeypatch.setattr(api, "GUEST_FEEDBACK_WITHDRAWALS_ALL", (3, 3600.0))
    site = opened(corpus)

    with site.browser() as visitor, site.browser(ANNA) as anna:

        def withdraw(addr: str) -> int:
            return visitor.post(
                "/feedback/withdraw", json={"withdraw_code": "x" * 43}, headers=of(addr)
            ).status_code

        assert [withdraw(HOME) for _ in range(3)] == [404, 404, 429]
        # Per-address refusal did not consume the global withdrawal cap.
        assert withdraw(OFFICE) == 404
        assert withdraw("192.0.2.1") == 429  # now global cap (3) is reached
        # Saving is counted separately, and signed-in accounts keep their own cap.
        assert (
            visitor.post(
                "/feedback", json={**GUEST_FEEDBACK, "withdraw_code": "a" * 43}, headers=of(HOME)
            ).status_code
            == 200
        )
        assert anna.post("/feedback/withdraw", json={"withdraw_code": "x" * 43}).status_code == 404


def test_guest_feedback_counts_are_forgotten_when_their_time_is_up(
    corpus: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """By housekeeping, whether or not anyone saves again: the privacy notice says so."""
    from permitnav import api

    made: list[Limiter] = []
    clock = [0.0]

    def limiter(limit: int, window_s: float) -> Limiter:
        made.append(Limiter(limit, window_s, now=lambda: clock[0]))
        return made[-1]

    monkeypatch.setattr(api, "Limiter", limiter)
    site = opened(corpus)
    with site.browser() as visitor:
        visitor.post(
            "/feedback", json={**GUEST_FEEDBACK, "withdraw_code": "a" * 43}, headers=of(HOME)
        )
        visitor.post("/feedback/withdraw", json={"withdraw_code": "a" * 43}, headers=of(HOME))
        held = [one for one in made if one._events]
        assert len(held) == 4  # per-IP & global for both saves and withdrawals
        site.app.state.housekeeping()
        assert all(one._events for one in held)
        clock[0] = 86400.0
        site.app.state.housekeeping()
        assert not any(one._events for one in held)


def test_guest_feedback_staggered_timestamps_are_pruned_individually(
    corpus: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Requests at t=0 and t=23h must not keep the t=0 timestamp past 24h in housekeeping."""
    from permitnav import api

    made: list[Limiter] = []
    clock = [0.0]

    def limiter(limit: int, window_s: float) -> Limiter:
        made.append(Limiter(limit, window_s, now=lambda: clock[0]))
        return made[-1]

    monkeypatch.setattr(api, "Limiter", limiter)
    site = opened(corpus)
    with site.browser() as visitor:
        assert (
            visitor.post(
                "/feedback", json={**GUEST_FEEDBACK, "withdraw_code": "a" * 43}, headers=of(HOME)
            ).status_code
            == 200
        )
        clock[0] = 23 * 3600.0
        assert (
            visitor.post(
                "/feedback", json={**GUEST_FEEDBACK, "withdraw_code": "b" * 43}, headers=of(HOME)
            ).status_code
            == 200
        )
        held = [one for one in made if one._events]
        assert len(held) == 2  # per-IP and global guest_saves
        assert all([list(v) for v in one._events.values()] == [[0.0, 23 * 3600.0]] for one in held)
        # Just past 24h: the t=0 timestamp is pruned even though the t=23h one is still live.
        clock[0] = 24 * 3600.0 + 1.0
        site.app.state.housekeeping()
        assert all([list(v) for v in one._events.values()] == [[23 * 3600.0]] for one in held)
        # Just past 47h: the t=23h timestamp is pruned too and every bucket is gone.
        clock[0] = 47 * 3600.0 + 1.0
        site.app.state.housekeeping()
        assert not any(one._events for one in held)


class JudgedSlowly(SlowService):
    """Slow enough to be left while writing, with the real counts and live judge."""

    def __init__(self, url: str) -> None:
        super().__init__()
        self._answer = answered(url)
        self.llm = ScriptedLLM(FAITHFUL)
        self.online = Online(database_url=url, judge=Judge(self.llm, "j"), judge_share=1.0)

    def record(self, answer, question, history, trace_id, undelivered=False) -> str | None:
        status = self.online.answered(answer, question, history, trace_id, undelivered)
        # Noted last: the test waits for this, and then for the judge to be done.
        super().record(answer, question, history, trace_id, undelivered)
        return status


def test_an_answer_nobody_received_is_judged_only_if_it_was_stored(corpus: str) -> None:
    """Both leave while the answer is being written. A guest's is gone: counted, and not
    judged. A signed-in person's is in their conversation, to come back to: judged."""
    site = opened(corpus)
    service = JudgedSlowly(corpus)
    site.app = create_app(
        service,
        token=TOKEN,
        auth=site.auth,
        store=site.store,
        guests=site.guests,  # type: ignore[attr-defined]
    )
    signed_in = site.browser(ANNA)
    # Said by hand: the cookies are for https only, and this server is on plain http.
    cookies = "; ".join(f"{c.name}={c.value}" for c in signed_in.cookies.jar)
    body = {"question": QUESTION}
    with served(site.app) as url:
        leave_at("writing", url, body, {"Origin": SITE, **of(HOME)})
        wait_for(lambda: hasattr(service, "recorded"))
        assert service.undelivered == [True] and count(corpus, "message") == 0
        assert site.guests.asked() == 1  # type: ignore[attr-defined]  # still theirs

        leave_at("writing", url, body, {"Origin": SITE, "Cookie": cookies})
        wait_for(lambda: len(service.recorded) == 2)
        assert service.undelivered == [True, False]
        assert count(corpus, "message") == 2  # the question and its answer
        assert service.online.settle(5)
    service.online.close()
    assert len(service.llm.requests) == 1  # the stored one only
    counted = totals(corpus)
    assert counted["judge"] == {"undelivered": 1, "completed": 1}
    assert counted["kind"] == {"answered": 2} and counted["faithful"] == {"yes": 1}
