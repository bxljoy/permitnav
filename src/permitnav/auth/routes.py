"""The sign-in endpoints, and what the rest of the API asks them: whose request is this?

Added to the app only when accounts are switched on (AUTH_ENABLED). Three cookies, all with
the `__Host-` prefix (sent to this host only, over HTTPS only, for the whole site) and
unreadable by scripts:

- the session, once signed in (SameSite=Lax: sent when the person follows a link to the
  site, not on another site's own requests);
- the address a link was sent to, for fifteen minutes, so that the browser that asked for
  a link is the one that completes it without typing the address again;
- the state of a round trip to Google, for ten minutes.

A request that changes something and is authorised by a cookie must come from our own
pages (`same_origin`): a cookie is sent by the browser whoever wrote the page that asked.
That includes completing a sign-in, or another site could sign a person into an account
of its own choosing.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Annotated, Any

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel, StringConstraints

from permitnav import site
from permitnav.auth import sealed
from permitnav.auth.identity import NOT_ADMITTED, UNREACHABLE, IdentityError, IdentityPlatform
from permitnav.auth.sessions import Accounts, NotAllowed, User
from permitnav.textless import Misconfigured

log = logging.getLogger(__name__)

SESSION = "__Host-pn_session"
PENDING = "__Host-pn_pending"
STATE = "__Host-pn_state"
SESSION_MAX_AGE = 30 * 24 * 3600  # the cookie's; the database decides when a session ends
PENDING_TTL = 15 * 60
STATE_TTL = 10 * 60
CLOSED = "registration is not open yet"
# While the service is making sure it holds nothing that was deleted (permitnav.ledger).
PAUSED = (
    "Signed-in use is paused while the service checks its record of deletions. Try again later."
)
# Something, an @, and a domain with a dot in it that is neither its first nor its last
# character. Written so that only one dot can be that dot (the first after the domain's
# first character): with more to choose from, a domain of many dots is tried at each.
EMAIL = re.compile(r"[^@\s]+@[^@\s][^@\s.]*\.[^@\s]+")

Email = Annotated[str, StringConstraints(min_length=3, max_length=254, strip_whitespace=True)]
Code = Annotated[str, StringConstraints(min_length=8, max_length=2048, strip_whitespace=True)]


class Limiter:
    """At most `limit` events per key in `window_s` seconds, in this process's memory (the
    service is one process). Keys are hashed: no address is kept. `full` asks without
    counting, so a limit can be looked at before it is known whether the event will
    happen. The number of keys is bounded: past `MOST_KEYS` nothing new is let in until
    old ones have aged out, so a flood of made-up keys cannot grow the memory."""

    MOST_KEYS: int = 20_000

    def __init__(
        self, limit: int, window_s: float, now: Callable[[], float] = time.monotonic
    ) -> None:
        self._limit, self._window, self._now = limit, window_s, now
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._swept = now()

    def _recent(self, key: str, now: float) -> deque[float] | None:
        events = self._events.get(key)
        while events and events[0] <= now - self._window:
            events.popleft()
        return events

    def _forget(self, now: float) -> None:
        self._swept = now
        cutoff = now - self._window
        stale: list[str] = []
        for key, events in self._events.items():
            while events and events[0] <= cutoff:
                events.popleft()
            if not events:
                stale.append(key)
        for key in stale:
            del self._events[key]

    def forget(self) -> None:
        """Drop expired timestamps and any keys with nothing recent now, not at some later
        event: for a limit that people are told is forgotten after its time."""
        with self._lock:
            self._forget(self._now())

    def full(self, key: str) -> bool:
        key = hashlib.sha256(key.encode()).hexdigest()
        with self._lock:
            events = self._recent(key, self._now())
            return events is not None and len(events) >= self._limit

    def allow(self, key: str) -> bool:
        """Count one event for the key if it is within the limit."""
        key = hashlib.sha256(key.encode()).hexdigest()
        now = self._now()
        with self._lock:
            if now - self._swept >= self._window or len(self._events) >= self.MOST_KEYS:
                self._forget(now)  # occasionally, not per call
            events = self._recent(key, now)
            if events is None:
                if len(self._events) >= self.MOST_KEYS:
                    return False
                events = self._events[key] = deque()
            if len(events) >= self._limit:
                return False
            events.append(now)
            return True


@dataclass
class Auth:
    identity: IdentityPlatform
    accounts: Accounts
    secret: str  # signs the two short-lived cookies
    # A link costs an email and counts against the provider's daily quota.
    # Per client first (so a flood from one place stops there), then per address, then all
    # links actually sent, which made-up addresses do not use up.
    per_client: Limiter = field(default_factory=lambda: Limiter(20, 3600))
    per_address: Limiter = field(default_factory=lambda: Limiter(3, 3600))
    sent: Limiter = field(default_factory=lambda: Limiter(200, 3600))
    # True while nobody's account may be served: after a start, until the list of deletions
    # kept outside the database has been applied (what a restore brought back must be gone
    # before anyone can see it). Set by the app; never true where there is no such list.
    paused: Callable[[], bool] = lambda: False

    def __post_init__(self) -> None:
        if len(self.secret) < sealed.MIN_SECRET_CHARS:
            raise Misconfigured(
                f"AUTH_SECRET must be at least {sealed.MIN_SECRET_CHARS} characters"
            )

    @property
    def origin(self) -> str:
        return self.identity.public_url

    def user(self, request: Request) -> User | None:
        """Whose session the request carries, if any."""
        if self.paused():
            raise HTTPException(status_code=503, detail=PAUSED)
        try:
            return self.accounts.user_for(request.cookies.get(SESSION))
        except Exception as error:  # the database away: said plainly, logged by type only
            log.error("session not looked up: %s", type(error).__name__)
            raise HTTPException(status_code=503, detail="try again in a moment") from None

    def same_origin(self, request: Request) -> None:
        """Refuse a request that did not come from our own pages. A browser states where a
        POST comes from (`Origin`); a request that says nothing is not a browser's."""
        if request.headers.get("origin") != self.origin:
            raise HTTPException(status_code=403, detail="not from this site")


def enabled() -> bool:
    value = os.environ.get("AUTH_ENABLED", "").strip().lower()
    if value in ("", "0", "false"):
        return False
    if value in ("1", "true"):
        return True
    raise Misconfigured(f"AUTH_ENABLED must be 1, true, 0 or false: {value!r}")


def from_environment() -> Auth | None:
    """Accounts as the environment sets them up, or None when they are switched off. A
    half-configured setup stops the start: it must never mean "anyone may sign in"."""
    if not enabled():
        return None

    def need(name: str) -> str:
        value = os.environ.get(name, "").strip()
        if not value:
            raise Misconfigured(f"AUTH_ENABLED is set and {name} is not")
        return value

    identity = IdentityPlatform(
        project_id=need("IDENTITY_PROJECT_ID"),
        api_key=need("IDENTITY_API_KEY"),
        public_url=need("AUTH_PUBLIC_URL"),
        google_client_id=os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip(),
        google_client_secret=os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "").strip(),
    )
    accounts = Accounts(
        registration=os.environ.get("AUTH_REGISTRATION", "").strip().lower() or "closed",
        allowed=frozenset(os.environ.get("AUTH_ALLOWED_EMAILS", "").split(",")),
    )
    return Auth(identity, accounts, need("AUTH_SECRET"))


class StartIn(BaseModel):
    email: Email


class FinishIn(BaseModel):
    code: Code
    email: Email | None = None  # only when the link is opened in another browser


def _set(response: Response, name: str, value: str, max_age: int) -> None:
    response.set_cookie(
        name, value, max_age=max_age, path="/", secure=True, httponly=True, samesite="lax"
    )


def clear_cookie(response: Response, name: str) -> None:
    response.delete_cookie(name, path="/", secure=True, httponly=True, samesite="lax")


# The addresses that carry a one-time code in their query: the link in the email, and
# Google's way back. Kept out of the access logs (and of Caddy's: deploy/Caddyfile).
CODE_PATHS = ("/auth/email/finish", "/auth/google/callback")


class _NoCodeLines(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args  # uvicorn.access: (client, method, path, http version, status)
        if isinstance(args, tuple) and len(args) >= 3:
            return str(args[2]).split("?")[0] not in CODE_PATHS
        return True


def quiet_access_log() -> None:
    access = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _NoCodeLines) for f in access.filters):
        access.addFilter(_NoCodeLines())


def _client(request: Request) -> str:
    """Who is asking, for a limit: the address the proxy saw (the last it added to
    X-Forwarded-For), else the connection's. Not for anything that must be true."""
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[-1].strip()
    return forwarded or (request.client.host if request.client else "unknown")


def operator() -> dict[str, str]:
    """Who runs this site and how to reach them, for the privacy notice (OPERATOR_NAME,
    OPERATOR_CONTACT: an email address or an https address; OPERATOR_POLICY: the https
    address of their own general privacy policy, if they have one). They are the operator's
    to state and are public once set; unset, the notice says the first two are missing."""
    said = {
        "name": os.environ.get("OPERATOR_NAME", "").strip(),
        "contact": os.environ.get("OPERATOR_CONTACT", "").strip(),
        "policy": os.environ.get("OPERATOR_POLICY", "").strip(),
    }
    return {key: value for key, value in said.items() if value}


def add_routes(
    app: FastAPI,
    auth: Auth | None,
    index: str | None = None,
    conversations: bool = False,
    ledger: bool = False,
    tokens: Callable[[], bool] = lambda: False,
    maintainer_token: Callable[[], bool] = lambda: False,
    daily_questions: int | None = None,
    guest_questions: int | None = None,
    mcp: bool = False,
) -> None:
    """`/auth/config` always (the page asks it what to show); the rest only with accounts.
    `conversations`: a signed-in person's conversations are kept on the server, which the
    page must know before it shows or keeps one. `tokens`: whether a request may also come
    in with an access token beside accounts (asked at each request: the tokens are read
    when the service starts), which the notice must know before it speaks of tokens.
    `daily_questions`: the questions one account may ask in a Stockholm day, as the quota
    the service enforces counts them (None: no such limit), for the page to say.
    `guest_questions`: the questions one internet address may ask in a day without an
    account (None: an account is needed), which the page must know before it lets a
    visitor ask. `mcp`: assistants may use PermitNav over MCP (/mcp), signed in as the
    person, which the notice must know before it speaks of them."""

    @app.get("/auth/config")
    def config() -> dict[str, Any]:
        said = operator()
        about = {"operator": said} if said else {}
        if auth is None:
            return {"enabled": False, **about}
        return {
            "enabled": True,
            "google": auth.identity.google,
            "registration": auth.accounts.registration,
            "conversations": conversations,
            # Said only where it is so: deletions are also listed outside the database
            # and applied again after a restore (the notice words its backups by this).
            **({"deletions_replayed": True} if ledger else {}),
            # Said only where it is so: a token is a way in beside accounts.
            **({"tokens": True} if tokens() else {}),
            # And whether the maintainer's own token is one: its questions are recorded in full.
            **({"maintainer_token": True} if maintainer_token() else {}),
            # Said only where there is one: the limit the quota enforces, not a copy of it.
            **({"daily_questions": daily_questions} if daily_questions else {}),
            # Said only where it is so: a visitor may ask this many a day without signing in.
            **({"guest_questions": guest_questions} if guest_questions else {}),
            # Said only where it is so: an assistant may use PermitNav, signed in as you.
            **({"mcp": True} if mcp else {}),
            **about,
        }

    if auth is None:
        return
    quiet_access_log()

    def signed_in(response: Response, user_session: str) -> None:
        _set(response, SESSION, user_session, SESSION_MAX_AGE)
        clear_cookie(response, PENDING)
        clear_cookie(response, STATE)

    def send_link(email: str) -> None:
        """After the answer has gone out: whether a link is sent, and how long that takes,
        must not show in the answer."""
        try:
            # Closed registration: no email to an address that could not sign in anyway.
            if not (auth.accounts.may_register(email) or auth.accounts.known(email)):
                return
            if not auth.sent.allow("all"):
                log.error("sign-in link not sent: the hourly limit of links is reached")
                return
            auth.identity.send_email_link(email)
        except IdentityError as error:
            log.error("sign-in link not sent: %s", error.reason)
        except Exception as error:
            log.error("sign-in link not sent: %s", type(error).__name__)

    @app.post("/auth/email/start")
    def email_start(
        given: StartIn, request: Request, response: Response, later: BackgroundTasks
    ) -> dict[str, bool]:
        """Ask for a sign-in link. The answer, and the time it takes, are the same whether
        or not the address has an account, may register, or the provider can be reached:
        they say nothing about anyone. The link is sent after the answer."""
        auth.same_origin(request)
        email = given.email.lower()
        if not EMAIL.fullmatch(email):
            raise HTTPException(status_code=422, detail="that is not an email address")
        too_many = HTTPException(status_code=429, detail="too many links asked for; try later")
        if not auth.per_client.allow(_client(request)):
            raise too_many
        if auth.sent.full("all") or not auth.per_address.allow(email):
            raise too_many
        later.add_task(send_link, email)
        kept = sealed.seal(auth.secret, PENDING, {"email": email}, PENDING_TTL)
        _set(response, PENDING, kept, PENDING_TTL)
        return {"sent": True}

    @app.post("/auth/email/finish")
    def email_finish(given: FinishIn, request: Request, response: Response) -> dict[str, bool]:
        """Complete a sign-in with the code from the link. The address comes from the
        browser that asked for the link; opened elsewhere, the person types it again (a
        link alone must not sign in whoever happens to hold it)."""
        auth.same_origin(request)
        # An address typed now wins: the cookie is of the last link asked for in this
        # browser, which need not be the one that was opened.
        pending = sealed.unseal(auth.secret, PENDING, request.cookies.get(PENDING))
        email = (given.email or "").lower() or (pending or {}).get("email")
        if not email:
            raise HTTPException(status_code=400, detail="which email address was the link sent to?")
        return _finish(response, lambda: auth.identity.finish_email_link(email, given.code))

    def _finish(response: Response, identify: Callable[[], Any]) -> dict[str, bool]:
        if auth.paused():
            # No account is made, found or signed in to while none may be served.
            raise HTTPException(status_code=503, detail=PAUSED)
        try:
            _, user_session = auth.accounts.sign_in(identify())
        except IdentityError as error:
            status = {UNREACHABLE: 503, NOT_ADMITTED: 403}.get(error.reason, 400)
            raise HTTPException(status_code=status, detail=error.reason) from None
        except NotAllowed:
            raise HTTPException(status_code=403, detail=CLOSED) from None
        except Exception as error:
            log.error("sign-in failed: %s", type(error).__name__)
            raise HTTPException(status_code=500, detail="the sign-in failed") from None
        signed_in(response, user_session)
        return {"signed_in": True}

    if auth.identity.google:

        @app.get("/auth/google/start")
        def google_start() -> RedirectResponse:
            state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
            challenge = (
                base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
                .rstrip(b"=")
                .decode()
            )
            response = RedirectResponse(
                auth.identity.google_authorize_url(state, nonce, challenge), status_code=302
            )
            round_trip = {"state": state, "verifier": verifier, "nonce": nonce}
            kept = sealed.seal(auth.secret, STATE, round_trip, STATE_TTL)
            _set(response, STATE, kept, STATE_TTL)
            return response

        @app.get("/auth/google/callback")
        def google_callback(request: Request, code: str = "", state: str = "") -> RedirectResponse:
            """Back from Google. The outcome goes to the page as one fixed word."""

            def back(outcome: str) -> RedirectResponse:
                response = RedirectResponse(f"/?signin={outcome}", status_code=303)
                clear_cookie(response, STATE)
                return response

            kept = sealed.unseal(auth.secret, STATE, request.cookies.get(STATE))
            # The round trip must be the one this browser started.
            same = kept and hmac.compare_digest(str(kept.get("state")).encode(), state.encode())
            if not kept or not same or not code:
                return back("refused")
            response = back("ok")

            def admit(email: str) -> bool:  # before the provider makes an account of them
                return auth.accounts.may_register(email) or auth.accounts.known(email)

            try:
                _finish(
                    response,
                    lambda: auth.identity.finish_google(
                        code, str(kept["verifier"]), str(kept.get("nonce") or ""), admit
                    ),
                )
            except HTTPException as error:
                return back({403: "closed", 503: "unavailable"}.get(error.status_code, "refused"))
            return response

    @app.post("/auth/logout")
    def logout(request: Request, response: Response) -> dict[str, bool]:
        auth.same_origin(request)
        auth.accounts.sign_out(request.cookies.get(SESSION))
        clear_cookie(response, SESSION)
        return {"signed_out": True}

    @app.post("/auth/logout-all")
    def logout_all(request: Request, response: Response) -> dict[str, bool]:
        auth.same_origin(request)
        user = auth.user(request)
        if user is None:
            raise HTTPException(status_code=401, detail="not signed in")
        auth.accounts.sign_out_everywhere(user.id)
        clear_cookie(response, SESSION)
        return {"signed_out": True}

    @app.get("/me")
    def me(request: Request) -> dict[str, Any]:
        user = auth.user(request)
        if user is None:
            raise HTTPException(status_code=401, detail="not signed in")
        return {"email": user.email, "role": user.role, "recorded": user.maintainer}

    if index:

        @app.get("/auth/email/finish", include_in_schema=False)
        def email_link_page() -> HTMLResponse:
            # The link in the email opens the page, which asks the person to confirm: a GET
            # must not sign anyone in (mail scanners follow links, and would use the code up).
            # The address of this page holds the code: it must not travel on in a Referer.
            headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
            with open(index, encoding="utf-8") as built_page:  # not to be listed anywhere
                said = site.page(built_page.read(), "/auth/email/finish", None)
            return HTMLResponse(said, headers=headers)
