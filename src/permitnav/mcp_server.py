"""PermitNav's MCP tools, served by the API at `/mcp` (MCP's Streamable HTTP transport) where
MCP_ENABLED=1; see permitnav.api. An assistant (Claude, ChatGPT, Cursor, an agent) is
configured with the site's address and nothing to install.

The assistant is a language model already, so the main tools give it the sources and let it
write the answer:

- `search(query, as_of?)`: the sources an answer would be written from (the same retrieval
  and context as /ask: the wordings that apply on the date, their transitional provisions,
  the sections they name), with their dates and links. No answer model is called.
- `fetch(id)`: one source's full wording, by a search result's id (as POST /source).

`search` and `fetch` have the shape ChatGPT's connectors and deep research ask for (a
`results` list of id/title/url; a document of id/title/text/url/metadata), returned as
structured content and as the same JSON in text.

- `ask(question, as_of?)`: PermitNav's own answer (as POST /ask), with its checked citations,
  for when the user wants PermitNav's answer rather than the assistant's. It costs model
  calls, so it counts against the same daily questions as the site.

Each tool runs the same code as the site, behind the same ways in and limits (the API's
Backend). PermitNav is an AI and not legal advice; the instructions say so to the assistant.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Protocol

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import BaseModel, Field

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


class Backend(Protocol):
    """What the tools ask of PermitNav (the API's, in permitnav.api). `caller`: the HTTP
    request the tool call came in (Starlette's), which says who is asking; None when the
    call came some other way. Refusals are raised as the SDK's ToolError."""

    async def ask(self, question: str, as_of: date | None, caller: Any = None) -> dict[str, Any]:
        """An AskResponse, as POST /ask returns it."""
        ...

    async def search(
        self, query: str, as_of: date | None, caller: Any = None
    ) -> list[dict[str, Any]]:
        """Sources as AnswerService.search returns them."""
        ...

    async def source(self, version_id: int, caller: Any = None) -> dict[str, Any]:
        """A wording as POST /source returns it."""
        ...


class SearchResult(BaseModel):
    id: str = Field(description="The wording's id: what `fetch` takes.")
    title: str
    url: str
    authority: str = Field(description="law | ordinance | web_page | ruling | position_paper")
    dates: str = Field(description="When this wording applies, or when the page was seen.")
    role: str = Field(
        description="retrieved (a match), transitional (a transitional provision of a match),"
        " older_wording (the wording such a provision keeps in force) or referenced"
        " (a section a match names)."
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


def format_answer(answer: dict[str, Any]) -> str:
    """The answer as the CLI shows it: text, then each source with its dates, quote and
    translation, then credits and the notice."""
    lines = [f"kind: {answer.get('kind', '?')}"]
    if answer.get("understood_as"):
        lines.append(f"understood as: {answer['understood_as']}")
    situation = answer.get("situation") or {}
    if situation:
        lines.append("situation: " + "; ".join(f"{k}: {v}" for k, v in situation.items()))
    lines += ["", answer.get("text", "").strip()]
    citations = answer.get("citations") or []
    if citations:
        lines += ["", "Sources"]
    for c in citations:
        lines.append(f"[{c['marker']}] {c['heading']}")
        lines.append(f"    {c['dates']} | {c['url']}")
        if c.get("version_id") is not None:
            lines.append(f"    id: {c['version_id']}")
        if c.get("quote"):
            lines.append(f'    "{c["quote"]}"')
        if c.get("translation"):
            lines.append(f"    (unofficial translation: {c['translation']})")
    if answer.get("guest_left") is not None:
        lines += ["", f"Questions left today without an account: {answer['guest_left']}"]
    lines.append("")
    for credit in answer.get("credits") or []:
        lines.append(credit)
    as_of = answer.get("as_of")
    lines.append(f"As of {as_of}. {answer.get('notice', '')}".strip() if as_of else "")
    return "\n".join(lines).rstrip() + "\n"


def _caller(ctx: Context) -> Any:
    """The HTTP request a tool call came in, or None."""
    try:
        return ctx.request_context.request
    except (ValueError, LookupError, RuntimeError):
        return None


AsOf = Annotated[
    date | None,
    Field(description="The date the rules should apply on (YYYY-MM-DD); default today."),
]


def create_server(backend: Backend, today: Any = date.today) -> MCPServer:
    """`today`: the date a search without one is for (Stockholm's, from the API)."""
    server = MCPServer(
        name="permitnav",
        title="PermitNav",
        description="Swedish work-permit, residence and citizenship rules: dated sources and"
        " cited answers.",
        instructions=INSTRUCTIONS,
        website_url="https://permitnav.pixel-evolve.com",
    )
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)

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
        found = await backend.search(query, day, _caller(ctx))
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
        found = await backend.source(int(id), _caller(ctx))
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

    # Text only: an answer to read, and the same again as structured content would double it.
    @server.tool(
        title="Ask PermitNav for a checked answer",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
        structured_output=False,
    )
    async def ask(
        ctx: Context,
        question: Annotated[
            str,
            Field(description="A self-contained question, in English or Swedish.", min_length=1),
        ],
        as_of: AsOf = None,
    ) -> str:
        """PermitNav's own answer to a work-permit, residence or citizenship question,
        written by its answer model from the sources and checked: every claim cited with an
        exact Swedish quote, an unofficial translation and the date it applies from, or a
        plain "not settled" or "out of scope". Slower than `search`, and limited per day.
        Not legal advice."""
        return format_answer(await backend.ask(question, as_of, _caller(ctx)))

    return server
