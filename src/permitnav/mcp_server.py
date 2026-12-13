"""PermitNav's MCP tools, served by the API at `/mcp` (MCP's Streamable HTTP transport) where
MCP_ENABLED=1; see permitnav.api. An assistant (Claude, Cursor, an agent) is configured with
the site's address and nothing to install.

Two tools: `ask` (as POST /ask) and `get_source` (as POST /source: the exact wording a
citation quoted, by its version id). They run the same code as those endpoints, behind the
same ways in and limits (the API's Backend). Each answer carries the same notice the site
shows: PermitNav is an AI and not legal advice.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Protocol

from mcp.server.mcpserver import Context, MCPServer
from mcp_types import ToolAnnotations
from pydantic import Field

INSTRUCTIONS = """\
PermitNav answers questions about Swedish work permits (incl. the EU Blue Card), family \
members of work-permit holders, permanent residence, EU long-term resident status and \
Swedish citizenship, from Swedish law, Migrationsverket's guidance and Migration Court of \
Appeal rulings. Asylum, protection status and deportation are out of scope.

Ask with `ask`; pass earlier questions of the same conversation as `history` so a follow-on \
is understood. Every claim in an answer cites a source as [S1], [S2]...; keep those markers \
and the sources' dates when you relay an answer. Use `get_source` with a citation's \
version_id to read the full wording that was cited. An answer of kind `follow_up` asks the \
user for a detail; `not_settled` means the sources do not settle it; `out_of_scope` means \
PermitNav does not cover it. PermitNav is an AI and not legal advice: say so and point to \
Migrationsverket (https://www.migrationsverket.se)."""


class Backend(Protocol):
    """What the tools ask of PermitNav (the API's, in permitnav.api). `caller`: the HTTP
    request the tool call came in (Starlette's), which says who is asking; None when the
    call came some other way. Refusals are raised as the SDK's ToolError."""

    async def ask(
        self, question: str, as_of: date | None, history: list[str], caller: Any = None
    ) -> dict[str, Any]: ...

    async def source(self, version_id: int, caller: Any = None) -> dict[str, Any]: ...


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
            lines.append(f"    version_id: {c['version_id']}")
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


def format_source(source: dict[str, Any]) -> str:
    return (
        f"{source['heading']}\n{source['authority']} | {source['dates']}\n{source['url']}\n"
        f"unit: {source['unit_id']}\n\n{source['text'].strip()}\n"
    )


def _caller(ctx: Context) -> Any:
    """The HTTP request a tool call came in, or None."""
    try:
        return ctx.request_context.request
    except (ValueError, LookupError, RuntimeError):
        return None


def create_server(backend: Backend) -> MCPServer:
    server = MCPServer(
        name="permitnav",
        title="PermitNav",
        description="Cited, dated answers on Swedish work-permit, residence and citizenship rules.",
        instructions=INSTRUCTIONS,
        website_url="https://permitnav.pixel-evolve.com",
    )
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=True)

    # Text only: the same answer again as structured content would double every reply.
    @server.tool(title="Ask PermitNav", annotations=read_only, structured_output=False)
    async def ask(
        ctx: Context,
        question: Annotated[
            str, Field(description="The question, in English or Swedish.", min_length=1)
        ],
        as_of: Annotated[
            date | None,
            Field(description="The date the rules should apply on (YYYY-MM-DD); default today."),
        ] = None,
        history: Annotated[
            list[str] | None,
            Field(description="The user's earlier questions in this conversation, oldest first."),
        ] = None,
    ) -> str:
        """Answer a question about Swedish work permits, residence permits, permanent
        residence, EU long-term resident status or Swedish citizenship, with cited, dated
        sources (law, Migrationsverket, Migration Court of Appeal). Not legal advice."""
        caller = _caller(ctx)
        return format_answer(await backend.ask(question, as_of, history or [], caller))

    @server.tool(title="Open a cited source", annotations=read_only, structured_output=False)
    async def get_source(
        ctx: Context,
        version_id: Annotated[
            int, Field(description="A citation's version_id, from an `ask` answer.", ge=1)
        ],
    ) -> str:
        """The full text of the exact wording an answer cited (a law section, a
        Migrationsverket page section or a court ruling part), with its dates."""
        caller = _caller(ctx)
        return format_source(await backend.source(version_id, caller))

    return server
