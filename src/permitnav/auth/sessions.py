"""Accounts and sessions in PostgreSQL (migration 012).

An account is a person as the identity provider vouches for them: (issuer, subject). A
session is a random value the browser holds in a cookie; the database holds its SHA-256
only, so a copy of the table lets nobody in. A session ends after a week without use and
after thirty days whatever its use, on sign-out, and when the account goes.

While registration is closed, a new account is made only for an address on the allowed
list; a person who already has an account signs in as before.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import psycopg

from permitnav import account, db
from permitnav.auth.identity import Identity
from permitnav.textless import Misconfigured

IDLE = timedelta(days=7)
LONGEST = timedelta(days=30)
TOUCH_EVERY = timedelta(minutes=5)  # a session's "last used" is written at most this often
ROLES = ("user", "maintainer")
REGISTRATION = ("closed", "open")


class NotAllowed(Exception):
    """Registration is closed and this address is not on the list."""


@dataclass(frozen=True)
class User:
    id: uuid.UUID
    email: str
    role: str
    is_test: bool

    @property
    def maintainer(self) -> bool:
        return self.role == "maintainer"


def _hash(session: str) -> str:
    return hashlib.sha256(session.encode()).hexdigest()


class Accounts:
    def __init__(
        self,
        database_url: str | None = None,
        registration: str = "closed",
        allowed: frozenset[str] = frozenset(),
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        connect: Callable[[], psycopg.Connection] | None = None,
    ) -> None:
        if registration not in REGISTRATION:
            raise Misconfigured(f"AUTH_REGISTRATION must be closed or open: {registration!r}")
        self.registration = registration
        self._allowed = frozenset(a.strip().lower() for a in allowed if a.strip())
        self._now = now
        self._connect = connect or (lambda: db.connect(database_url))

    @property
    def connect(self) -> Callable[[], psycopg.Connection]:
        """A connection to the database the accounts are in (for what else is kept there
        about a person: permitnav.account)."""
        return self._connect

    def may_register(self, email: str) -> bool:
        return self.registration == "open" or email.strip().lower() in self._allowed

    def known(self, email: str) -> bool:
        """Whether an account has this address (to decide if a link is worth sending)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM app_user WHERE email = %s LIMIT 1", (email.strip().lower(),)
            ).fetchone()
        return row is not None

    def sign_in(self, identity: Identity) -> tuple[User, str]:
        """The account for a verified identity (made now, if it may be) and a new session.
        Returns the user and the session value for the cookie, which is stored nowhere."""
        now = self._now()
        session = secrets.token_urlsafe(32)
        with self._connect() as conn, conn.transaction():
            # Ended sessions go, but none that something else is holding (an account
            # being deleted holds its own): signing in never waits for that.
            conn.execute(
                "DELETE FROM user_session WHERE id_hash IN (SELECT id_hash FROM user_session"
                " WHERE expires_at <= %s FOR UPDATE SKIP LOCKED)",
                (now,),
            )
            row = conn.execute(
                "UPDATE app_user SET email = %s, last_seen_at = %s"
                " WHERE issuer = %s AND subject = %s RETURNING id, email, role, is_test",
                (identity.email, now, identity.issuer, identity.subject),
            ).fetchone()
            if row is None:
                # The same address under another id at the same sign-in service: its
                # account there was removed (a deletion that did not finish here, or one
                # made at the service itself), and this is a new one. What the old one
                # held is deleted, never handed on: an address can change hands.
                for (left,) in conn.execute(
                    "SELECT id FROM app_user WHERE issuer = %s AND email = %s AND subject <> %s",
                    (identity.issuer, identity.email, identity.subject),
                ).fetchall():
                    account.remove(conn, left)
                if not self.may_register(identity.email):
                    raise NotAllowed
                row = conn.execute(
                    "INSERT INTO app_user (issuer, subject, email, last_seen_at)"
                    " VALUES (%s, %s, %s, %s) RETURNING id, email, role, is_test",
                    (identity.issuer, identity.subject, identity.email, now),
                ).fetchone()
            assert row is not None
            conn.execute(
                "INSERT INTO user_session (id_hash, user_id, created_at, last_used_at, expires_at)"
                " VALUES (%s, %s, %s, %s, %s)",
                (_hash(session), row[0], now, now, now + IDLE),
            )
        return User(*row), session

    def user_for(self, session: str | None) -> User | None:
        """Whose session this is; None when there is none, or it has ended."""
        if not session:
            return None
        return self.user_for_hash(_hash(session))

    def user_for_hash(self, id_hash: str) -> User | None:
        """The same, by the session's stored hash: what an assistant's token names
        (permitnav.mcp_oauth), so that the token is no use as a cookie and ends with the
        session (signing out, signing out everywhere, deleting the account)."""
        now = self._now()
        with self._connect() as conn, conn.transaction():
            row = conn.execute(
                "SELECT u.id, u.email, u.role, u.is_test, s.created_at, s.last_used_at"
                " FROM user_session s JOIN app_user u ON u.id = s.user_id"
                " WHERE s.id_hash = %s AND s.expires_at > %s",
                (id_hash, now),
            ).fetchone()
            if row is None:
                return None
            created, last_used = row[4], row[5]
            if now - last_used >= TOUCH_EVERY:  # used: a week more, never past thirty days
                conn.execute(
                    "UPDATE user_session SET last_used_at = %s, expires_at = %s WHERE id_hash = %s",
                    (now, min(created + LONGEST, now + IDLE), id_hash),
                )
        return User(*row[:4])

    def sign_out(self, session: str | None) -> None:
        if not session:
            return
        with self._connect() as conn, conn.transaction():
            conn.execute("DELETE FROM user_session WHERE id_hash = %s", (_hash(session),))

    def sign_out_everywhere(self, user_id: uuid.UUID) -> int:
        with self._connect() as conn, conn.transaction():
            return conn.execute("DELETE FROM user_session WHERE user_id = %s", (user_id,)).rowcount

    def set_role(self, email: str, role: str) -> int:
        """Give every account with this address a role; returns how many there were. Its
        sessions end, so the change takes effect at the next sign-in and not before."""
        if role not in ROLES:
            raise ValueError(f"a role is one of {', '.join(ROLES)}")
        with self._connect() as conn, conn.transaction():
            ids = [
                row[0]
                for row in conn.execute(
                    "UPDATE app_user SET role = %s WHERE email = %s RETURNING id",
                    (role, email.strip().lower()),
                ).fetchall()
            ]
            if ids:
                conn.execute("DELETE FROM user_session WHERE user_id = ANY(%s)", (ids,))
        return len(ids)
