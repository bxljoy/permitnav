"""How much one person may ask (docs/DESIGN.md, "A limit per person").

The site has one daily spend cap for everybody (permitnav.spend). Without a limit per
person, one account could use that up for all the others. With accounts there is someone
to count against: a number of questions per account and Stockholm day, and a short limit
on how fast they may come.

The day's count is kept in `usage_day` under a key made from the person's email address
with the server's secret, not under the account: deleting an account and signing in again
the same day must not start a new count, and the table holds nothing that says who the
person is. The address and not the sign-in service's id for the person, because deleting an
account removes it at the sign-in service too, and the same person signing in again is
given a new id there (one account per verified address is the service's setting).

A question is counted when it is asked, before any model is called, so questions sent at
once cannot slip past the limit together; it is given back if the service then fails before
or at its model calls. It stays counted when the person leaves while the answer is being
written, and when the model answered and its reply could not be used: the calls were made
for them, and neither leaving nor a question written to break the reply may be a way to
spend the site's budget for nothing.

An access token is nobody in particular and is not counted here: the site's cap is its limit.

Somebody without an account (`Guests`, only where GUEST_DAILY_QUESTIONS is set) is counted
by the internet address they ask from, and all of them together against a number of their
own, so that people nobody knows cannot use up what the accounts share. See docs/DESIGN.md,
"Questions without an account".

How many addresses met one of those two limits is counted per day (`permitnav.stats`,
measure `at_limit`), and how many accounts met theirs (`account_at_limit`): numbers, and no
address or account. See docs/DESIGN.md, "Visitors at a limit" and "Accounts at their limit".
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import ipaddress
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable
from datetime import date, datetime
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import psycopg

from permitnav import db
from permitnav.textless import Misconfigured

if TYPE_CHECKING:
    # Only where a limit is made (below): reading the counts, as `permitnav stats` does,
    # must not need the web framework that module imports.
    from permitnav.auth.routes import Limiter

DAILY_QUESTIONS = 30  # per account and Stockholm day, unless USER_DAILY_QUESTIONS says otherwise
BURST = (6, 60.0)  # questions in so many seconds: faster than a person reads the answers
KEPT_DAYS = 35  # how long a day's count is kept: a little over a month, for looking back
CONNECT_TIMEOUT_S = 3
GUEST_DAILY_TOTAL = 100  # all questions without an account in a day, unless the environment says
GUEST_PREFIX = "guest:"  # what the key of an address's count begins with (an account's never does)
GUESTS = "guests"  # the key all questions without an account are counted under, per day
GUEST_TRIES = (20, 60.0)  # tries from one address in so many seconds, answered or refused
USER_TRIES = (20, 60.0)  # the same for one account
# How an address without an account met a limit (the values of the `at_limit` count); an
# account meets its own in the first two ways (`account_at_limit`).
ASKED_LAST = "asked_last"  # its last question of the day was let through (answered or not)
TURNED_AWAY = "turned_away"  # it had asked as many as it may, asked again and was refused
DAY_FULL = "day_full"  # refused: as many had been asked without an account that day as may be
GUESTS_AT_LIMIT = "at_limit"  # the measure for addresses without an account
ACCOUNTS_AT_LIMIT = "account_at_limit"  # the measure for accounts
MOST_REMEMBERED = 50_000  # keys remembered as counted today, per kind; past that, none added
FAILED_COUNT_SAID_EVERY_S = 60.0  # a count that keeps failing is logged this often, not per try
STOCKHOLM = ZoneInfo("Europe/Stockholm")

log = logging.getLogger(__name__)

DAY = "(now() AT TIME ZONE 'Europe/Stockholm')::date"


def daily_from_environment() -> int | None:
    """Questions per account and day: USER_DAILY_QUESTIONS, 30 when it is not set, None
    (no limit per person) when it is 0. Anything else stops the start: a mistyped limit
    must never mean "no limit"."""
    value = os.environ.get("USER_DAILY_QUESTIONS", "").strip()
    if not value:
        return DAILY_QUESTIONS
    try:
        number = int(value)
    except ValueError:
        number = -1
    if number < 0:
        raise Misconfigured(
            f"USER_DAILY_QUESTIONS must be a whole number, 0 for no limit: {value!r}"
        )
    return number or None


def subject_key(secret: str, email: str) -> str:
    """The key a person's days are counted under: the same for the same address whatever
    account holds it, and nothing that can be turned back into the address."""
    made = hmac.new(secret.encode(), f"usage:{email.strip().lower()}".encode(), hashlib.sha256)
    return made.hexdigest()


class MetALimit:
    """How many askers met a limit on a day (permitnav.stats), each counted once per kind:
    once for its last question, and once for being refused, however often it asks again
    and under the reason it met first. An asker is the key its day is counted under (an
    address's, an account's). Which keys were counted is remembered by this process only:
    nothing is stored for a key, and a restart forgets, so one refused before and after a
    restart is counted twice. A rough number by design: see docs/DESIGN.md, "Visitors at
    a limit", for what it can miss."""

    def __init__(self, measure: str, kinds: tuple[str, ...], whose: str) -> None:
        self._measure = measure
        self._whose = whose  # "addresses", "accounts": for the log
        # The keys already counted today, per kind. In memory only, and of one Stockholm day.
        self._counted: dict[str, set[str]] = {kind: set() for kind in kinds}
        self._counted_on: date | None = None
        self._failed_said = float("-inf")  # when a failed count was last logged (monotonic)
        self._lock = threading.Lock()

    def count(self, conn: psycopg.Connection, key: str, what: str) -> None:
        """Add one to the day's number for `what`, unless this key was counted for it
        today. In a transaction of its own, after the question's: counting never changes
        what the asker is told. A failure is logged (once a minute at most), and the key
        is counted the next time it meets the limit."""
        from permitnav import stats

        with self._lock:
            self._forget_earlier_days()
            mine = self._counted[what]
            if what == ASKED_LAST:
                counted = key in mine
            else:  # refused: once, whichever the reason
                counted = any(
                    key in keys for kind, keys in self._counted.items() if kind != ASKED_LAST
                )
            # Each kind has its own room: a flood of one cannot silence another.
            if counted or len(mine) >= MOST_REMEMBERED:
                return
            mine.add(key)
        try:
            with conn.transaction():
                stats.add(conn, {self._measure: what})
        except Exception as error:  # also a failed commit: the number was not kept
            with self._lock:
                mine.discard(key)
                now = time.monotonic()
                say = now - self._failed_said >= FAILED_COUNT_SAID_EVERY_S
                if say:
                    self._failed_said = now
            if say:
                log.error(
                    "%s at a limit are not being counted: %s", self._whose, type(error).__name__
                )

    def _forget_earlier_days(self) -> None:
        """Holding the lock: drop what was remembered on an earlier day. The day is read
        here, under the lock, and only a later one clears, so a thread that read the
        date before midnight cannot undo what one after it remembered."""
        today = datetime.now(STOCKHOLM).date()
        if self._counted_on is None or today > self._counted_on:
            for keys in self._counted.values():
                keys.clear()
            self._counted_on = today

    def forget(self) -> None:
        """Drop the keys remembered on an earlier day."""
        with self._lock:
            self._forget_earlier_days()


class Quota:
    def __init__(
        self,
        secret: str,
        daily: int = DAILY_QUESTIONS,
        database_url: str | None = None,
        connect: Callable[[], psycopg.Connection] | None = None,
        burst: Limiter | None = None,
    ) -> None:
        from permitnav.auth.routes import Limiter

        if daily < 1:
            raise ValueError("a daily limit is at least one question")
        self.daily = daily
        self._secret = secret
        self._connect = connect or (
            lambda: psycopg.connect(
                database_url or db.database_url(), connect_timeout=CONNECT_TIMEOUT_S
            )
        )
        self._burst = burst or Limiter(*BURST)
        self._tries = Limiter(*USER_TRIES)
        self._swept: object = None  # the Stockholm day old counts were last removed on
        self._met = MetALimit(ACCOUNTS_AT_LIMIT, (ASKED_LAST, TURNED_AWAY), "accounts")

    def _key(self, conn: psycopg.Connection, user_id: uuid.UUID) -> str | None:
        """The key a person's days are counted under; None when the account is gone. Made
        each time from the address the account has now (signing in can change it), as the
        account's export makes it: a key remembered from before would count under an
        address the account no longer has until the service restarts."""
        row = conn.execute("SELECT email FROM app_user WHERE id = %s", (user_id,)).fetchone()
        return None if row is None else subject_key(self._secret, row[0])

    def take(self, user_id: uuid.UUID) -> date | str:
        """Count one question for the person if they may ask it. Returns the Stockholm day
        it was counted on when they may, else why not: "burst" (asking faster than answers
        can be read; not counted against the day) or "day" (today's questions are used up).
        Only a counted question takes a place in the minute: a refusal, or a database that
        cannot be reached, does not make the next answer "too fast". Every try takes a
        place among the tries, a far larger number: an account at its limit that keeps
        asking must not get a database connection each time (as for an address)."""
        who = str(user_id)
        if self._burst.full(who) or self._tries.full(who):
            return "burst"
        self._tries.allow(who)
        counted = None
        with self._connect() as conn:
            with conn.transaction():
                key = self._key(conn, user_id)
                if key is not None:
                    # One statement, so questions sent at once take their turns at the row.
                    counted = conn.execute(
                        "INSERT INTO usage_day AS u (subject_key, questions) VALUES (%s, 1)"
                        " ON CONFLICT (subject_key, day) DO UPDATE SET"
                        " questions = u.questions + 1"
                        " WHERE u.questions < %s RETURNING u.day, u.questions",
                        (key, self.daily),
                    ).fetchone()
            if key is None:
                return "day"  # no such account any more: nothing to ask with
            # That the account met its limit is counted once the question's own counting
            # is settled, and never changes what is returned (MetALimit).
            if counted is None:
                self._met.count(conn, key, TURNED_AWAY)
                return "day"
            if counted[1] >= self.daily:
                self._met.count(conn, key, ASKED_LAST)
        self._burst.allow(who)
        day: date = counted[0]
        if day != self._swept:  # the first question of a new day: old counts go
            with contextlib.suppress(Exception):  # tried again with the next question
                self.sweep()
        return day

    def give_back(self, user_id: uuid.UUID, day: date) -> None:
        """A question counted on `day` got no answer through no doing of the person's:
        uncount it, on that day (the failure may come after midnight)."""
        with self._connect() as conn, conn.transaction():
            key = self._key(conn, user_id)
            if key is not None:
                conn.execute(
                    "UPDATE usage_day SET questions = questions - 1 WHERE subject_key = %s"
                    " AND day = %s AND questions > 0",
                    (key, day),
                )

    def sweep(self) -> int:
        """Remove the counts of days more than KEPT_DAYS ago; returns how many rows went.
        Run when the service starts and with the first question of each day."""
        with self._connect() as conn, conn.transaction():
            today = conn.execute(f"SELECT {DAY}").fetchone()  # noqa: S608 - a constant
            gone = sweep(conn)
        self._swept = today[0] if today else None  # only once it is done
        return gone

    def forget(self) -> None:
        """Drop the keys of the accounts counted at their limit on an earlier day. Run
        every ten minutes by the service, so that they are gone soon after midnight also
        when nobody asks."""
        self._met.forget()

    def used(self, user_id: uuid.UUID) -> int:
        """How many questions the person has asked today."""
        with self._connect() as conn, conn.transaction():
            key = self._key(conn, user_id)
            if key is None:
                return 0
            row = conn.execute(
                f"SELECT questions FROM usage_day WHERE subject_key = %s AND day = {DAY}",  # noqa: S608
                (key,),
            ).fetchone()
        return row[0] if row else 0


def guests_by_day(conn: psycopg.Connection, days: int) -> list[tuple[date, int]]:
    """How many questions were asked without an account on each of the last `days` Stockholm
    days (today included), oldest first; a day without any is left out. Read from the row
    all such questions share (GUESTS), never from an address's own: a number a day, kept
    KEPT_DAYS days, so a longer look back finds only that much."""
    rows = conn.execute(
        f"SELECT day, questions FROM usage_day WHERE subject_key = %s AND day > {DAY} - %s"  # noqa: S608
        " AND questions > 0 ORDER BY day",
        (GUESTS, days),
    ).fetchall()
    return [(row[0], row[1]) for row in rows]


def sweep(conn: psycopg.Connection) -> int:
    """Remove old counts whether or not anybody is limited now: what was counted while a
    limit was on must not stay because the limit was switched off. A count kept for an
    internet address goes as soon as its day is over: it has no use after it."""
    old = conn.execute(f"DELETE FROM usage_day WHERE day < {DAY} - %s", (KEPT_DAYS,)).rowcount  # noqa: S608
    guests = conn.execute(
        f"DELETE FROM usage_day WHERE day < {DAY} AND left(subject_key, %s) = %s",  # noqa: S608
        (len(GUEST_PREFIX), GUEST_PREFIX),
    ).rowcount
    return old + guests


def from_environment(secret: str) -> Quota | None:
    daily = daily_from_environment()
    return Quota(secret, daily) if daily is not None else None


# --- without an account ---------------------------------------------------------------


def network(address: str) -> str:
    """What one asker without an account is counted as: an IPv4 address, or the /64 an IPv6
    address is in (a household or a phone is given a whole /64, and may use any address in
    it). Anything that is not an address is one asker, whoever sends it."""
    try:
        ip = ipaddress.ip_address(address.strip())
    except ValueError:
        return "unknown"
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network((ip, 64), strict=False).network_address) + "/64"
    return str(ip)


def guest_key(secret: str, address: str) -> str:
    """The key an address's day is counted under: made with the server's secret, so the
    table holds no address, and the same for every address of one IPv6 /64."""
    made = hmac.new(secret.encode(), f"guest:{network(address)}".encode(), hashlib.sha256)
    return GUEST_PREFIX + made.hexdigest()


class Guests:
    """Questions asked without an account: `daily` per internet address and Stockholm day,
    and `total` for all such questions together in a day. An address is not a person (an
    office, a university or a mobile network shares one), so the limit is low and the way
    past it is an account; and an address can be changed, so the total is the limit that
    holds: what is asked without an account never costs more than `total` questions a day."""

    def __init__(
        self,
        secret: str,
        daily: int,
        total: int = GUEST_DAILY_TOTAL,
        database_url: str | None = None,
        connect: Callable[[], psycopg.Connection] | None = None,
        burst: Limiter | None = None,
    ) -> None:
        from permitnav.auth.routes import Limiter

        if daily < 1 or total < 1:
            raise ValueError("a daily limit is at least one question")
        self.daily, self.total = daily, total
        self._secret = secret
        self._connect = connect or (
            lambda: psycopg.connect(
                database_url or db.database_url(), connect_timeout=CONNECT_TIMEOUT_S
            )
        )
        self._burst = burst or Limiter(*BURST)
        self._tries = Limiter(*GUEST_TRIES)
        self._met = MetALimit(GUESTS_AT_LIMIT, (ASKED_LAST, TURNED_AWAY, DAY_FULL), "addresses")

    def take(self, address: str) -> tuple[date, int] | str:
        """Count one question for the address if it may be asked. Returns the Stockholm day
        it was counted on and how many the address has left today, else why not: "burst"
        (too fast), "day" (the address's questions for today are used up) or "full" (as
        many were asked without an account today as may be). Counted for the address and
        for all together, or for neither."""
        who = network(address)
        # Every try is counted here, in memory, also one that is then refused: an address
        # at its limit that keeps asking must not get a database connection each time.
        # Looked at and then counted, as the other limit is: when the limiter holds as
        # many addresses as it can, a new one is let through and not turned away.
        if self._burst.full(who) or self._tries.full(who):
            return "burst"
        self._tries.allow(who)
        key = guest_key(self._secret, address)
        count = (
            "INSERT INTO usage_day AS u (subject_key, questions) VALUES (%s, 1)"
            " ON CONFLICT (subject_key, day) DO UPDATE SET questions = u.questions + 1"
            " WHERE u.questions < %s RETURNING u.day, u.questions"
        )
        refused = None
        with self._connect() as conn:
            with conn.transaction():
                # The address first, always, then the row all share: one order, so two
                # questions at once wait for each other and never for each other's row.
                mine = conn.execute(count, (key, self.daily)).fetchone()
                if mine is None:
                    refused = "day"
                elif conn.execute(count, (GUESTS, self.total)).fetchone() is None:
                    refused = "full"
                    raise psycopg.Rollback  # the address's count is not kept either
            # What happened at a limit is counted once the question's own counting is
            # settled (committed, or rolled back), and never changes what is returned.
            if refused is not None or mine is None:  # (no row counted is "day", above)
                self._met.count(conn, key, DAY_FULL if refused == "full" else TURNED_AWAY)
                return refused or "day"
            left = self.daily - mine[1]
            if left == 0:
                self._met.count(conn, key, ASKED_LAST)
        self._burst.allow(who)
        day: date = mine[0]
        return day, left

    def forget(self) -> None:
        """Drop the keys remembered on an earlier day. Run every ten minutes by the
        service, so that they are gone soon after midnight also when nobody asks."""
        self._met.forget()

    def give_back(self, address: str, day: date) -> None:
        """A question counted on `day` got no answer through no doing of the asker's:
        uncount it, for the address and for all together."""
        key = guest_key(self._secret, address)
        with self._connect() as conn, conn.transaction():
            for which in (key, GUESTS):
                conn.execute(
                    "UPDATE usage_day SET questions = questions - 1 WHERE subject_key = %s"
                    " AND day = %s AND questions > 0",
                    (which, day),
                )

    def asked(self) -> int:
        """How many questions were asked without an account today."""
        with self._connect() as conn, conn.transaction():
            row = conn.execute(
                f"SELECT questions FROM usage_day WHERE subject_key = %s AND day = {DAY}",  # noqa: S608
                (GUESTS,),
            ).fetchone()
        return row[0] if row else 0


def _whole(name: str, default: int | None) -> int | None:
    """A limit from the environment: `default` when it is not set. Anything but a whole
    number from 0 stops the start: a mistyped limit must never mean "no limit"."""
    value = os.environ.get(name, "").strip()
    if not value:
        return default
    try:
        number = int(value)
    except ValueError:
        number = -1
    if number < 0:
        raise Misconfigured(f"{name} must be a whole number: {value!r}")
    return number


def guests_from_environment(secret: str) -> Guests | None:
    """Whether questions may be asked without an account, and how many: GUEST_DAILY_QUESTIONS
    per address and day (not set, or 0: none, an account is needed) and GUEST_DAILY_TOTAL
    for all of them together (100 when not set). A total of 0 beside a limit per address
    stops the start: it would say "open" on the page and answer nobody."""
    daily = _whole("GUEST_DAILY_QUESTIONS", None)
    if not daily:
        return None
    total = _whole("GUEST_DAILY_TOTAL", GUEST_DAILY_TOTAL)
    if not total:
        raise Misconfigured("GUEST_DAILY_TOTAL must be at least 1 beside GUEST_DAILY_QUESTIONS")
    return Guests(secret, daily, total)


def guests_wanted() -> bool:
    """Whether the environment asks for questions without an account at all."""
    return bool(_whole("GUEST_DAILY_QUESTIONS", None))
