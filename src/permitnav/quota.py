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
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import os
import threading
import uuid
from collections.abc import Callable
from datetime import date

import psycopg

from permitnav import db
from permitnav.auth.routes import Limiter

DAILY_QUESTIONS = 30  # per account and Stockholm day, unless USER_DAILY_QUESTIONS says otherwise
BURST = (6, 60.0)  # questions in so many seconds: faster than a person reads the answers
KEPT_DAYS = 35  # how long a day's count is kept: a little over a month, for looking back
CONNECT_TIMEOUT_S = 3
MOST_KEYS = 10_000  # accounts whose key is remembered by this process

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
        raise RuntimeError(
            f"USER_DAILY_QUESTIONS must be a whole number, 0 for no limit: {value!r}"
        )
    return number or None


def subject_key(secret: str, email: str) -> str:
    """The key a person's days are counted under: the same for the same address whatever
    account holds it, and nothing that can be turned back into the address."""
    made = hmac.new(secret.encode(), f"usage:{email.strip().lower()}".encode(), hashlib.sha256)
    return made.hexdigest()


class Quota:
    def __init__(
        self,
        secret: str,
        daily: int = DAILY_QUESTIONS,
        database_url: str | None = None,
        connect: Callable[[], psycopg.Connection] | None = None,
        burst: Limiter | None = None,
    ) -> None:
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
        self._keys: dict[uuid.UUID, str] = {}
        self._lock = threading.Lock()
        self._swept: object = None  # the Stockholm day old counts were last removed on

    def _key(self, conn: psycopg.Connection, user_id: uuid.UUID) -> str | None:
        """The key a person's days are counted under; None when the account is gone."""
        with self._lock:
            known = self._keys.get(user_id)
        if known is not None:
            return known
        row = conn.execute("SELECT email FROM app_user WHERE id = %s", (user_id,)).fetchone()
        if row is None:
            return None
        key = subject_key(self._secret, row[0])
        with self._lock:
            if len(self._keys) >= MOST_KEYS:
                self._keys.clear()
            self._keys[user_id] = key
        return key

    def take(self, user_id: uuid.UUID) -> date | str:
        """Count one question for the person if they may ask it. Returns the Stockholm day
        it was counted on when they may, else why not: "burst" (asking faster than answers
        can be read; not counted against the day) or "day" (today's questions are used up).
        Only a counted question takes a place in the minute: a refusal, or a database that
        cannot be reached, does not make the next answer "too fast"."""
        who = str(user_id)
        if self._burst.full(who):
            return "burst"
        with self._connect() as conn, conn.transaction():
            key = self._key(conn, user_id)
            if key is None:
                return "day"  # no such account any more: nothing to ask with
            # One statement, so questions sent at once take their turns at the row.
            counted = conn.execute(
                "INSERT INTO usage_day AS u (subject_key, questions) VALUES (%s, 1)"
                " ON CONFLICT (subject_key, day) DO UPDATE SET questions = u.questions + 1"
                " WHERE u.questions < %s RETURNING u.day",
                (key, self.daily),
            ).fetchone()
        if counted is None:
            return "day"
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


def sweep(conn: psycopg.Connection) -> int:
    """Remove old counts whether or not anybody is limited now: what was counted while a
    limit was on must not stay because the limit was switched off."""
    return conn.execute(f"DELETE FROM usage_day WHERE day < {DAY} - %s", (KEPT_DAYS,)).rowcount  # noqa: S608


def from_environment(secret: str) -> Quota | None:
    daily = daily_from_environment()
    return Quota(secret, daily) if daily is not None else None
