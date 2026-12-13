"""HTTP API (phase 3): `POST /ask` and `GET /health`.

Run with `uvicorn permitnav.api:app` (the `api` extra). Every request except `/health`
needs a way in. With accounts on (AUTH_ENABLED), that is a signed-in session; API_TOKEN is
then not needed, and where it is not set no other way in exists (where it is set, a request
sent with it is let in too, without the per-person limits: the operator's choice, said in the
log at every start). Without accounts, it is `Authorization: Bearer <API_TOKEN>`, and without
API_TOKEN the app refuses to start, unless PERMITNAV_ALLOW_NO_AUTH=1 (local only).

Where GUEST_DAILY_QUESTIONS is set (beside accounts only), a question may also be asked
without an account: a few a day per internet address, and so many a day for all such
questions together (permitnav.quota.Guests). Somebody asking that way can ask, open the
sources an answer cites and click "Helpful?"; nothing else, and nothing of theirs is kept.

MAINTAINER_TOKEN, when set, is a second token that is accepted everywhere API_TOKEN is. A
question sent with it is the maintainer's own: its trace records the texts and is labelled
"maintainer" (permitnav.tracing). Every other question is traced as metadata only.

Where MCP_ENABLED is set, `/mcp` serves the same sources and answers to assistants over MCP
(Streamable HTTP; permitnav.mcp_server): with a token, or, with accounts on, signed in as the
person through OAuth (permitnav.mcp_oauth), within their own limits. Never a session cookie.
"""

from __future__ import annotations

import hmac
import json
import logging
import os
import threading
import traceback
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal, Protocol

import anyio
import psycopg
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import RedirectResponse, StreamingResponse
from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.trace import Span
from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    StrictBool,
    StringConstraints,
    field_validator,
)

from permitnav import conversations, faq, tracing
from permitnav import ledger as ledgers
from permitnav import quota as quotas
from permitnav.account import Account, Unfinished, Unsure
from permitnav.agent.intake import MAX_HISTORY_ACCEPTED, MAX_QUESTION_CHARS
from permitnav.answering.answerer import Answer
from permitnav.answering.context import today
from permitnav.auth.identity import IdentityError
from permitnav.auth.routes import SESSION, Auth, Limiter, _client, add_routes, clear_cookie
from permitnav.auth.routes import from_environment as auth_from_environment
from permitnav.auth.sessions import User
from permitnav.conversations import Conversations, Stored, Thread
from permitnav.corpus.drift import Drift
from permitnav.feedback import (
    MAX_CITED,
    MAX_COMMENT_CHARS,
    MAX_TEXT_CHARS,
    FeedbackRefused,
    quiet_access_log,
)
from permitnav.quota import Guests, Quota
from permitnav.retention import Retention, RetentionError
from permitnav.retention import for_service as retention_for_service
from permitnav.retention import sweep as retention_sweep
from permitnav.review import Review

NOTICE = "Not legal advice; check with Migrationsverket. You are talking to an AI."
CREDITS = {
    "law": "Källa: Sveriges riksdag",
    "ordinance": "Källa: Sveriges riksdag",
    "web_page": "Källa: Migrationsverket",
    "ruling": "Källa: Sveriges Domstolar",
    "position_paper": "Källa: Migrationsverket",
}
log = logging.getLogger("permitnav.api")


MIN_MAINTAINER_TOKEN_CHARS = 32
SPEND_CAP_MESSAGE = "PermitNav has reached its limit for today. Try again tomorrow."
NO_CONVERSATION = "no such conversation"
FULL_CONVERSATION = "This conversation is full. Start a new one to go on."
CHANGED_CONVERSATION = "This conversation was continued somewhere else. It is shown as it is now."
# What a person is told at their own limits (the page shows these word for word):
USER_DAILY_LIMIT = (
    "You have reached your limit of questions for today. It starts again at midnight, Swedish time."
)
TOO_FAST = "You are asking faster than PermitNav can answer. Wait a minute and ask again."
# What somebody without an account is told at the limits for asking that way (the page shows
# these word for word, with a way to sign in):
GUEST_DAILY_LIMIT = (
    "You have asked as many questions as one can in a day without an account."
    " Sign in to go on: it is free."
)
GUESTS_FULL = (
    "PermitNav has answered as many questions without an account as it can today."
    " Sign in to ask yours: it is free."
)
NO_GUESTS = "an account is needed"
GUEST_HEADER = "x-permitnav-guest"  # sent by a page that asks without an account
# What an address may do without an account beside asking, in so many seconds: open the
# sources of its answers, and click under them. Both cost a look in the database or less.
GUEST_SOURCES = (120, 3600.0)
# MCP (permitnav.mcp_server): searches and sources opened in so many seconds, per account
# and for everybody with the access token together (the maintainer's own are not limited).
# A search calls no answer model, but takes the server's CPU (bge-m3, the reranker) and, for
# an English one, a translation call.
MCP_SEARCHES = (120, 3600.0)
MCP_TOKEN_SEARCHES = (600, 3600.0)
MCP_FETCHES = (600, 3600.0)
TOO_MANY_SEARCHES = "You have searched as much as one can in an hour. Try again later."
TOO_MANY_FETCHES = "You have opened as many sources as one can in an hour. Try again later."
# MCP calls at once: each holds a worker thread, and the site's own questions need theirs.
MCP_AT_ONCE = 4
MCP_BUSY = "PermitNav is busy just now. Try again in a moment."
GUEST_RATINGS = (10, 86400.0)
# And all clicks without an account together: an address can be changed, the day's counts
# of "helpful" must not be anybody's to fill.
GUEST_RATINGS_ALL = (300, 86400.0)
# About one's own account (the page shows these word for word):
WRONG_CONFIRMATION = "That is not the address of this account. Nothing was deleted."
NOT_DELETED = "Your account could not be deleted just now. Nothing was deleted. Try again later."
NOT_FINISHED = (
    "Deleting your account did not finish. It will be completed automatically;"
    " you do not need to ask again."
)
DELETION_UNKNOWN = (
    "We could not tell whether your account was deleted. Look again in a few minutes:"
    " if you are signed out, it was."
)
FINISH_EVERY_S = 600.0  # how often deletions that did not finish are looked for
EXPORT_TOO_OFTEN = "You have downloaded your data several times this hour. Try again later."
EXPORTS = (5, 3600.0)  # copies of one's data per account in so many seconds
TOO_MANY_CONVERSATIONS = (
    "Your account holds as many conversations as it can keep. Delete one to start another."
)


class Service(Protocol):
    def answer(
        self,
        question: str,
        as_of: date,
        history: list[str],
        progress: Callable[[str], None] | None = None,
    ) -> Answer: ...
    def source(self, version_id: int) -> dict[str, str] | None: ...
    def search(self, query: str, as_of: date) -> list[dict[str, Any]]: ...
    def record(
        self, answer: Answer, question: str, history: list[str], trace_id: str | None
    ) -> str | None: ...
    def record_failure(self, trace_id: str | None) -> None: ...
    def rate(self, trace_id: str | None, helpful: bool, count: bool = True) -> bool: ...
    def save_feedback(self, case: FeedbackIn) -> None: ...
    def withdraw_feedback(self, code: str) -> bool: ...
    def healthy(self) -> bool: ...


def _without_nul(value: object) -> object:
    """A NUL character is nobody's question and cannot be stored: taken out before the
    question is measured, searched with, shown to a model or kept."""
    return value.replace("\x00", "") if isinstance(value, str) else value


# The validator is named last so that it runs first: the limits are then on what is left.
Question = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_QUESTION_CHARS),
    BeforeValidator(_without_nul),
]


ConversationId = Annotated[
    str, StringConstraints(min_length=16, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
]
TraceId = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{32}$")]


class AskRequest(BaseModel):
    question: Question
    as_of: date | None = None  # the date the question is asked about (D8); default today
    # The user's earlier questions in this conversation, oldest first (phase 5 memory). The
    # client keeps them; the server uses the last few for this answer only, never stores or
    # traces their text. A whole conversation may be sent; the list is only bounded.
    history: Annotated[list[Question], Field(max_length=MAX_HISTORY_ACCEPTED)] = []
    # A random id the browser makes for a conversation and forgets when it is deleted. It
    # groups the conversation's traces (Langfuse's Sessions); it is tied to no person, is
    # never stored by the server, and a client may leave it out.
    conversation: ConversationId | None = None
    # For a signed-in person whose conversations the server keeps: the stored conversation
    # this question continues; none starts a new one. `history` and `conversation` are then
    # not used: the earlier questions are the stored ones, never what a client sends.
    conversation_id: uuid.UUID | None = None
    # ... and how many of its stored turns the page has on its screen. When the stored
    # conversation holds another number (continued in another tab or on another device),
    # the question is refused and the page shows the conversation as it is first.
    turns_seen: Annotated[int, Field(ge=0)] | None = None


class AccountDeletion(BaseModel):
    """Deleting one's account: the account's own address, typed again, so that it cannot
    happen by a slip of the hand."""

    confirm: str = Field(min_length=1, max_length=320)


class ConversationRef(BaseModel):
    """A stored conversation, named in a body and never in a URL: which conversation a
    person opens must not reach an access log."""

    id: uuid.UUID


class RatingIn(BaseModel):
    """A click under an answer. No text: the trace it belongs to and yes or no."""

    helpful: StrictBool
    trace_id: TraceId | None = None  # absent when the answer was not traced
    # A stored answer of the person's own: the click is then kept with it as well.
    message_id: uuid.UUID | None = None


class CitationOut(BaseModel):
    marker: str
    unit_id: str
    heading: str
    url: str
    authority: str
    dates: str
    quote: str
    translation: str
    version_id: int | None = None  # the exact wording: what GET /source opens


# Made by the browser (32 random bytes, base64url); the server keeps only its hash.
WithdrawCode = Annotated[
    str, StringConstraints(min_length=32, max_length=100, pattern=r"^[A-Za-z0-9_-]+$")
]


class FeedbackIn(BaseModel):
    """What the person saw in the form and chose to save: nothing else is stored."""

    # The explicit "save this" click: JSON true and nothing else (not 1, not "true").
    consent: Literal[True]
    withdraw_code: WithdrawCode
    question: Question
    answer: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TEXT_CHARS)
    ]
    comment: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=MAX_COMMENT_CHARS)
    ] = ""
    kind: Literal["answered", "follow_up", "not_settled", "out_of_scope"]
    as_of: date
    cited: Annotated[
        list[Annotated[str, StringConstraints(min_length=1, max_length=300)]],
        Field(max_length=MAX_CITED),
    ] = []

    @field_validator("consent", mode="before")
    @classmethod
    def _a_real_true(cls, value: object) -> object:
        if value is not True:  # Literal[True] alone accepts the number 1
            raise ValueError("consent must be true")
        return value


class WithdrawIn(BaseModel):
    withdraw_code: WithdrawCode


class ClientGone(Exception):
    """A streamed answer's client disconnected: stop before the next stage."""


class Unusable(HTTPException):
    """The model answered and its reply could not be used, even when asked again. The
    person gets an error; the model calls were made, so the question stays counted."""


class SourceRequest(BaseModel):
    version_id: Annotated[int, Field(ge=1)]


class SourceOut(BaseModel):
    unit_id: str
    heading: str
    authority: str
    url: str
    dates: str
    text: str


class AskResponse(BaseModel):
    kind: str  # answered | follow_up | not_settled | out_of_scope | failed
    text: str
    citations: list[CitationOut]
    credits: list[str]
    as_of: date
    notice: str
    # When the question was made self-contained with the history: how it was understood,
    # and what the user has said about their situation, so they can see and correct it.
    understood_as: str | None = None
    situation: dict[str, str] = {}
    # The answer's trace, when it was traced: what a rating is sent back with.
    trace_id: str | None = None
    # This question was traced with its text (the maintainer's own): the page says so.
    recorded: bool = False
    # The stored conversation this question and answer were saved to. None: not saved
    # (no account, conversations not kept, or the saving failed: the page then says so).
    conversation_id: uuid.UUID | None = None
    # The stored answer's own id: what the page knows a saved answer by on every visit.
    message_id: uuid.UUID | None = None
    # Asked without an account: how many more questions the address may ask today.
    guest_left: int | None = None


class ConversationOut(BaseModel):
    id: uuid.UUID
    title: str
    updated_at: datetime


class TurnOut(BaseModel):
    """One stored question, or one stored answer as the page showed it."""

    role: Literal["user", "assistant"]
    at: datetime
    text: str | None = None  # a question's words
    as_of: date | None = None  # ... and the date it asked about, when the person chose one
    response: AskResponse | None = None  # an answer
    rated: bool | None = None  # the person's click under it, when there was one


class StoredConversation(BaseModel):
    id: uuid.UUID
    title: str
    turns: list[TurnOut]


def to_response(answer: Answer, as_of: date) -> AskResponse:
    credits = _credits([c.authority for c in answer.citations])
    return AskResponse(
        kind=answer.kind,
        text=answer.text,
        citations=[
            CitationOut(
                marker=c.marker,
                unit_id=c.unit_id,
                heading=c.heading,
                url=c.url,
                authority=c.authority,
                dates=c.dates,
                quote=c.quote,
                translation=c.translation,
                version_id=c.version_id,
            )
            for c in answer.citations
        ],
        credits=credits,
        as_of=as_of,
        notice=NOTICE,
        understood_as=answer.intake.question if answer.intake and answer.intake.rewritten else None,
        situation=dict(answer.intake.situation) if answer.intake else {},
    )


def _credits(authorities: list[str]) -> list[str]:
    return list(dict.fromkeys(CREDITS[a] for a in authorities if a in CREDITS))


def stored_out(stored: Stored) -> StoredConversation:
    """A stored conversation in the shapes the page already shows: each answer as the
    response it was sent as (its sources under the headings and dates they had then)."""
    turns = []
    for turn in stored.turns:
        if turn.role == "user":
            turns.append(TurnOut(role="user", at=turn.at, text=turn.text, as_of=turn.asked_as_of))
            continue
        response = AskResponse(
            kind=turn.kind or "answered",
            text=turn.text,
            citations=[CitationOut(**vars(c)) for c in turn.citations],
            credits=_credits([c.authority for c in turn.citations]),
            as_of=turn.as_of or turn.at.date(),
            notice=NOTICE,
            understood_as=turn.understood_as,
            situation=turn.situation,
            trace_id=turn.trace_id,
            conversation_id=stored.id,
            message_id=turn.id,
        )
        turns.append(TurnOut(role="assistant", at=turn.at, response=response, rated=turn.rated))
    return StoredConversation(id=stored.id, title=stored.title, turns=turns)


def _first_part(error: Exception) -> str:
    """'OpenRouter HTTP 402: <provider body>' -> 'OpenRouter HTTP 402': the body can carry
    account or billing details, which do not belong in logs."""
    return str(error).split(":", 1)[0][:80]


def _has_kept_a_list(connect: Callable[[], Any]) -> bool:
    """Whether this database has ever kept or applied a list of deletions. A database from
    before the list has no such table: no. Anything else that goes wrong is not "no": the
    start stops, because not knowing must not be taken for nothing to worry about."""
    try:
        return ledgers.Ledger(ledgers.Directory("/nonexistent"), connect).used()
    except psycopg.errors.UndefinedTable:
        return False
    except Exception as error:
        raise RuntimeError(
            f"whether this database kept a list of deletions is not known ({type(error).__name__})"
        ) from None


def _said(error: BaseException) -> str:
    """What may be logged of a failure of the deletion list: its own fixed wording, or the
    type of anything else."""
    return str(error) if isinstance(error, ledgers.LedgerError) else type(error).__name__


def _crashed(error: BaseException) -> None:
    """Log a crash while answering by its type and the place it was raised, never its
    message or a traceback: an exception's text can repeat what it was working on (a
    question in a database error, a reply in a parsing error)."""
    log.error("request crashed: %s at %s", type(error).__name__, _place(error))


def _place(error: BaseException) -> str:
    """Where an exception was raised, as file and line numbers only: the frames in this
    package (the path through our own code), then the innermost frame when it is a
    library's. No source line, no local value, no message."""
    frames = traceback.extract_tb(error.__traceback__) if error.__traceback__ else []
    if not frames:
        return "unknown"

    def name(frame: traceback.FrameSummary) -> str:
        parts = frame.filename.replace("\\", "/").split("/")
        return f"{'/'.join(parts[-2:])}:{frame.lineno}"

    def own(frame: traceback.FrameSummary) -> bool:  # this package, wherever it is installed
        path = frame.filename.replace("\\", "/")
        return "/src/permitnav/" in path or "/site-packages/permitnav/" in path

    ours = [name(f) for f in frames if own(f)]
    path = " > ".join(ours[-6:])
    last = name(frames[-1])
    if not ours:
        return last
    return path if ours[-1] == last else f"{path} > {last}"


WEB_DIR = os.environ.get("PERMITNAV_WEB_DIR", "/app/web")  # the built chat UI (phase 6)


class _RequestSpan:
    """Keeps the HTTP request's own span (FastAPI's, the first row of a trace) where the
    endpoint can reach it: by the time the endpoint runs, the current span is a child."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            scope.setdefault("state", {})["request_span"] = trace.get_current_span()
        await self.app(scope, receive, send)


# The API's own documentation: for people working on it, not for search results. robots.txt
# keeps crawlers out, which does not stop an address someone links to from being listed;
# this header does. The pages still work for anyone who opens them.
API_DOCS = frozenset({"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"})


class _DocsNoindex:
    """Adds `X-Robots-Tag: noindex` to the API documentation's responses."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope.get("path") not in API_DOCS:
            await self.app(scope, receive, send)
            return

        async def marked(message: dict) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = [*message.get("headers", []), (b"x-robots-tag", b"noindex")]
            await send(message)

        await self.app(scope, receive, marked)


def _request_span(http: Request) -> Span | None:
    return getattr(http.state, "request_span", None)


def _every(stop: threading.Event, run: Callable[[], None], seconds: float = FINISH_EVERY_S) -> None:
    """Run something now and then every so often until told to stop (a daemon thread's
    whole life)."""
    run()
    while not stop.wait(seconds):
        run()


def _user(http: Request) -> User | None:
    """The signed-in person, when the request was let through by a session (`authorised`
    puts them there); None for an access token."""
    return getattr(http.state, "user", None)


def _guest(http: Request) -> str | None:
    """The internet address a question without an account came from (`asker` puts it
    there); None for everybody else."""
    return getattr(http.state, "guest", None)


MCP_PATH = "/mcp"


def mcp_enabled() -> bool:
    """Whether the MCP tools are served at /mcp (MCP_ENABLED)."""
    value = os.environ.get("MCP_ENABLED", "").strip().lower()
    if value in ("", "0", "false"):
        return False
    if value in ("1", "true"):
        return True
    raise RuntimeError(f"MCP_ENABLED must be 1, true, 0 or false: {value!r}")


@dataclass(frozen=True)
class McpCaller:
    """Who an MCP request is: a signed-in person (an OAuth token, permitnav.mcp_oauth), the
    access token, the maintainer's own token, or local use without tokens."""

    maintainer: bool = False
    user: User | None = None
    token: bool = False  # API_TOKEN


def _mcp_caller(request: Any) -> McpCaller:
    """What `_McpGate` found for the request a tool call came in. No request (a call that
    did not come over /mcp) is nobody: refused."""
    found = getattr(getattr(request, "state", None), "mcp_caller", None)
    if not isinstance(found, McpCaller):
        from mcp.server.mcpserver.exceptions import ToolError

        raise ToolError("not asked over /mcp")
    return found


def _mcp_security() -> Any:
    from mcp.server.transport_security import TransportSecuritySettings

    return TransportSecuritySettings(enable_dns_rebinding_protection=False)


class _McpGate:
    """The way in to /mcp: finds who the request is (`way_in`, or its refusal as JSON with
    the status /ask would give), keeps it on the request for the tools, and hands the
    request to the MCP server of this start."""

    def __init__(self, way_in: Callable[[Request], McpCaller], state: dict[str, Any]) -> None:
        self.way_in, self.state = way_in, state

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        from fastapi.responses import JSONResponse

        served = self.state.get("mcp_app")
        try:
            if served is None:
                raise HTTPException(status_code=503, detail="starting")
            request = Request(scope, receive)
            who = await anyio.to_thread.run_sync(self.way_in, request)  # a database look
        except HTTPException as refused:
            headers = refused.headers
            if refused.status_code == 401 and not headers:
                headers = {"WWW-Authenticate": "Bearer"}
            reply = JSONResponse({"detail": refused.detail}, refused.status_code, headers)
            await reply(scope, receive, send)
            return
        scope.setdefault("state", {})["mcp_caller"] = who
        await served(scope, receive, send)


def create_app(
    service: Service | None = None,
    token: str | None = None,
    web_dir: str | None = WEB_DIR,
    maintainer_token: str | None = None,
    auth: Auth | None = None,
    store: Conversations | None = None,
    quota: Quota | None = None,
    guests: Guests | None = None,
    account: Account | None = None,
    ledger: ledgers.Ledger | None = None,
    keeper: Retention | None = None,
    faq_review: Callable[[list[faq.Entry]], dict[str, list[Drift]]] | None = None,
    mcp: bool | None = None,
) -> FastAPI:
    """The app. Tests pass a fake service and a token; production builds both from the
    environment at startup (loading bge-m3 takes a few seconds). `auth`: accounts (sign-in
    with a session cookie), from the environment when not given; None while they are
    switched off, and the API is then what it was before accounts existed. `store`: where
    signed-in people's conversations are kept (CONVERSATION_STORE, which needs accounts);
    None: nobody's are, and a conversation lives in its browser as before. `quota`: how
    much one signed-in person may ask (permitnav.quota); with accounts from the environment
    it is from the environment too (USER_DAILY_QUESTIONS), otherwise only what is given.
    `guests`: how much may be asked without an account (permitnav.quota.Guests); None: an
    account is needed. From the environment (GUEST_DAILY_QUESTIONS) when accounts are.
    `account`: a person's copy of their data and the deletion of their account
    (permitnav.account); made over the accounts' own database when not given. `ledger`:
    the list of deletions kept outside the database (permitnav.ledger); with accounts from
    the environment it is from the environment too (DELETION_LEDGER). `keeper`: removes
    Langfuse's records of what was deleted here (permitnav.retention); likewise from the
    environment (the Langfuse keys) when accounts are, and on the production site only.
    `faq_review`: which FAQ entries are due for review because a source changed
    (permitnav.faq.Review); from the accounts' database on the production site, and none
    (no marks) otherwise. `mcp`: serve the MCP tools at `/mcp` (permitnav.mcp_server);
    from the environment (MCP_ENABLED) when not given, off by default."""
    # An empty token is no token, as in the environment: never one that an empty header matches.
    state: dict[str, Any] = {
        "service": service,
        "token": (token or "").strip() or None,
        "maintainer": (maintainer_token or "").strip() or None,
    }
    ours = auth is None  # accounts as this deployment's environment sets them up
    if auth is None:
        auth = auth_from_environment()
        if auth is not None and quota is None:
            quota = quotas.from_environment(auth.secret)
        if auth is not None and guests is None:
            guests = quotas.guests_from_environment(auth.secret)
        if auth is None and quotas.guests_wanted():
            # Without accounts there is no way past the limit, and no site to be a guest of.
            raise RuntimeError("GUEST_DAILY_QUESTIONS is set and AUTH_ENABLED is not")
    if guests is not None and auth is None:
        raise RuntimeError("questions without an account go beside accounts: there are none")
    if store is None and conversations.enabled():
        if auth is None:
            raise RuntimeError("CONVERSATION_STORE is set and AUTH_ENABLED is not")
        store = Conversations()
    if store is not None and auth is None:
        raise RuntimeError("conversations are kept for accounts: there are none")
    if ours and auth is not None and ledger is None:
        ledger = ledgers.from_environment(auth.accounts.connect)
    if ours and auth is not None and keeper is None:
        keeper = retention_for_service(auth.accounts.connect)
    if ours and auth is not None and faq_review is None:
        faq_review = faq.Review(auth.accounts.connect, today)
    if auth is not None and ledger is not None:
        # Closed until the list has been applied, from the first moment: an app whose
        # start-up never ran (mounted inside another, or under a server that skips it)
        # serves no account, instead of serving a database nobody checked.
        auth.paused = lambda: not state.get("replayed", False)
    if auth is not None and account is None:
        secret = auth.secret
        account = Account(auth.accounts.connect, lambda email: quotas.subject_key(secret, email))
    exports = Limiter(*EXPORTS)
    guest_sources, guest_ratings = Limiter(*GUEST_SOURCES), Limiter(*GUEST_RATINGS)
    guest_ratings_all = Limiter(*GUEST_RATINGS_ALL)
    mcp_searches, mcp_token_searches = Limiter(*MCP_SEARCHES), Limiter(*MCP_TOKEN_SEARCHES)
    mcp_fetches = Limiter(*MCP_FETCHES)

    def within(limiter: Limiter, address: str) -> bool:
        """Count one event for a visitor's address if it is within the limit. A limiter
        that holds as many addresses as it can lets a new one through uncounted: many
        addresses must not be a way to shut every other visitor out."""
        who = quotas.network(address)
        if limiter.full(who):
            return False
        limiter.allow(who)
        return True

    stopping = threading.Event()  # set when the service stops: its threads end

    def listed() -> None:
        """Write the deletions just made to the list outside the database. Never the
        person's problem: what cannot be written now is written by the housekeeping."""
        if ledger is None:
            return
        try:
            ledger.push()
        except Exception as error:
            log.error("deletions not written to the list yet: %s", _said(error))

    def listed_soon() -> None:
        """The same, without making the person who deleted wait for it."""
        if ledger is not None:
            threading.Thread(target=listed, daemon=True).start()

    def replayed(starting: bool = False, ask_end: bool = True) -> bool:
        """Remove again whatever the list outside the database says was deleted (after a
        restore, that is what a backup brought back). True when it was done. Until it is,
        nobody's account is served (`auth.paused`). `starting`: a list that is refused or
        not there stops the start, since waiting does not mend a wrong setting."""
        if ledger is None:
            return True
        try:
            found = ledger.replay(ask_end=ask_end)
            if (
                ask_end
                and found.stale_h is not None
                and not any(one.id.startswith("end:") for one in found.open)
            ):
                # The list's end is old and the operator has answered for it. While this
                # process stays closed over something else, nothing can be deleted and
                # nothing is written: the answer goes on holding, and is not asked for
                # again every two hours (a new start asks).
                state["end_answered"] = True
        except ledgers.LedgerError as error:
            if starting and error.misconfigured:
                raise RuntimeError(f"DELETION_LEDGER cannot be used: {error}") from None
            log.error("the deletion list was not applied: %s", _said(error))
            return False
        except Exception as error:
            log.error("the deletion list was not applied: %s", _said(error))
            return False
        # Said at every start, so that "applied, nothing to remove" can be told from "did
        # not run".
        log.warning(
            "the deletion list was applied: %d new objects, %d deletions on them;"
            " removed what a restore brought back: %d conversations, %d accounts",
            found.objects,
            found.listed,
            found.conversations,
            found.accounts,
        )
        if not found.verified:
            # Something on the list could not be read, or part of it is not there: it may
            # be short of a deletion. Not served on that footing; the operator decides
            # (`permitnav deletions status`, then `deletions accept`).
            log.error(
                "the deletion list could not be verified: %d open question(s) (%s);"
                " no account is served until they are answered",
                len(found.open),
                ", ".join(one.id for one in found.open),
            )
            return False
        return True

    def until_replayed(stop: threading.Event, ask_end: bool = True, every_s: float = 30.0) -> None:
        """The list could not be read or verified: tried again until it is (every half
        minute at first, then less often), and signed-in use waits for that. `ask_end`: as
        at a start. Not when a running service closed itself over a question: nothing is
        written to the list while it is closed, so its end grows old for that reason
        alone, and asking about that as well would only teach the operator to wave it by."""
        while not stop.wait(every_s):
            if replayed(ask_end=ask_end and not state.get("end_answered", False)):
                state["replayed"] = True
                return
            every_s = min(every_s * 2, FINISH_EVERY_S)

    def housekeeping() -> None:
        """What must happen whether or not anybody is using the site: deletions that did
        not finish are completed, deletions are written to the list outside the database,
        and counts of questions older than they are kept go."""
        assert auth is not None and account is not None
        if not state.get("replayed", False):
            # A database whose list of deletions has not been applied may be a restored
            # one: nothing is completed from its marks and nothing is written to the list
            # from its records until it is known to be whole.
            return
        if ledger is not None:
            # Looked at again every time, not only at the start: a restore made under a
            # running service, or a list that has lost a part since, closes accounts too.
            # A list that merely cannot be reached just now does not (it was applied).
            try:
                # Not asked at these looks: whether an old end is the end. On a database
                # that was verified when the service started, that only means that writing
                # to the list has not worked lately, which is said below and does not
                # close anything; a start asks.
                found = ledger.replay(ask_end=False)
                if found.stale_h is not None:
                    log.error(
                        "the deletion list has not been written to for %d hours: deletions"
                        " made since are not on it",
                        found.stale_h,
                    )
                if found.conversations or found.accounts:
                    log.warning(
                        "the deletion list removed %d conversations and %d accounts"
                        " that were back in the database",
                        found.conversations,
                        found.accounts,
                    )
                if not found.verified:
                    log.error(
                        "the deletion list can no longer be verified: %d open question(s) (%s);"
                        " no account is served until they are answered",
                        len(found.open),
                        ", ".join(one.id for one in found.open),
                    )
                    state["replayed"] = False
                    threading.Thread(
                        target=until_replayed, args=(stopping, False), daemon=True
                    ).start()
                    return
            except Exception as error:
                log.error("the deletion list was not looked at this time: %s", _said(error))
        # Not on the first pass after a start: a deletion left unfinished in a restored
        # backup is completed ten minutes after the start, not at it, so that whoever
        # restored has the time the procedure gives them to look at the accounts marked.
        state["passes"] = state.get("passes", 0) + 1
        try:
            if state["passes"] > 1:
                done, waiting = account.finish_pending(
                    auth.identity.delete_account, prepare=auth.identity.prepare_removal
                )
                if done or waiting:
                    log.warning("account deletions completed: %d; still waiting: %d", done, waiting)
        except Exception as error:
            log.error("unfinished deletions not looked for: %s", type(error).__name__)
        listed()
        if keeper is not None:
            # Langfuse's records of what was deleted here go too, within these ten
            # minutes; what cannot be removed now stays on the list for the next round.
            try:
                gone = keeper.flush()
                if gone:
                    log.warning("records of %d deleted questions removed at Langfuse", gone)
            except Exception as error:
                said = str(error) if isinstance(error, RetentionError) else type(error).__name__
                log.error("records of deleted questions not removed at Langfuse yet: %s", said)
        try:
            with auth.accounts.connect() as conn:
                unasked = retention_sweep(conn)
            if unasked:
                log.error(
                    "%d records of deleted questions left the list unasked for after five weeks",
                    unasked,
                )
        except Exception as error:
            log.error("old notes of records not removed: %s", type(error).__name__)
        try:
            if guests is not None:
                guests.forget()  # which addresses were counted at a limit on an earlier day
            if quota is not None:
                quota.forget()  # and which accounts
            with auth.accounts.connect() as conn:
                quotas.sweep(conn)
            Review(auth.accounts.connect).sweep()  # records of readings: a year
        except Exception as error:
            log.error("old usage or old records not removed: %s", type(error).__name__)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if state["token"] is None:
            state["token"] = os.environ.get("API_TOKEN", "").strip() or None
        if (
            state["token"] is None
            and auth is None
            and os.environ.get("PERMITNAV_ALLOW_NO_AUTH") != "1"
        ):
            raise RuntimeError("API_TOKEN is not set (PERMITNAV_ALLOW_NO_AUTH=1 for local use)")
        if state["token"] is not None and auth is not None:
            log.warning(
                "API_TOKEN is set beside accounts: a request sent with it is let in without an"
                " account and without the per-person limits"
            )
        if state["maintainer"] is None:
            state["maintainer"] = os.environ.get("MAINTAINER_TOKEN", "").strip() or None
        if state["maintainer"] is not None:
            # It decides whose text is recorded, so it must be a secret of its own.
            if state["maintainer"] == state["token"]:
                raise RuntimeError("MAINTAINER_TOKEN must differ from API_TOKEN")
            if len(state["maintainer"]) < MIN_MAINTAINER_TOKEN_CHARS:
                raise RuntimeError(
                    f"MAINTAINER_TOKEN must be at least {MIN_MAINTAINER_TOKEN_CHARS} characters"
                )
        tracing.configure("permitnav-api", content="metadata")  # always: users' questions
        from permitnav.llm.openrouter import data_policy_name

        # Said at every start: a setting put in the wrong file would otherwise go unnoticed.
        log.warning("data policy for model calls: %s", data_policy_name() or "none set")
        from permitnav import versions

        model = os.environ.get("ANSWER_MODEL", "").strip()
        translate = os.environ.get("TRANSLATE_MODEL", "").strip() or model  # as build_service
        state["release"] = versions.release()
        state["version"] = versions.answer_version(model, translate) if model else None
        tracing.set_versions(release=state["release"], version=state["version"])
        if state["service"] is None:
            from permitnav.service import build_service

            state["service"] = build_service()
        if quota is not None or (ours and auth is not None):
            # Old counts of questions go at every start, whether or not anybody is limited
            # now: what was counted while a limit was on must not stay once it is off.
            try:
                if quota is not None:
                    quota.sweep()
                else:
                    with quotas.db.connect() as conn:
                        quotas.sweep(conn)
            except Exception as error:  # tried again with the first question of a day
                log.error("old usage not removed: %s", type(error).__name__)
        if store is not None:
            # The live judge's words quote the answer: kept with it, in the store.
            keep = getattr(state["service"], "keep_judgements", None)
            if keep is not None:
                keep(store.judged)
        stop = stopping
        stop.clear()
        state["passes"] = 0
        state["end_answered"] = False
        if auth is not None and ledger is None and ours:
            # A database that has kept a list, started without one (a rebuilt server whose
            # settings were written again without it): not served as if nothing were
            # missing. Leaving the list behind on purpose is said: DELETION_LEDGER=off.
            if not ledgers.switched_off() and _has_kept_a_list(auth.accounts.connect):
                raise RuntimeError(
                    "this database has kept a list of deletions and DELETION_LEDGER is not set"
                    " (set it, or DELETION_LEDGER=off to do without)"
                )
            log.warning(
                "no deletion list (DELETION_LEDGER): a restore brings back what was deleted"
            )
        # Before anyone is served: after a restore, this start is what removes again what
        # had been deleted. If the list cannot be read now, the service starts, but nobody's
        # account is served until it has been (answering questions with a token goes on).
        state["replayed"] = replayed(starting=True)
        if not state["replayed"]:
            threading.Thread(target=until_replayed, args=(stop,), daemon=True).start()
        if auth is not None and account is not None:
            # Deletions that were asked for and did not finish (the process stopped, or
            # the sign-in service gave no answer): completed as the service starts, and
            # looked for again every so often, so that none waits for the person to come
            # back. On a thread of its own: a sign-in service that does not answer must
            # not hold up the start.
            threading.Thread(target=_every, args=(stop, housekeeping), daemon=True).start()
        async with AsyncExitStack() as running:
            if mcp:
                # A new MCP server for each start: its session manager runs once only.
                from permitnav.mcp_server import create_server

                state["mcp_busy"] = anyio.CapacityLimiter(MCP_AT_ONCE)
                served = create_server(_InApp(), today=today)
                state["mcp_app"] = served.streamable_http_app(
                    streamable_http_path=MCP_PATH,
                    json_response=True,  # one reply per call: nothing for Caddy to buffer
                    stateless_http=True,  # no sessions to keep: each call says who it is
                    # Origin is checked by `_McpGate`, Host by Caddy (one site block).
                    transport_security=_mcp_security(),
                )
                await running.enter_async_context(served.session_manager.run())
            yield
            state.pop("mcp_app", None)
        stop.set()
        try:
            close = getattr(state["service"], "close", None)
            if close is not None:
                close()  # the last counts, verdicts and scores, before the traces (bounded)
        finally:
            tracing.flush()  # send the last traces

    app = FastAPI(title="PermitNav", version="0.0.1", lifespan=lifespan)
    if auth is not None and account is not None:
        app.state.housekeeping = housekeeping  # what runs every ten minutes, for tests to run
    app.add_middleware(_RequestSpan)
    app.add_middleware(_DocsNoindex)
    quiet_access_log()

    def authorised(http: Request, authorization: Annotated[str | None, Header()] = None) -> bool:
        """Lets the request through, and says whether it is the maintainer's own (sent with
        MAINTAINER_TOKEN, or from a signed-in account with the maintainer's role).

        With accounts on, a request is let through for a signed-in person, or with a token
        the server has (where one is set); anything else is refused, also where no token is
        set at all. Without accounts and without tokens (local use, allowed at startup only
        with PERMITNAV_ALLOW_NO_AUTH=1), every request is let through.

        With accounts on, a request without a token is let through for a signed-in person:
        the session cookie says who. A cookie is sent by the browser whichever page asked,
        so such a request must come from our own pages when it changes anything."""
        scheme, _, given = (authorization or "").strip().partition(" ")
        given = given.strip() if scheme.lower() == "bearer" else ""
        if auth is not None and not given:
            user = auth.user(http)
            if user is not None:
                if http.method not in ("GET", "HEAD", "OPTIONS"):
                    auth.same_origin(http)
                http.state.user = user
                return user.maintainer
        maintainer = state["maintainer"]
        # Both comparisons always run, so the time taken does not say which token was near.
        is_maintainer = maintainer is not None and hmac.compare_digest(
            given.encode(), maintainer.encode()
        )
        expected = state["token"]
        is_user = expected is not None and hmac.compare_digest(given.encode(), expected.encode())
        if is_user or is_maintainer:
            return is_maintainer
        if auth is None and expected is None:
            return False  # no accounts and no token: local use, allowed at startup
        raise HTTPException(status_code=401, detail="missing or wrong token")

    def asker(
        http: Request,
        authorization: Annotated[str | None, Header()] = None,
        guest: Annotated[str | None, Header(alias=GUEST_HEADER)] = None,
    ) -> bool:
        """As `authorised`, and where questions may be asked without an account, lets
        through a request that says it is one: for what such a person may do (ask, open a
        source, click under an answer), not for anything of an account's.

        The page says which it is, and the server does not guess it from a cookie: a page
        that believes it is signed in must be told when it is not (401), not be answered
        as somebody else. Saying "without an account" claims nothing: it is the least
        anyone may do, and it is counted by the address the request came from, never by
        anything the request says about itself. It must come from our own pages, as a
        signed-in request must: another site cannot spend its visitors' questions here."""
        if guest is None or (authorization or "").strip():
            return authorised(http, authorization)
        if guests is None or auth is None:
            raise HTTPException(status_code=401, detail=NO_GUESTS)
        auth.same_origin(http)
        http.state.guest = _client(http)
        return False

    @app.get("/health")
    def health() -> dict[str, str]:
        if not state["service"].healthy():
            raise HTTPException(status_code=503, detail="database unavailable")
        return {"status": "ok"}

    @app.get("/auth-check")
    def auth_check(maintainer: bool = Depends(authorised)) -> dict[str, bool]:
        """Lets a client check a token without asking (and paying for) a question.
        `recorded`: questions sent with this token are traced with their text, which the
        page says where the questions are typed."""
        return {"ok": True, "recorded": maintainer}

    @app.post("/rating", dependencies=[Depends(asker)])
    def rating(given: RatingIn, http: Request) -> dict[str, bool]:
        """A person's click under an answer: helpful or not. Counted per day, and put on
        the answer's trace as a score. No text is sent or stored. `saved` is false when
        the click was not taken: the page then keeps its buttons.

        From a signed-in person, where answers are kept, a click is on one of their own
        stored answers or it is nothing: found by the answer's id, put on that answer's own
        trace (not on one the browser names), counted once per answer, and kept with the
        answer so that the page shows it again. A change of mind replaces what is kept and
        the score, and is not counted a second time. So nobody can rate what they did not
        ask, or move the day's counts by clicking again.

        Sent with an access token (which is nobody in particular), or where no answers are
        kept, there is no answer to tie it to: it is counted as it comes, on the trace named.
        So is a click without an account, and only so many from one address in a day."""
        user = _user(http)
        address = _guest(http)
        if address is not None:
            # A click without an account is on an answer that was traced, or it is nothing;
            # and only so many from one address, and from all of them, in a day.
            if given.trace_id is None or guest_ratings_all.full("all"):
                return {"saved": False}
            if not within(guest_ratings, address):
                return {"saved": False}
            guest_ratings_all.allow("all")
        if store is not None and user is not None:
            if given.message_id is None:
                return {"saved": False}
            try:
                click = store.rate(user.id, given.message_id, given.helpful)
            except Exception as error:
                log.error("rating not kept with its answer: %s", type(error).__name__)
                return {"saved": False}
            if click is None:  # not an answer of theirs, or no longer there
                return {"saved": False}
            if click.changed:
                try:
                    state["service"].rate(click.trace_id, given.helpful, count=click.first)
                except Exception as error:  # kept with the answer all the same
                    log.error("rating not recorded: %s", type(error).__name__)
            return {"saved": True}
        try:
            saved = bool(state["service"].rate(given.trace_id, given.helpful))
        except Exception as error:  # a rating is not worth an error page
            log.error("rating not recorded: %s", type(error).__name__)
            saved = False
        return {"saved": saved}

    def person(http: Request) -> User:
        """The signed-in person a request is from (after `authorised`). An access token is
        nobody in particular: it has no conversations."""
        user = _user(http)
        if user is None:
            raise HTTPException(status_code=403, detail="sign in to keep conversations")
        return user

    if store is not None:

        @app.get("/conversations", dependencies=[Depends(authorised)])
        def list_conversations(http: Request) -> dict[str, list[ConversationOut]]:
            """The person's own conversations, the most recently used first."""
            user = person(http)
            try:
                listed = store.listed(user.id)
            except Exception as error:
                _crashed(error)
                raise HTTPException(status_code=500, detail="the list failed") from None
            return {"conversations": [ConversationOut(**vars(one)) for one in listed]}

        @app.post("/conversations/open", dependencies=[Depends(authorised)])
        def open_conversation(ref: ConversationRef, http: Request) -> StoredConversation:
            """One of the person's own conversations. Somebody else's is not found, in the
            same words as one that never existed."""
            user = person(http)
            try:
                return stored_out(store.open(user.id, ref.id))
            except conversations.NotFound:
                raise HTTPException(status_code=404, detail=NO_CONVERSATION) from None
            except Exception as error:
                _crashed(error)
                raise HTTPException(status_code=500, detail="the conversation failed") from None

        @app.post("/conversations/delete", dependencies=[Depends(authorised)])
        def delete_conversation(ref: ConversationRef, http: Request) -> dict[str, bool]:
            """Remove one of the person's own conversations with everything said in it."""
            user = person(http)
            try:
                gone = store.delete(user.id, ref.id)
            except Exception as error:
                _crashed(error)
                raise HTTPException(status_code=500, detail="not deleted") from None
            if not gone:
                raise HTTPException(status_code=404, detail=NO_CONVERSATION)
            listed_soon()
            return {"deleted": True}

        @app.post("/conversations/delete-all", dependencies=[Depends(authorised)])
        def delete_conversations(http: Request) -> dict[str, int]:
            """Remove every conversation of the person's, and leave the account."""
            user = person(http)
            try:
                gone = store.delete_all(user.id)
            except Exception as error:
                _crashed(error)
                raise HTTPException(status_code=500, detail="not deleted") from None
            listed_soon()
            return {"deleted": gone}

    if auth is not None and account is not None:

        @app.post("/account/export", dependencies=[Depends(authorised)])
        def export_account(http: Request) -> StreamingResponse:
            """A copy of everything kept about the signed-in person, as a file. A POST, so
            that it comes only from our own pages: a link on another site must not be able
            to make a signed-in browser save a person's whole history to its disk."""
            user = person(http)
            if not exports.allow(str(user.id)):
                raise HTTPException(status_code=429, detail=EXPORT_TOO_OFTEN)
            try:
                pieces = account.export(user.id)
            except LookupError:
                raise HTTPException(status_code=401, detail="not signed in") from None
            except Exception as error:
                _crashed(error)
                raise HTTPException(status_code=503, detail="try again in a moment") from None
            name = f"permitnav-my-data-{datetime.now(UTC):%Y-%m-%d}.json"
            return StreamingResponse(
                pieces,
                media_type="application/json",
                headers={
                    "Content-Disposition": f'attachment; filename="{name}"',
                    "Cache-Control": "no-store",
                },
            )

        @app.post("/account/delete", dependencies=[Depends(authorised)])
        def delete_account(
            given: AccountDeletion, http: Request, response: Response
        ) -> dict[str, bool]:
            """Remove the signed-in person's account with everything in it, here and at the
            sign-in service. All of it or none: a failure leaves the account as it was."""
            user = person(http)
            if given.confirm.strip().lower() != user.email.strip().lower():
                raise HTTPException(status_code=400, detail=WRONG_CONFIRMATION)
            try:
                # The server's credential first: without it nothing can be asked of the
                # sign-in service, and nothing has been touched yet.
                auth.identity.prepare_removal()
                account.delete(user.id, auth.identity.delete_account)
            except Unsure as error:
                # Not known whether the request was even written down: neither "deleted"
                # nor "nothing was deleted" may be said.
                log.error("account deletion: not known whether it was recorded: %s", error)
                raise HTTPException(status_code=503, detail=DELETION_UNKNOWN) from None
            except Unfinished as error:
                # Asked for and not complete (no answer from the sign-in service, or it
                # removed its account and the commit here failed): the account is marked,
                # and it is completed without the person (`finish_deletions`).
                log.error("account deletion not finished, will be completed: %s", error)
                raise HTTPException(status_code=503, detail=NOT_FINISHED) from None
            except IdentityError as error:
                # The sign-in service certainly did not remove its account: nothing is
                # deleted. One of a few fixed reasons, none of which says who.
                log.error("account not deleted: %s", error.reason)
                raise HTTPException(status_code=503, detail=NOT_DELETED) from None
            except Exception as error:  # before anything was asked of anyone
                _crashed(error)
                raise HTTPException(status_code=503, detail=NOT_DELETED) from None
            listed_soon()
            clear_cookie(response, SESSION)
            return {"deleted": True}

    @app.post("/source", dependencies=[Depends(asker)])
    def source(request: SourceRequest, http: Request) -> SourceOut:
        """The full text of the exact wording an answer cited (the citation panel). By
        version id, since an older wording shares its unit with the current one; a POST
        body, so which sources a person opens never appears in a URL or an access log."""
        address = _guest(http)
        if address is not None and not within(guest_sources, address):
            # Many times what reading one's answers takes: somebody copying the sources out.
            raise HTTPException(status_code=429, detail="too many sources opened")
        try:
            found = state["service"].source(request.version_id)
        except Exception as error:
            _crashed(error)
            raise HTTPException(status_code=500, detail="the source failed") from None
        if found is None:
            raise HTTPException(status_code=404, detail="no such source")
        return SourceOut(**found)

    @app.post("/feedback", dependencies=[Depends(authorised)])
    def save_feedback(case: FeedbackIn) -> dict[str, bool]:
        """Store a question and answer the person chose to save. Never traced, and no log
        line: one with the moment of the request could be matched to the row."""
        try:
            state["service"].save_feedback(case)
        except FeedbackRefused as refused:
            raise HTTPException(status_code=422, detail=str(refused)) from refused
        except Exception as error:
            # Its type only, and no place: a database error here can print the row, and a
            # log line with the moment of the request could be matched to it.
            log.error("feedback not saved: %s", type(error).__name__)
            raise HTTPException(status_code=500, detail="not saved") from None
        return {"saved": True}

    @app.post("/feedback/withdraw", dependencies=[Depends(authorised)])
    def withdraw_feedback(request: WithdrawIn) -> dict[str, bool]:
        """Delete the submission saved under this code. A body, not a URL, so the code
        never reaches an access log."""
        try:
            withdrawn = state["service"].withdraw_feedback(request.withdraw_code)
        except Exception as error:
            log.error("feedback not withdrawn: %s", type(error).__name__)
            raise HTTPException(status_code=500, detail="not withdrawn") from None
        if not withdrawn:
            raise HTTPException(status_code=404, detail="no such submission")
        return {"withdrawn": True}

    @app.post("/ask")
    def ask(request: AskRequest, http: Request, maintainer: bool = Depends(asker)) -> AskResponse:
        try:
            return _traced_ask(
                request, maintainer, top=_request_span(http), user=_user(http), guest=_guest(http)
            )
        except HTTPException:
            raise
        except Exception as error:
            # Answered here: left to the server, it would be logged with its traceback.
            _crashed(error)
            raise HTTPException(status_code=500, detail="the answer failed") from None

    @app.post("/ask/stream")
    async def ask_stream(
        request: AskRequest, http: Request, maintainer: bool = Depends(asker)
    ) -> StreamingResponse:
        """The same answer as /ask, as server-sent events: `stage` events while it is being
        prepared ("understanding", "searching", "checking", "writing"), then one `answer`
        event with the AskResponse, or one `error` event with a message and the status /ask
        would have returned. Stages, not partial text: citations are checked only once the
        whole reply is in.

        The answer runs in anyio's worker threads (bounded, as /ask's are) and sends its
        stages through a memory stream; if the client goes away, it stops at the next stage
        instead of paying for model calls nobody will read."""
        context = otel_context.get_current()  # the request's trace, carried into the worker
        top = _request_span(http)
        user = _user(http)
        guest = _guest(http)
        gone = threading.Event()

        async def stream() -> AsyncIterator[str]:
            send, receive = anyio.create_memory_object_stream[tuple[str, dict[str, Any]]](16)

            def progress(stage: str) -> None:
                if gone.is_set():
                    raise ClientGone
                anyio.from_thread.run(send.send, ("stage", {"stage": stage}))

            def work() -> tuple[str, dict[str, Any]] | None:
                token = otel_context.attach(context)
                try:
                    response = _traced_ask(request, maintainer, progress, top, user, guest)
                    return ("answer", response.model_dump(mode="json"))
                except HTTPException as error:
                    return ("error", {"status": error.status_code, "message": error.detail})
                except (ClientGone, anyio.BrokenResourceError, anyio.ClosedResourceError):
                    return None  # nobody is listening any more
                except Exception as error:  # never leave the client waiting
                    _crashed(error)
                    return ("error", {"status": 500, "message": "the answer failed"})
                finally:
                    otel_context.detach(token)

            async def run() -> None:
                async with send:
                    outcome = await anyio.to_thread.run_sync(work)
                    if outcome is not None:
                        await send.send(outcome)

            async def watch(tasks: anyio.abc.TaskGroup) -> None:
                # Usually the server cancels this stream when the client leaves, which closes
                # `receive` and makes the worker's next stage fail. Depending on the ASGI
                # version, Starlette may notice only when a write fails, after the next stage
                # has started: so also ask the connection a few times a second.
                while not await http.is_disconnected():
                    await anyio.sleep(0.2)
                gone.set()
                tasks.cancel_scope.cancel()

            try:
                async with anyio.create_task_group() as tasks:
                    tasks.start_soon(run)
                    tasks.start_soon(watch, tasks)
                    async with receive:
                        async for kind, data in receive:
                            yield f"event: {kind}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                    tasks.cancel_scope.cancel()  # the answer is out: stop watching
            finally:
                gone.set()  # whatever ended the stream, the worker stops at its next stage

        # no-transform: proxies (Caddy's compression) must pass the events on as they come
        headers = {"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"}
        return StreamingResponse(stream(), media_type="text/event-stream", headers=headers)

    def _traced_ask(
        request: AskRequest,
        maintainer: bool,
        progress: Callable[[str], None] | None = None,
        top: Span | None = None,
        user: User | None = None,
        guest: str | None = None,
        via: str = "http",
    ) -> AskResponse:
        """`via`: how the question came, http (the site, /ask) or mcp (an assistant).
        `top`: the HTTP request's own span, the first row of the trace. It gets the
        conversation and user as the other spans do, and, for the maintainer's own question
        only, the question and the answer, so a list of traces shows them. `user`: the
        signed-in person asking, if any: with a store, their conversation is kept. `guest`:
        the address a question without an account came from: counted by it, and it goes
        no further than that count (not to a trace, a log or the answer)."""
        as_of = request.as_of or today()
        asked_at = datetime.now(UTC)
        # Where the question is kept. A refusal (not the person's conversation, a full one,
        # the database away) is raised further down, inside the trace, so that it is
        # labelled and counted like any other question that got no answer.
        thread, refused = None, None
        try:
            # An assistant's question is not one of the person's conversations on the site.
            thread = _thread(request, user) if via == "http" else None
        except HTTPException as error:
            refused = error
        # Counted against the person's day before any model is called, and given back if
        # the service then fails them (permitnav.quota).
        counted = None  # the day it was counted on
        left = None  # without an account: how many more the address may ask today
        if refused is None and guest is not None:
            refused, counted, left = _guests_limit(guest)
        elif refused is None:
            refused, counted = _over_limit(user)
        # A refusal of ours (not their conversation, their own limit): no error of the service.
        declined = refused is not None and refused.status_code < 500
        # Whose question it is, as a label and never as a person: the maintainer's own, an
        # account made for testing, an account, somebody without one, or the shared access token.
        traffic = (
            "maintainer"
            if maintainer
            else "guest"
            if guest is not None
            else "token"
            if user is None
            else "test"
            if user.is_test
            else "account"
        )
        # A stored conversation is called by a name made from its id (see session_name);
        # a browser's own conversation by the random id the browser made for it.
        session = request.conversation
        if thread is not None and auth is not None:
            session = conversations.session_name(auth.secret, thread.id)
        # The maintainer's own question is recorded with its text; nobody else's is.
        with (
            tracing.request(
                full=maintainer,
                session=session,
                user="maintainer" if maintainer else None,
            ),
            tracing.span(
                "ask",
                "span",
                **{
                    "langfuse.trace.name": "ask",
                    "langfuse.environment": os.environ.get("PERMITNAV_ENV", "development"),
                    "permitnav.question_chars": len(request.question),
                    # How many earlier questions the answer is built with, never what.
                    "permitnav.history_turns": len(
                        thread.history if thread is not None else request.history
                    ),
                    "permitnav.streamed": progress is not None,
                    "permitnav.via": via,
                },
            ) as current,
        ):
            if top is not None:
                tracing.label(top)
                tracing.text(top, input=request.question)
            if thread is not None and not thread.new and store is not None:
                # Whatever comes of the question, its record carries the stored
                # conversation's label: noted, so that it is deleted when the conversation
                # is. (A first question's label is made from an id that exists nowhere
                # unless its answer is stored, and then the answer names the record.)
                try:
                    store.traced(thread.id, tracing.trace_id(current))
                except Exception as error:
                    log.error(
                        "a question's record not noted with its conversation: %s",
                        type(error).__name__,
                    )

            def describe(kind: str, judge: str | None = None) -> None:
                """What the question came to, as a tag to filter traces by (a description,
                not a score), and what became of the live judge for it."""
                for one in (current, top):
                    if one is not None:
                        tracing.tag(one, f"kind:{kind}", f"traffic:{traffic}")
                if judge:
                    current.set_attribute("permitnav.judge", judge)

            try:
                if refused is not None:
                    unavailable = refused.status_code >= 500
                    describe("error" if unavailable else "declined")
                    if unavailable:  # an outage must not look like a day without questions
                        try:
                            state["service"].record_failure(tracing.trace_id(current))
                        except Exception as failure:
                            log.error(
                                "failure not recorded for online evals: %s",
                                type(failure).__name__,
                            )
                    raise refused
                try:
                    response = _ask(
                        request,
                        as_of,
                        progress,
                        tracing.trace_id(current),
                        describe,
                        thread,
                        asked_at,
                    )
                except (ClientGone, anyio.BrokenResourceError, anyio.ClosedResourceError):
                    raise  # the person left while it was being written: it was theirs to use
                except Unusable:
                    # The model answered, more than once, and we could not use it: paid for,
                    # and a question written to break the reply must not be asked for free.
                    raise
                except Exception:
                    if counted is not None:
                        try:  # we failed before an answer was made: not one of their day's
                            if guest is not None and guests is not None:
                                guests.give_back(guest, counted)
                            elif quota is not None and user is not None:
                                quota.give_back(user.id, counted)
                        except Exception as failure:
                            log.error("question not given back: %s", type(failure).__name__)
                    raise
            except HTTPException as error:
                if top is not None:
                    # Our own fixed wording (never a provider's message): so a question that
                    # got no answer does not look like one with an empty answer, also when
                    # streamed, where the HTTP status stays 200.
                    tracing.text(top, output={"error": error.status_code, "detail": error.detail})
                    if top.is_recording():
                        # A person at their own limit is not something that went wrong.
                        level = "WARNING" if declined else "ERROR"
                        top.set_attribute("langfuse.observation.level", level)
                raise
            except Exception:
                if top is not None:  # a crash: the same, with the wording the person gets
                    tracing.text(top, output={"error": 500, "detail": "the answer failed"})
                    if top.is_recording():
                        top.set_attribute("langfuse.observation.level", "ERROR")
                raise
            response.recorded = maintainer
            response.guest_left = left
            current.set_attribute("permitnav.kind", response.kind)
            if top is not None:
                tracing.text(top, output=response.text)
            return response

    def _ask(
        request: AskRequest,
        as_of: date,
        progress: Callable[[str], None] | None,
        trace_id: str | None,
        describe: Callable[..., None],
        thread: Thread | None = None,
        asked_at: datetime | None = None,
    ) -> AskResponse:
        from permitnav.llm.port import LLMError
        from permitnav.spend import SpendCapReached

        # A stored conversation's earlier questions are the stored ones.
        history = thread.history if thread is not None else request.history
        try:
            answer = state["service"].answer(request.question, as_of, history, progress)
        except SpendCapReached as reached:
            # Usually a leaked access token: an error in the log, a plain message to the person.
            log.error("question declined: %s", reached)
            describe("declined")
            raise HTTPException(status_code=429, detail=SPEND_CAP_MESSAGE) from reached
        except LLMError as error:
            # The provider's message can carry account or billing details: logged, not returned.
            log.error("model call failed: %s", _first_part(error))
            describe("error")
            try:
                state["service"].record_failure(trace_id)
            except Exception as failure:
                log.error("failure not recorded for online evals: %s", type(failure).__name__)
            raise HTTPException(status_code=502, detail="model call failed") from error
        except (ClientGone, anyio.BrokenResourceError, anyio.ClosedResourceError):
            raise  # the person left: not a failure of the answer
        except Exception as error:
            # Anything else (the database, the search): the person gets an error page, and
            # the question is counted as one without an answer, or an outage would show as
            # a day of nothing but valid outputs.
            describe("error")
            try:
                state["service"].record_failure(trace_id)
            except Exception as failure:
                log.error("failure not recorded for online evals: %s", type(failure).__name__)
            raise error
        # Stored before the judge is asked: its judgement is kept with the stored answer.
        kept = None  # the stored answer's id
        if thread is not None and store is not None and answer.kind != "failed":
            try:
                kept = store.save(
                    thread,
                    request.question,
                    answer,
                    as_of,
                    trace_id,
                    state.get("version"),
                    state.get("release"),
                    asked_at,
                    request.as_of,  # only a date the person chose
                )
            except Exception as error:  # the answer is still shown; the page says it is not kept
                log.error("answer not stored: %s at %s", type(error).__name__, _place(error))
        judge = None
        try:  # counts, scores, perhaps the live judge: never worth losing the answer over
            judge = state["service"].record(answer, request.question, history, trace_id)
        except Exception as error:
            log.error("answer not recorded for online evals: %s", type(error).__name__)
        describe(answer.kind, judge if isinstance(judge, str) else None)
        if answer.kind == "failed":  # unreadable, cut off or without an answer, even when re-asked
            # The reason, never the reply's text (it can repeat the question).
            log.error("answer failed: %s", answer.problem or "the reply could not be read")
            raise Unusable(status_code=502, detail="the model's reply could not be read")
        if answer.other_language:  # shown all the same; counted here (no text, no question)
            log.warning("answer in another language than the question")
        if answer.recovered:  # an ordinary answer; counted so the recovery can be watched
            log.warning("answer read from a reply that was not valid JSON")
        response = to_response(answer, as_of)
        response.trace_id = trace_id
        if thread is not None and kept is not None:
            response.conversation_id, response.message_id = thread.id, kept
        return response

    def _over_limit(user: User | None) -> tuple[HTTPException | None, date | None]:
        """Whether a signed-in person may ask now: the refusal when they have asked as much,
        or as fast, as one may (else None), and the day the question was counted on when
        it was. An access token is nobody in particular and the maintainer's own account
        is not limited: neither is counted."""
        if quota is None or user is None or user.maintainer:
            return None, None
        try:
            taken = quota.take(user.id)
        except Exception as error:
            _crashed(error)
            return HTTPException(status_code=503, detail="try again in a moment"), None
        if not isinstance(taken, str):
            return None, taken
        said = TOO_FAST if taken == "burst" else USER_DAILY_LIMIT
        return HTTPException(status_code=429, detail=said), None

    def _guests_limit(
        address: str,
    ) -> tuple[HTTPException | None, date | None, int | None]:
        """Whether a question without an account may be asked now from this address: the
        refusal when it may not (else None), and when it was counted, the day it was
        counted on and how many the address has left."""
        assert guests is not None  # `asker` lets nobody through as a guest without it
        try:
            taken = guests.take(address)
        except Exception as error:
            _crashed(error)
            return HTTPException(status_code=503, detail="try again in a moment"), None, None
        if not isinstance(taken, str):
            return None, taken[0], taken[1]
        said = {"burst": TOO_FAST, "day": GUEST_DAILY_LIMIT}.get(taken, GUESTS_FULL)
        return HTTPException(status_code=429, detail=said), None, None

    def _thread(request: AskRequest, user: User | None) -> Thread | None:
        """Where a signed-in person's question is kept (None: nowhere). A conversation that
        is not theirs is refused before anything is asked of a model."""
        if store is None or user is None:
            return None
        try:
            return store.thread(user.id, request.conversation_id, request.turns_seen)
        except conversations.Changed:
            raise HTTPException(status_code=409, detail=CHANGED_CONVERSATION) from None
        except conversations.NotFound:
            raise HTTPException(status_code=404, detail=NO_CONVERSATION) from None
        except conversations.Full:
            raise HTTPException(status_code=409, detail=FULL_CONVERSATION) from None
        except conversations.TooMany:
            raise HTTPException(status_code=409, detail=TOO_MANY_CONVERSATIONS) from None
        except Exception as error:
            _crashed(error)
            raise HTTPException(status_code=503, detail="try again in a moment") from None

    if mcp is None:
        mcp = mcp_enabled()
    if mcp:
        try:
            import mcp as _sdk  # noqa: F401  (the `mcp` extra)
        except ImportError:
            raise RuntimeError("MCP_ENABLED is set and the `mcp` extra is not installed") from None

    class _InApp:
        """The MCP tools' Backend (permitnav.mcp_server) inside this app: the same answers,
        sources, ways in and limits as `/ask` and `/source`. Who is asking is what
        `_McpGate` found for the request the call came in. A signed-in person's questions
        come out of their own day (USER_DAILY_QUESTIONS), as on the site.

        Each call runs in a trace of its own (a new root, not the HTTP request's): the
        sampler keeps question traces and drops other requests' (tracing.keep_trace), and
        an MCP request says only once its body is read whether it is a question. At most
        MCP_AT_ONCE calls run at once; one more is refused, not queued."""

        async def _run(self, work: Callable[[], Any]) -> Any:
            from mcp.server.mcpserver.exceptions import ToolError

            busy: anyio.CapacityLimiter = state["mcp_busy"]
            try:
                busy.acquire_nowait()
            except anyio.WouldBlock:
                raise ToolError(MCP_BUSY) from None
            try:
                return await anyio.to_thread.run_sync(work)
            finally:
                busy.release()

        def _within(self, who: McpCaller, limiter: Limiter, for_token: Limiter | None) -> bool:
            """Counted per account, and for the access token's callers together; the
            maintainer's own and local use are not."""
            if who.user is not None and not who.maintainer:
                return limiter.allow(f"user:{who.user.id}")
            if who.token:
                return (for_token or limiter).allow("token")
            return True

        async def ask(
            self, question: str, as_of: date | None, caller: Any = None
        ) -> dict[str, Any]:
            from mcp.server.mcpserver.exceptions import ToolError
            from pydantic import ValidationError

            who = _mcp_caller(caller)
            try:
                request = AskRequest(question=question, as_of=as_of)
            except ValidationError:
                raise ToolError(f"a question is 1 to {MAX_QUESTION_CHARS} characters") from None

            def work() -> AskResponse:
                token = otel_context.attach(otel_context.Context())
                try:
                    return _traced_ask(
                        request, who.maintainer, None, None, who.user, None, via="mcp"
                    )
                finally:
                    otel_context.detach(token)

            try:
                response = await self._run(work)
            except HTTPException as error:  # our own fixed wording, as /ask returns it
                raise ToolError(str(error.detail)) from None
            except ToolError:
                raise
            except Exception as error:
                _crashed(error)
                raise ToolError("the answer failed") from None
            return response.model_dump(mode="json")

        async def search(
            self, query: str, as_of: date | None, caller: Any = None
        ) -> list[dict[str, Any]]:
            """The sources without the answer: no answer model, so not one of the day's
            questions; limited by the hour instead (MCP_SEARCHES)."""
            from mcp.server.mcpserver.exceptions import ToolError

            from permitnav.spend import SpendCapReached

            who = _mcp_caller(caller)
            query = query.replace("\x00", "").strip()
            if not query or len(query) > MAX_QUESTION_CHARS:
                raise ToolError(f"a search is 1 to {MAX_QUESTION_CHARS} characters")
            if not self._within(who, mcp_searches, mcp_token_searches):
                raise ToolError(TOO_MANY_SEARCHES)
            day = as_of or today()

            def work() -> list[dict[str, Any]]:
                token = otel_context.attach(otel_context.Context())
                try:
                    with tracing.request(full=who.maintainer, user=None, session=None):
                        return state["service"].search(query, day)
                finally:
                    otel_context.detach(token)

            try:
                return await self._run(work)
            except SpendCapReached as reached:
                log.error("search declined: %s", reached)
                raise ToolError(SPEND_CAP_MESSAGE) from None
            except ToolError:
                raise
            except Exception as error:
                _crashed(error)
                raise ToolError("the search failed") from None

        async def source(self, version_id: int, caller: Any = None) -> dict[str, Any]:
            from mcp.server.mcpserver.exceptions import ToolError

            who = _mcp_caller(caller)
            if not self._within(who, mcp_fetches, None):
                raise ToolError(TOO_MANY_FETCHES)
            try:
                found = await self._run(lambda: state["service"].source(version_id))
            except ToolError:
                raise
            except Exception as error:
                _crashed(error)
                raise ToolError("the source failed") from None
            if found is None:
                raise ToolError("no such source")
            return SourceOut(**found).model_dump()

    grants = None  # OAuth for MCP: where there are accounts to sign in to
    if mcp and auth is not None:
        from permitnav.mcp_oauth import Grants

        grants = Grants(auth)

    def mcp_way_in(http: Request) -> McpCaller:
        """Who an MCP request is, or the refusal.

        First, a request a browser sent from another site is refused, token or not (MCP's
        transport rule: Origin is validated on every request, against DNS rebinding); an
        assistant's own requests carry no Origin. Then a token: API_TOKEN or
        MAINTAINER_TOKEN as everywhere, or an assistant's OAuth token for a signed-in
        person (permitnav.mcp_oauth). Without one, a 401 that says where to sign in
        (RFC 9728), which is what makes an assistant start the sign-in. Never a session
        cookie: an assistant has none, and a cookie is what another site's page would
        spend."""
        origin = http.headers.get("origin")
        ours = auth.origin if auth is not None else None
        if origin is not None and origin != ours:
            raise HTTPException(status_code=403, detail="not from this site")
        scheme, _, given = (http.headers.get("authorization") or "").strip().partition(" ")
        given = given.strip() if scheme.lower() == "bearer" else ""
        if given:
            maintainer, expected = state["maintainer"], state["token"]
            is_maintainer = maintainer is not None and hmac.compare_digest(
                given.encode(), maintainer.encode()
            )
            is_user = expected is not None and hmac.compare_digest(
                given.encode(), expected.encode()
            )
            if is_user or is_maintainer:
                return McpCaller(maintainer=is_maintainer, token=is_user)
            user = grants.user(given) if grants is not None else None
            if user is not None:
                return McpCaller(maintainer=user.maintainer, user=user)
            raise _sign_in_first(invalid=True)
        if auth is None and state["token"] is None and state["maintainer"] is None:
            return McpCaller()  # local use without tokens, allowed at startup
        raise _sign_in_first()

    def _sign_in_first(invalid: bool = False) -> HTTPException:
        challenge = grants.challenge(invalid) if grants is not None else "Bearer"
        return HTTPException(
            status_code=401,
            detail="missing or wrong token",
            headers={"WWW-Authenticate": challenge},
        )

    if mcp:
        from starlette.routing import Route

        # The SDK says every call's start and end at INFO: nothing anybody reads.
        if logging.getLogger("mcp").level == logging.NOTSET:
            logging.getLogger("mcp").setLevel(logging.WARNING)

        app.router.routes.append(
            Route(MCP_PATH, _McpGate(mcp_way_in, state), methods=["GET", "POST", "DELETE"])
        )
        if grants is not None:
            from permitnav import mcp_oauth

            mcp_oauth.add_routes(app, grants)

    built = bool(web_dir) and os.path.isfile(os.path.join(web_dir or "", "index.html"))
    add_routes(
        app,
        auth,
        os.path.join(web_dir or "", "index.html") if built else None,
        conversations=store is not None,
        # Claimed only for a list kept where the database's disk and backups do not reach.
        ledger=ledger is not None and ledger.external,
        tokens=lambda: state["token"] is not None or state["maintainer"] is not None,
        maintainer_token=lambda: state["maintainer"] is not None,
        daily_questions=quota.daily if quota is not None else None,
        guest_questions=guests.daily if guests is not None else None,
        mcp=bool(mcp),
    )

    # The chat UI (phase 6), when built: the page, its icon and /assets only, by GET, so
    # every other path still gets the API's 404 or trailing-slash redirect. The page holds no
    # secret; it asks for the access token and sends it with each request.
    if web_dir and os.path.isfile(os.path.join(web_dir, "index.html")):
        from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, Response
        from fastapi.staticfiles import StaticFiles

        from permitnav import site

        with open(os.path.join(web_dir, "index.html"), encoding="utf-8") as built_page:
            index = built_page.read()
        # The site's public address, where it is the public one (with accounts): what search
        # engines and link previews are given depends on it (permitnav.site).
        origin = auth.identity.public_url if auth is not None else None
        fresh = {"Cache-Control": "no-cache"}
        # The public pages and files answer HEAD as well as GET: link-preview and monitoring
        # tools ask with it, and take a 405 for a broken link.

        @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
        def page() -> HTMLResponse:
            return HTMLResponse(site.page(index, "/", origin), headers=fresh)

        @app.api_route("/privacy", methods=["GET", "HEAD"], include_in_schema=False)
        def privacy_page() -> HTMLResponse:
            """The privacy notice and terms: the same page, which shows the notice at this
            address. Open to everyone, signed in or not."""
            return HTMLResponse(site.page(index, "/privacy", origin), headers=fresh)

        entries = faq.load()

        @app.api_route(faq.PATH, methods=["GET", "HEAD"], include_in_schema=False)
        def faq_page() -> HTMLResponse:
            """Common questions, answered by a person against their sources (permitnav.faq):
            the whole page in the HTML, without the app's script. Open to everyone."""
            marked = faq_review(entries) if faq_review is not None else {}
            return HTMLResponse(
                site.page(index, faq.PATH, origin, faq.body(entries, marked)), headers=fresh
            )

        # A page's address with a slash at the end goes to the page in one step, by a
        # relative address. The framework's own redirect names the address it was asked for,
        # which behind the proxy is http://, and the proxy then sends it on to https://.
        # Each route is made by a function that takes nothing from the request: a default
        # parameter would become a query parameter, and `?to=https://…` an open redirect.
        def redirect_to(target: str) -> Callable[[], RedirectResponse]:
            def to_page() -> RedirectResponse:
                return RedirectResponse(target, status_code=308)

            return to_page

        for page_path in ("/privacy", faq.PATH, "/account"):
            app.add_api_route(
                page_path + "/",
                redirect_to(page_path),
                methods=["GET", "HEAD"],
                include_in_schema=False,
            )

        @app.api_route("/account", methods=["GET", "HEAD"], include_in_schema=False)
        def account_page() -> HTMLResponse:
            """A person's own account (a copy of their data, deleting it): the same page,
            which asks the server who is signed in before it shows anything."""
            return HTMLResponse(site.page(index, "/account", origin), headers=fresh)

        @app.api_route("/robots.txt", methods=["GET", "HEAD"], include_in_schema=False)
        def robots() -> PlainTextResponse:
            return PlainTextResponse(site.robots(origin))

        if origin is not None:

            @app.api_route("/sitemap.xml", methods=["GET", "HEAD"], include_in_schema=False)
            def sitemap() -> Response:
                return Response(site.sitemap(origin), media_type="application/xml")

        # The icon, and the picture in link previews: each a fixed file, by a route that takes
        # nothing from the request (no parameter a visitor could set to name another file).
        icon = os.path.join(web_dir, "favicon.svg")
        if os.path.isfile(icon):

            @app.api_route("/favicon.svg", methods=["GET", "HEAD"], include_in_schema=False)
            def favicon() -> FileResponse:
                return FileResponse(icon)

        picture = os.path.join(web_dir, "og.png")
        if os.path.isfile(picture):

            @app.api_route("/og.png", methods=["GET", "HEAD"], include_in_schema=False)
            def preview_picture() -> FileResponse:
                return FileResponse(picture, media_type="image/png")

        assets = os.path.join(web_dir, "assets")
        if os.path.isdir(assets):
            app.mount("/assets", StaticFiles(directory=assets), name="assets")
    return app


def __getattr__(name: str) -> FastAPI:
    """`uvicorn permitnav.api:app` builds the app on first access, not at import (tests
    import this module without the environment)."""
    if name == "app":
        return create_app()
    raise AttributeError(name)
