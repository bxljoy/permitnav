"""MCP at /mcp on the API (permitnav.mcp_server), spoken as an MCP client speaks it
(JSON-RPC over Streamable HTTP, stateless): the tools listed, sources and answers relayed
with their dates and links, the same ways in and limits as the site, refusals as tool
errors."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pytest

pytest.importorskip("mcp")

from fastapi.testclient import TestClient  # noqa: E402

from permitnav.api import GUEST_DAILY_LIMIT, TOO_MANY_SEARCHES, create_app  # noqa: E402
from permitnav.llm.port import LLMError  # noqa: E402
from permitnav.spend import SpendCapReached  # noqa: E402
from tests.test_api import AUTH, MAINTAINER, TOKEN, FakeService  # noqa: E402

VERSION = "2025-06-18"
WIRE = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": VERSION}


def rpc(client: TestClient, method: str, params: dict | None = None, /, **headers: str):
    """One JSON-RPC call to /mcp, as an MCP client sends it (stateless: no session)."""
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers={**WIRE, **headers})


def called(client: TestClient, tool: str, arguments: dict, /, **headers: str) -> dict:
    reply = rpc(client, "tools/call", {"name": tool, "arguments": arguments}, **headers)
    assert reply.status_code == 200, reply.text
    return reply.json()["result"]


def asked(client: TestClient, question: str = "Hur hög lön?", /, **headers: str) -> dict:
    return called(client, "ask", {"question": question}, **headers)


def text_of(result: dict) -> str:
    return "".join(part.get("text", "") for part in result["content"])


def hosted(service: FakeService | None = None, **kwargs: Any) -> TestClient:
    return TestClient(
        create_app(
            service or FakeService(), token=TOKEN, maintainer_token=MAINTAINER, mcp=True, **kwargs
        )
    )


def test_an_assistant_connects_and_finds_three_tools() -> None:
    with hosted() as c:
        hello = rpc(
            c,
            "initialize",
            {
                "protocolVersion": VERSION,
                "capabilities": {},
                "clientInfo": {"name": "t", "version": "0"},
            },
            **AUTH,
        ).json()["result"]
        tools = {t["name"]: t for t in rpc(c, "tools/list", **AUTH).json()["result"]["tools"]}
    assert "not legal advice" in hello["instructions"]
    assert sorted(tools) == ["ask", "fetch", "search"]
    # ChatGPT's connectors and deep research: search(query) and fetch(id), with output schemas
    assert tools["search"]["inputSchema"]["required"] == ["query"]
    assert tools["fetch"]["inputSchema"]["required"] == ["id"]
    assert "results" in tools["search"]["outputSchema"]["properties"]
    assert {"id", "title", "text", "url", "metadata"} <= set(
        tools["fetch"]["outputSchema"]["properties"]
    )
    assert tools["ask"]["inputSchema"]["required"] == ["question"]
    assert "history" not in tools["ask"]["inputSchema"]["properties"]  # the assistant has it
    for tool in tools.values():
        assert "ctx" not in tool["inputSchema"]["properties"]
        assert tool["annotations"]["readOnlyHint"] is True


def test_search_gives_the_sources_without_an_answer() -> None:
    service = FakeService()
    with hosted(service) as c:
        result = called(
            c, "search", {"query": "salary for a work permit", "as_of": "2026-07-01"}, **AUTH
        )
    assert result["isError"] is False
    found = result["structuredContent"]
    assert found["as_of"] == "2026-07-01"
    assert found["results"] == [
        {
            "id": "7",
            "title": "6 kap. 2 §",
            "url": "https://x",
            "authority": "law",
            "dates": "applies from 2026-06-01",
            "role": "retrieved",
            "text": "Arbetstillstånd får ges till en utlänning med ett erbjudande",
        }
    ]
    assert json.loads(text_of(result)) == found  # the same, as JSON text (ChatGPT)
    assert service.searched == [("salary for a work permit", date(2026, 7, 1))]
    assert service.asked == []  # no answer was written: not one of the day's questions


def test_fetch_reads_a_result_in_full() -> None:
    with hosted() as c:
        found = called(c, "fetch", {"id": "7"}, **AUTH)
        missing = called(c, "fetch", {"id": "8"}, **AUTH)
        nonsense = called(c, "fetch", {"id": "../7"}, **AUTH)
    assert found["structuredContent"] == {
        "id": "7",
        "title": "6 kap. 2 §",
        "text": "Arbetstillstånd får ges (older wording)",
        "url": "https://x",
        "metadata": {
            "authority": "law",
            "dates": "applies from 2026-06-01",
            "unit": "sfs:2005:716/6kap/2§",
        },
    }
    for refused in (missing, nonsense):
        assert refused["isError"] and "no such source" in text_of(refused)


def test_ask_gives_permitnavs_checked_answer() -> None:
    service = FakeService()
    with hosted(service) as c:
        result = asked(c, **AUTH)
    assert result["isError"] is False
    assert "structuredContent" not in result  # the text once, not twice
    out = text_of(result)
    assert "Svar [S1]." in out and "[S1] 6 kap. 2 §" in out and "Not legal advice" in out
    assert service.asked[0][0] == "Hur hög lön?"


def test_mcp_needs_a_way_in_and_is_off_unless_asked_for() -> None:
    with hosted() as c:
        nobody = rpc(c, "tools/list")
        wrong = rpc(c, "tools/list", Authorization="Bearer nope")
        maintainer = rpc(c, "tools/list", Authorization=f"Bearer {MAINTAINER}")
    assert nobody.status_code == wrong.status_code == 401
    assert nobody.headers["www-authenticate"] == "Bearer"
    assert maintainer.status_code == 200
    with TestClient(create_app(FakeService(), token=TOKEN)) as c:  # MCP_ENABLED unset
        assert rpc(c, "tools/list", **AUTH).status_code == 404


def test_a_browser_on_another_site_is_refused_even_with_a_token() -> None:
    """MCP's transport rule: Origin is validated on every request (DNS rebinding)."""
    with hosted() as c:
        refused = rpc(c, "tools/list", Origin="https://elsewhere.example", **AUTH)
        plain = rpc(c, "tools/list", **AUTH)  # an assistant sends no Origin
    assert refused.status_code == 403
    assert plain.status_code == 200


def test_mcp_enabled_is_read_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("MCP_ENABLED", "1")
    with TestClient(create_app(FakeService(), token=TOKEN)) as c:
        assert rpc(c, "tools/list", **AUTH).status_code == 200
    monkeypatch.setenv("MCP_ENABLED", "yes please")
    with pytest.raises(RuntimeError, match="MCP_ENABLED"):
        create_app(FakeService(), token=TOKEN)


def test_failures_are_tool_errors_in_the_apis_words() -> None:
    with hosted(FakeService(LLMError("provider said: account 123 over budget"))) as c:
        answer = asked(c, **AUTH)
    assert answer["isError"] is True
    assert "model call failed" in text_of(answer)
    assert "account 123" not in text_of(answer)  # the provider's words stay in the log
    with hosted(FakeService(SpendCapReached("cap"))) as c:
        search = called(c, "search", {"query": "lön"}, **AUTH)
    assert search["isError"] is True and "limit for today" in text_of(search)
    with hosted() as c:
        empty = called(c, "search", {"query": "   "}, **AUTH)
    assert empty["isError"] is True


def test_local_use_without_tokens_refuses_other_sites(monkeypatch) -> None:
    monkeypatch.setenv("PERMITNAV_ALLOW_NO_AUTH", "1")
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.delenv("MAINTAINER_TOKEN", raising=False)
    with TestClient(create_app(FakeService(), token=None, mcp=True)) as c:
        assert asked(c)["isError"] is False
        assert rpc(c, "tools/list", Origin="https://elsewhere.example").status_code == 403


def test_an_mcp_question_is_traced_as_its_own_question(spans) -> None:
    with hosted() as c:
        asked(c, **AUTH)
        rpc(c, "tools/list", **AUTH)
    roots = [s for s in spans.get_finished_spans() if s.parent is None]
    assert [s.name for s in roots] == ["ask"]  # not the HTTP request, and not tools/list
    assert roots[0].attributes["permitnav.via"] == "mcp"


# --- without an account (a real database) -----------------------------------------------


def guest_site(corpus: str, daily: int = 2):
    """A site with accounts and questions without one, and MCP: the app and its limit."""
    from tests.test_conversations import Site
    from tests.test_guests import guests

    site = Site(corpus)
    limit = guests(corpus, daily)
    app = create_app(
        site.service, token=TOKEN, auth=site.auth, store=site.store, guests=limit, mcp=True
    )
    return app, limit


@pytest.mark.db
def test_an_assistant_asks_without_an_account_counted_by_its_address(corpus: str) -> None:
    from tests.test_auth import SITE
    from tests.test_guests import HOME, OFFICE

    app, limit = guest_site(corpus, daily=1)
    with TestClient(app, base_url=SITE) as c:
        first = asked(c, **{"X-Forwarded-For": HOME})
        again = asked(c, **{"X-Forwarded-For": HOME})
        searched = called(c, "search", {"query": "lön"}, **{"X-Forwarded-For": HOME})
        other = asked(c, **{"X-Forwarded-For": OFFICE, "Origin": SITE})
        elsewhere = rpc(c, "tools/list", Origin="https://elsewhere.example")
        cookie = rpc(c, "tools/list", Cookie="permitnav_session=whatever")
    assert first["isError"] is False
    assert "Questions left today without an account: 0" in text_of(first)
    assert again["isError"] is True and GUEST_DAILY_LIMIT in text_of(again)
    assert searched["isError"] is False  # a search is not one of the day's questions
    assert other["isError"] is False
    assert elsewhere.status_code == 403  # another site's page cannot spend its visitors' questions
    assert cookie.status_code == 200  # a cookie is not a way in: still just a guest
    assert limit.asked() == 2


@pytest.mark.db
def test_searches_without_an_account_are_limited_per_address(corpus: str, monkeypatch) -> None:
    from permitnav import api
    from tests.test_guests import HOME, OFFICE

    monkeypatch.setattr(api, "GUEST_SEARCHES", (2, 3600.0))
    app, _ = guest_site(corpus)
    with TestClient(app) as c:
        results = [
            called(c, "search", {"query": "lön"}, **{"X-Forwarded-For": HOME}) for _ in range(3)
        ]
        other = called(c, "search", {"query": "lön"}, **{"X-Forwarded-For": OFFICE})
    assert [r["isError"] for r in results] == [False, False, True]
    assert TOO_MANY_SEARCHES in text_of(results[2])
    assert other["isError"] is False


@pytest.mark.db
def test_without_guests_an_account_site_needs_a_token_over_mcp(corpus: str) -> None:
    from tests.test_conversations import Site

    site = Site(corpus)
    app = create_app(site.service, token=TOKEN, auth=site.auth, store=site.store, mcp=True)
    with TestClient(app) as c:
        assert rpc(c, "tools/list").status_code == 401
        assert rpc(c, "tools/list", **AUTH).status_code == 200
