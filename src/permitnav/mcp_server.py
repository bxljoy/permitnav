"""PermitNav over MCP at `/mcp` on the API (Streamable HTTP), where MCP_ENABLED=1. The
assistant is a language model already, so the main tools give it the sources to answer from:

- `search(query, as_of?)`: the sources an answer would be written from (the retrieval and
  context of /ask), with dates and links; no answer model is called.
- `fetch(id)`: one source's full wording (as /source).
- `ask(question, as_of?)`: PermitNav's own checked answer (as /ask), one of the day's questions.

`search` and `fetch` have the shape ChatGPT's connectors ask for. The SDK checks who calls
(`Hosted.running`): API_TOKEN, MAINTAINER_TOKEN or, with accounts, an OAuth token for a
signed-in person (permitnav.mcp_oauth), and with accounts this site's Host and Origin only.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import date
from typing import Annotated, Any
from urllib.parse import urlparse

import anyio
from fastapi import FastAPI, HTTPException
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp_types import ToolAnnotations
from opentelemetry import context as otel_context
from pydantic import BaseModel, Field
from starlette.routing import Route

from permitnav.agent.intake import MAX_QUESTION_CHARS
from permitnav.answering.context import today
from permitnav.auth.routes import Auth, Limiter
from permitnav.auth.sessions import User

# Searches and sources opened in so many seconds, per account and for the access token's
# callers together (the maintainer's own are not limited): a search calls no answer model,
# but takes the server's CPU and, for an English one, a translation call.
LOOKUPS = (300, 3600.0)
TOO_MANY = "You have searched or opened as much as one can in an hour. Try again later."
# Searches in a day, per account (and for the access token's callers together), and for all
# of them together: each English search is a paid translation, and the day's spending cap is
# the whole site's, so searches alone must never use it up (an hour's limit allows 7,200 a
# day). At about $0.0001 a translation, the shared limit spends about $0.30 at most.
SEARCHES_PER_DAY = (200, 86400.0)
SEARCHES_ALL = (3000, 86400.0)
TOO_MANY_TODAY = "You have searched as much as one can in a day. Try again tomorrow."
ALL_USED = "PermitNav's searches for assistants are used up for today. Try again tomorrow."
# MCP calls at once: each holds a worker thread, and the site's own questions need theirs.
MCP_AT_ONCE = 4
BUSY = "PermitNav is busy just now. Try again in a moment."
SCOPE = "mcp"

INSTRUCTIONS = """\
PermitNav holds Swedish law (the Aliens Act and Ordinance, the Citizenship Act and its \
ordinances), Migrationsverket's guidance and Migration Court of Appeal rulings on work \
permits (incl. the EU Blue Card), family members of work-permit holders, permanent \
residence, EU long-term resident status and Swedish citizenship. Asylum, protection status \
and deportation are out of scope.

Use `search` with a self-contained question or topic (in English or Swedish; name the \
section, e.g. "5 kap. 3 § utlänningslagen", when you know it) and the date the rules should \
apply on, if not today. Search again with other words when the results do not settle the \
question. Use `fetch` for a source's full text. Each result's `dates` says when that wording \
applies (law) or when the page was seen (Migrationsverket): rules change, so say which date \
your answer holds for.

When you answer from these sources: cite each claim with the source's title and url, quote \
the Swedish wording that supports it with your own translation marked as unofficial, and \
say plainly when the sources do not settle the question instead of filling the gap. Use \
`ask` instead when the user wants PermitNav's own checked answer. PermitNav is not legal \
advice: say so, and point to Migrationsverket (https://www.migrationsverket.se) for the \
user's own case."""


class SearchResult(BaseModel):
    id: str = Field(description="The wording's id: what `fetch` takes.")
    title: str
    url: str
    authority: str = Field(description="law | ordinance | web_page | ruling | position_paper")
    dates: str = Field(description="When this wording applies, or when the page was seen.")
    role: str = Field(
        description="retrieved (a match), transitional (a transitional provision of a match),"
        " older_wording (the wording such a provision keeps in force), referenced"
        " (a section a match names) or applied_wording (the wording a ruling applied,"
        " no longer in force)."
    )
    text: str = Field(description="The source's own words, in Swedish (or English pages).")


class SearchResults(BaseModel):
    results: list[SearchResult]
    as_of: date = Field(description="The date the wordings were chosen for.")


class Document(BaseModel):
    id: str
    title: str
    text: str
    url: str
    metadata: dict[str, str]


# What an assistant is given of an AskResponse: the answer, not the site's own bookkeeping.
ANSWER_FIELDS = ("kind", "text", "citations", "credits", "as_of", "notice", "understood_as")


AsOf = Annotated[
    date | None,
    Field(description="The date the rules should apply on (YYYY-MM-DD); default today."),
]


class _Static:
    """Token checking without accounts (no OAuth): the two tokens only."""

    def __init__(self, check: Callable[[str], AccessToken | None]) -> None:
        self.check = check

    async def verify_token(self, token: str) -> AccessToken | None:
        return self.check(token)


def _away_is_503(app: Any) -> None:
    """The SDK's authentication middleware answers every AuthenticationError with a 400.
    Sign-ins that cannot be checked just now (mcp_oauth.SignInsAway: the database away,
    sign-ins paused) are a 503 instead, which a client retries, instead of a client error
    that could make it drop the connector. Set before the app's first request builds its
    middleware."""
    from starlette.middleware.authentication import AuthenticationMiddleware
    from starlette.responses import PlainTextResponse

    from permitnav.mcp_oauth import SignInsAway

    def on_error(conn: Any, error: Exception) -> Any:
        if isinstance(error, SignInsAway):
            return PlainTextResponse(str(error), 503, {"Retry-After": "30"})
        return AuthenticationMiddleware.default_on_error(conn, error)

    for middleware in getattr(app, "user_middleware", []):
        if middleware.cls is AuthenticationMiddleware:
            middleware.kwargs["on_error"] = on_error


class _Delegate:
    """A route of the API handing the request to this start's MCP app."""

    def __init__(self, hosted: Hosted) -> None:
        self.hosted = hosted

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        served = self.hosted.served
        if served is None:
            raise HTTPException(status_code=503, detail="starting")
        await served(scope, receive, send)


class Hosted:
    """MCP on the API. `ask`, `search` and `source` are the API's own (run in a worker
    thread; an HTTPException is a refusal in the API's words); `tokens`: API_TOKEN and
    MAINTAINER_TOKEN as the API read them at its start."""

    def __init__(
        self,
        app: FastAPI,
        auth: Auth | None,
        ask: Callable[[str, date | None, User | None, bool], dict[str, Any]],
        search: Callable[[str, date], list[dict[str, Any]]],
        source: Callable[[int], dict[str, Any] | None],
        tokens: Callable[[], tuple[str | None, str | None]],
        crashed: Callable[[BaseException], None],
    ) -> None:
        self.auth, self._ask, self._search, self._source = auth, ask, search, source
        self.tokens, self.crashed = tokens, crashed
        self.served: Any = None
        self.lookups = Limiter(*LOOKUPS)
        self.searches = Limiter(*SEARCHES_PER_DAY)
        self.all_searches = Limiter(*SEARCHES_ALL)
        self.grants = None
        paths = ["/mcp"]
        if auth is not None:
            from permitnav import mcp_oauth

            self.grants = mcp_oauth.Grants(auth, self.static)
            mcp_oauth.add_consent_routes(app, self.grants)
            paths += mcp_oauth.SDK_PATHS
        for path in paths:
            app.router.routes.append(Route(path, _Delegate(self)))

    # --- who is asking ---------------------------------------------------------------------

    def static(self, given: str) -> AccessToken | None:
        """API_TOKEN or MAINTAINER_TOKEN, as everywhere."""
        import hmac

        def same(expected: str | None) -> bool:
            return expected is not None and hmac.compare_digest(given.encode(), expected.encode())

        api, maintainer = self.tokens()
        is_api, is_maintainer = same(api), same(maintainer)  # both: the time says nothing
        if not (is_api or is_maintainer):
            return None
        kind = "maintainer" if is_maintainer else "token"
        resource = self.grants.resource if self.grants else None
        return AccessToken(
            token=given, client_id=kind, scopes=[SCOPE], resource=resource, claims={"kind": kind}
        )

    @staticmethod
    def _who(ctx: Context) -> tuple[User | None, bool, str | None]:
        """The person (an OAuth token), whether it is the maintainer, and the key their
        searches are counted under (None: not counted)."""
        try:
            request = ctx.request_context.request
        except (ValueError, LookupError, RuntimeError):
            request = None
        signed = getattr(request, "scope", {}).get("user")  # the SDK's auth middleware's
        token = getattr(signed, "access_token", None)
        claims = (token.claims if token else None) or {}
        if claims.get("kind") == "user":
            said = claims["user"]
            user = User(uuid.UUID(said["id"]), said["email"], said["role"], said["is_test"])
            return user, user.maintainer, None if user.maintainer else f"user:{user.id}"
        if claims.get("kind") == "token":
            return None, False, "token"
        return None, claims.get("kind") == "maintainer", None  # the maintainer, or local use

    # --- running the API's own calls ----------------------------------------------------

    async def _run(self, work: Callable[[], Any], failed: str) -> Any:
        """In a worker thread, in a trace of its own (the sampler drops the HTTP request's:
        tracing.keep_trace), at most MCP_AT_ONCE at once; refusals become tool errors."""
        try:
            self.busy.acquire_nowait()
        except anyio.WouldBlock:
            raise ToolError(BUSY) from None

        def traced() -> Any:
            token = otel_context.attach(otel_context.Context())
            try:
                return work()
            finally:
                otel_context.detach(token)

        try:
            return await anyio.to_thread.run_sync(traced)
        except HTTPException as refused:  # the API's own fixed wording
            raise ToolError(str(refused.detail)) from None
        except Exception as error:  # a ValidationError too: the question was checked before
            self.crashed(error)
            raise ToolError(failed) from None
        finally:
            self.busy.release()

    def _counted(self, key: str | None, search: bool = False) -> None:
        """Count a lookup by the hour, and a search also by the day, the caller's own and all
        callers' together. Not counted (None): the maintainer."""
        if key is None:
            return
        if not self.lookups.allow(key):
            raise ToolError(TOO_MANY)
        if not search:
            return
        if self.all_searches.full("all"):  # looked at first: a refused search is not counted
            raise ToolError(ALL_USED)
        if not self.searches.allow(key):
            raise ToolError(TOO_MANY_TODAY)
        self.all_searches.allow("all")

    async def ask(self, ctx: Context, question: str, as_of: date | None) -> dict[str, Any]:
        # Checked here as /ask's model checks it, so that a ValidationError from the answer
        # itself is a crash (logged), not a question of the wrong length.
        question = question.replace("\x00", "").strip()
        if not question or len(question) > MAX_QUESTION_CHARS:
            raise ToolError(f"a question is 1 to {MAX_QUESTION_CHARS} characters")
        user, maintainer, _ = self._who(ctx)
        return await self._run(
            lambda: self._ask(question, as_of, user, maintainer), "the answer failed"
        )

    async def search(self, ctx: Context, query: str, day: date) -> list[dict[str, Any]]:
        query = query.replace("\x00", "").strip()
        if not query or len(query) > MAX_QUESTION_CHARS:
            raise ToolError(f"a search is 1 to {MAX_QUESTION_CHARS} characters")
        self._counted(self._who(ctx)[2], search=True)
        return await self._run(lambda: self._search(query, day), "the search failed")

    async def source(self, ctx: Context, version_id: int) -> dict[str, Any]:
        self._counted(self._who(ctx)[2])
        found = await self._run(lambda: self._source(version_id), "the source failed")
        if found is None:
            raise ToolError("no such source")
        return found

    # --- the server ------------------------------------------------------------------------

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """A new MCP server for each start of the API: its session manager runs once."""
        self.busy = anyio.CapacityLimiter(MCP_AT_ONCE)
        if self.grants is not None:
            from permitnav.mcp_oauth import url

            origin = self.grants.auth.origin
            auth = AuthSettings(
                issuer_url=url(origin),
                resource_server_url=url(self.grants.resource),
                required_scopes=[SCOPE],
                validate_token_resource=True,  # RFC 8707: tokens for this /mcp only
                client_registration_options=ClientRegistrationOptions(
                    enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
                ),
                revocation_options=RevocationOptions(enabled=False),
            )
            server = self.create(auth, auth_server_provider=self.grants)
            security = TransportSecuritySettings(  # this site only: Host and Origin
                allowed_hosts=[urlparse(origin).netloc], allowed_origins=[origin]
            )
        else:  # no accounts: tokens only, and no site of whose pages a browser could be on
            api, maintainer = self.tokens()
            if api is None and maintainer is None:  # local use without tokens: localhost only
                server, security = self.create(None), None
            else:
                from permitnav.mcp_oauth import url

                # The SDK checks tokens only with auth settings; there is no issuer here.
                placeholder = AuthSettings(
                    issuer_url=url("http://localhost"),
                    resource_server_url=None,
                    required_scopes=[SCOPE],
                )
                server = self.create(placeholder, token_verifier=_Static(self.static))
                security = TransportSecuritySettings(enable_dns_rebinding_protection=False)
        self.served = server.streamable_http_app(
            json_response=True,  # one reply per call: nothing for Caddy to buffer
            stateless_http=True,  # no sessions to keep: each call says who it is
            transport_security=security,
        )
        _away_is_503(self.served)
        async with server.session_manager.run():
            yield
        self.served = None

    def create(self, auth: AuthSettings | None, **kwargs: Any) -> MCPServer:
        server = MCPServer(
            name="permitnav",
            title="PermitNav",
            description="Swedish work-permit, residence and citizenship rules: dated sources"
            " and cited answers.",
            instructions=INSTRUCTIONS,
            website_url="https://permitnav.pixel-evolve.com",
            auth=auth,
            **kwargs,
        )
        read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)
        self.tools(server, read_only)
        return server

    def tools(self, server: MCPServer, read_only: ToolAnnotations) -> None:
        @server.tool(title="Search Swedish permit and citizenship rules", annotations=read_only)
        async def search(
            ctx: Context,
            query: Annotated[
                str,
                Field(description="A self-contained question or topic, in English or Swedish."),
            ],
            as_of: AsOf = None,
        ) -> SearchResults:
            """Find the Swedish law sections, Migrationsverket guidance and Migration Court of
            Appeal rulings on a work-permit, residence or citizenship question, in the wordings
            that apply on the date, with their transitional provisions. Each result has its
            text, dates and link; cite them in your answer. Not legal advice."""
            day = as_of or today()
            found = await self.search(ctx, query, day)
            return SearchResults(
                as_of=day,
                results=[
                    SearchResult(
                        id=str(s["version_id"]),
                        title=s["heading"],
                        url=s["url"],
                        authority=s["authority"],
                        dates=s["dates"],
                        role=s["role"],
                        text=s["text"],
                    )
                    for s in found
                ],
            )

        @server.tool(title="Read a source", annotations=read_only)
        async def fetch(
            ctx: Context,
            id: Annotated[str, Field(description="A result's id, from `search` or `ask`.")],
        ) -> Document:
            """The full text of one source (a law section, a Migrationsverket page section, a
            court ruling part) in the exact wording a search or answer gave, with its dates."""
            if not id.isdigit() or int(id) < 1:
                raise ToolError("no such source")
            found = await self.source(ctx, int(id))
            return Document(
                id=id,
                title=found["heading"],
                text=found["text"],
                url=found["url"],
                metadata={
                    "authority": found["authority"],
                    "dates": found["dates"],
                    "unit": found["unit_id"],
                },
            )

        # JSON text only: the same again as structured content would double every answer.
        @server.tool(
            title="Ask PermitNav for a checked answer",
            annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
            structured_output=False,
        )
        async def ask(
            ctx: Context,
            question: Annotated[
                str,
                Field(
                    description="A self-contained question, in English or Swedish.", min_length=1
                ),
            ],
            as_of: AsOf = None,
        ) -> str:
            """PermitNav's own answer to a work-permit, residence or citizenship question,
            written by its answer model from the sources and checked: every claim cited with an
            exact Swedish quote, an unofficial translation and the date it applies from, or a
            plain "not settled" or "out of scope". Slower than `search`, and limited per day.
            Not legal advice."""
            answer = await self.ask(ctx, question, as_of)
            return json.dumps({k: answer.get(k) for k in ANSWER_FIELDS}, ensure_ascii=False)
