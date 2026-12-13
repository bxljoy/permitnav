"""PermitNav as an MCP server: `permitnav-mcp`, so an assistant (Claude, Cursor, an agent)
can ask PermitNav and open the sources an answer cited.

It is a thin client of a PermitNav HTTP API (`permitnav.api`): it loads no model and needs
no database, so it starts in a moment and needs only `uv sync --extra mcp`. Point it at a
PermitNav you run (`docker compose up`, see the README) or one you have a token for:

    PERMITNAV_URL      the API's address (default http://localhost:8000)
    PERMITNAV_TOKEN    its API_TOKEN, sent as `Authorization: Bearer …` (none: a local API
                       started with PERMITNAV_ALLOW_NO_AUTH=1)

The public site answers its own pages only (it checks `Origin`): this server does not
pretend to be one of them, so it needs a token for it, as any other client does.

Two tools: `ask` (POST /ask) and `get_source` (POST /source, the exact wording a citation
quoted, by its version id). Each answer carries the same notice the site shows: PermitNav is
an AI and not legal advice.
"""

from __future__ import annotations

import argparse
import os
from datetime import date
from typing import Annotated, Any

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

DEFAULT_URL = "http://localhost:8000"
# An answer takes several model calls (intake, translation, the answer, sometimes a second
# search): well under a minute normally, so this only stops a hung request.
ASK_TIMEOUT_S = 180.0
SOURCE_TIMEOUT_S = 30.0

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


class PermitNavClient:
    """The two calls this server makes, over one HTTP client."""

    def __init__(
        self,
        base_url: str = DEFAULT_URL,
        token: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        headers = {"Accept": "application/json"}
        token = (token or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), headers=headers, transport=transport
        )

    async def ask(self, question: str, as_of: date | None, history: list[str]) -> dict[str, Any]:
        body: dict[str, Any] = {"question": question, "history": history}
        if as_of is not None:
            body["as_of"] = as_of.isoformat()
        return await self._post("/ask", body, ASK_TIMEOUT_S)

    async def source(self, version_id: int) -> dict[str, Any]:
        return await self._post("/source", {"version_id": version_id}, SOURCE_TIMEOUT_S)

    async def _post(self, path: str, body: dict[str, Any], timeout: float) -> dict[str, Any]:
        try:
            response = await self._http.post(path, json=body, timeout=timeout)
        except httpx.HTTPError as error:
            raise ToolError(
                f"PermitNav at {self._http.base_url} did not answer: {type(error).__name__}"
            ) from None
        if response.status_code >= 400:
            raise ToolError(_failure(response))
        return response.json()

    async def aclose(self) -> None:
        await self._http.aclose()


def _failure(response: httpx.Response) -> str:
    try:
        detail = response.json().get("detail")
    except ValueError:
        detail = None
    if not isinstance(detail, str):
        detail = response.reason_phrase or "request failed"
    hint = {
        401: " (set PERMITNAV_TOKEN to the API's API_TOKEN)",
        403: " (this API takes questions from its own pages only; use a token)",
    }.get(response.status_code, "")
    return f"PermitNav refused ({response.status_code}): {detail}{hint}"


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


def create_server(client: PermitNavClient) -> MCPServer:
    server = MCPServer(
        name="permitnav",
        title="PermitNav",
        description="Cited, dated answers on Swedish work-permit, residence and citizenship rules.",
        instructions=INSTRUCTIONS,
        website_url="https://permitnav.pixel-evolve.com",
    )
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=True)

    @server.tool(title="Ask PermitNav", annotations=read_only)
    async def ask(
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
        return format_answer(await client.ask(question, as_of, history or []))

    @server.tool(title="Open a cited source", annotations=read_only)
    async def get_source(
        version_id: Annotated[
            int, Field(description="A citation's version_id, from an `ask` answer.", ge=1)
        ],
    ) -> str:
        """The full text of the exact wording an answer cited (a law section, a
        Migrationsverket page section or a court ruling part), with its dates."""
        return format_source(await client.source(version_id))

    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="permitnav-mcp", description="PermitNav as an MCP server."
    )
    parser.add_argument(
        "--transport", choices=["stdio", "streamable-http"], default="stdio", help="default stdio"
    )
    parser.add_argument("--host", default="127.0.0.1", help="for streamable-http")
    parser.add_argument("--port", type=int, default=8765, help="for streamable-http")
    args = parser.parse_args(argv)
    client = PermitNavClient(
        os.environ.get("PERMITNAV_URL", "").strip() or DEFAULT_URL,
        os.environ.get("PERMITNAV_TOKEN"),
    )
    server = create_server(client)
    if args.transport == "stdio":
        server.run("stdio")
    else:
        server.run("streamable-http", host=args.host, port=args.port)


if __name__ == "__main__":
    main()
