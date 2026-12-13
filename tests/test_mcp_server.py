"""The MCP server, with the PermitNav HTTP API mocked: tools listed, answers and sources
relayed with their citations, the token sent, refusals turned into tool errors."""

from __future__ import annotations

import json
from typing import Any

import anyio
import httpx
import pytest

pytest.importorskip("mcp")

from mcp import Client  # noqa: E402

from permitnav.mcp_server import PermitNavClient, create_server  # noqa: E402

ANSWER = {
    "kind": "answered",
    "text": "You may stay three months to look for a new job [S1].",
    "citations": [
        {
            "marker": "S1",
            "unit_id": "mv:arbete#h-sluta",
            "heading": "Om du ska sluta jobba",
            "url": "https://www.migrationsverket.se/x#h-sluta",
            "authority": "migrationsverket",
            "dates": "Migrationsverket's web page as seen on 2026-11-20",
            "quote": "Du har ändå möjlighet att stanna kvar i tre månader.",
            "translation": "You may still stay for three months.",
            "version_id": 42,
        }
    ],
    "credits": ["Källa: Migrationsverket"],
    "as_of": "2026-11-23",
    "notice": "Not legal advice; check with Migrationsverket. You are talking to an AI.",
    "understood_as": None,
    "situation": {},
}

SOURCE = {
    "unit_id": "mv:arbete#h-sluta",
    "heading": "Om du ska sluta jobba",
    "authority": "migrationsverket",
    "url": "https://www.migrationsverket.se/x#h-sluta",
    "dates": "seen on 2026-11-20",
    "text": "Du har ändå möjlighet att stanna kvar i Sverige i tre månader.",
}


class FakeApi:
    def __init__(self, status: int = 200, detail: str = "") -> None:
        self.status = status
        self.detail = detail
        self.requests: list[tuple[str, dict[str, Any], str | None]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.requests.append((request.url.path, body, request.headers.get("authorization")))
        if self.status >= 400:
            return httpx.Response(self.status, json={"detail": self.detail})
        return httpx.Response(200, json=ANSWER if request.url.path == "/ask" else SOURCE)


def call(api: FakeApi, name: str, arguments: dict[str, Any], token: str | None = "tok"):
    client = PermitNavClient("http://permitnav.test", token, httpx.MockTransport(api))

    async def run():
        async with Client(create_server(client)) as mcp:
            tools = await mcp.list_tools()
            result = await mcp.call_tool(name, arguments)
            return [t.name for t in tools.tools], result

    return anyio.run(run)


def text(result) -> str:
    return "".join(getattr(part, "text", "") for part in result.content)


def test_ask_relays_the_answer_with_its_citations() -> None:
    api = FakeApi()
    tools, result = call(
        api, "ask", {"question": "Laid off?", "as_of": "2026-11-23", "history": ["Hi"]}
    )
    assert sorted(tools) == ["ask", "get_source"]
    assert not result.is_error
    out = text(result)
    assert "three months to look for a new job [S1]" in out
    assert "[S1] Om du ska sluta jobba" in out
    assert "version_id: 42" in out
    assert "unofficial translation: You may still stay" in out
    assert "Not legal advice" in out
    assert api.requests == [
        (
            "/ask",
            {"question": "Laid off?", "history": ["Hi"], "as_of": "2026-11-23"},
            "Bearer tok",
        )
    ]


def test_get_source_opens_the_cited_wording() -> None:
    api = FakeApi()
    _, result = call(api, "get_source", {"version_id": 42})
    assert "stanna kvar i Sverige i tre månader" in text(result)
    assert api.requests[0][:2] == ("/source", {"version_id": 42})


def test_no_token_sends_no_authorization() -> None:
    api = FakeApi()
    call(api, "ask", {"question": "Q"}, token=None)
    assert api.requests[0][2] is None


@pytest.mark.parametrize(
    ("status", "said"), [(401, "PERMITNAV_TOKEN"), (429, "too many"), (502, "the answer failed")]
)
def test_a_refusal_is_a_tool_error(status: int, said: str) -> None:
    api = FakeApi(status, detail="too many" if status == 429 else "the answer failed")
    _, result = call(api, "ask", {"question": "Q"})
    assert result.is_error
    assert said in text(result)
