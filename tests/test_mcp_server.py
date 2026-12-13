"""MCP at /mcp on the API (permitnav.mcp_server), spoken as an MCP client speaks it
(JSON-RPC over Streamable HTTP, stateless): the tools listed, answers and sources relayed
with their citations, the same ways in and limits as /ask, refusals as tool errors."""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("mcp")

from fastapi.testclient import TestClient  # noqa: E402

from permitnav.api import GUEST_DAILY_LIMIT, create_app  # noqa: E402
from permitnav.llm.port import LLMError  # noqa: E402
from tests.test_api import AUTH, MAINTAINER, TOKEN, FakeService  # noqa: E402

VERSION = "2025-06-18"
WIRE = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": VERSION}


def rpc(client: TestClient, method: str, params: dict | None = None, /, **headers: str):
    """One JSON-RPC call to /mcp, as an MCP client sends it (stateless: no session)."""
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers={**WIRE, **headers})


def asked(client: TestClient, question: str = "Hur hög lön?", /, **headers: str) -> dict:
    reply = rpc(
        client, "tools/call", {"name": "ask", "arguments": {"question": question}}, **headers
    )
    assert reply.status_code == 200, reply.text
    return reply.json()["result"]


def hosted(service: FakeService | None = None, **kwargs: Any) -> TestClient:
    return TestClient(
        create_app(
            service or FakeService(), token=TOKEN, maintainer_token=MAINTAINER, mcp=True, **kwargs
        )
    )


def test_an_assistant_connects_lists_the_tools_and_asks() -> None:
    service = FakeService()
    with hosted(service) as c:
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
        assert "not legal advice" in hello["instructions"]
        tools = rpc(c, "tools/list", **AUTH).json()["result"]["tools"]
        assert sorted(t["name"] for t in tools) == ["ask", "get_source"]
        ask = next(t for t in tools if t["name"] == "ask")
        assert ask["inputSchema"]["required"] == ["question"]
        assert "ctx" not in ask["inputSchema"]["properties"]
        assert ask["annotations"]["readOnlyHint"] is True

        result = asked(c, **AUTH)
    assert result["isError"] is False
    assert "structuredContent" not in result  # the text once, not twice
    out = text_of(result)
    assert "Svar [S1]." in out and "[S1] 6 kap. 2 §" in out and "Not legal advice" in out
    assert service.asked[0][0] == "Hur hög lön?"


def test_get_source_over_mcp() -> None:
    with hosted() as c:
        found = rpc(c, "tools/call", {"name": "get_source", "arguments": {"version_id": 7}}, **AUTH)
        missing = rpc(
            c, "tools/call", {"name": "get_source", "arguments": {"version_id": 8}}, **AUTH
        )
    assert "6 kap. 2 §" in text_of(found.json()["result"])
    assert missing.json()["result"]["isError"] and "no such source" in text_of(
        missing.json()["result"]
    )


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


def test_mcp_enabled_is_read_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("MCP_ENABLED", "1")
    with TestClient(create_app(FakeService(), token=TOKEN)) as c:
        assert rpc(c, "tools/list", **AUTH).status_code == 200
    monkeypatch.setenv("MCP_ENABLED", "yes please")
    with pytest.raises(RuntimeError, match="MCP_ENABLED"):
        create_app(FakeService(), token=TOKEN)


def test_a_failed_answer_is_a_tool_error_in_the_apis_words() -> None:
    with hosted(FakeService(LLMError("provider said: account 123 over budget"))) as c:
        result = asked(c, **AUTH)
    assert result["isError"] is True
    assert "model call failed" in text_of(result)
    assert "account 123" not in text_of(result)  # the provider's words stay in the log


def test_local_use_without_tokens_refuses_other_sites(monkeypatch) -> None:
    monkeypatch.setenv("PERMITNAV_ALLOW_NO_AUTH", "1")
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.delenv("MAINTAINER_TOKEN", raising=False)
    with TestClient(create_app(FakeService(), token=None, mcp=True)) as c:
        assert asked(c)["isError"] is False
        assert rpc(c, "tools/list", Origin="https://elsewhere.example").status_code == 403


def text_of(result: dict) -> str:
    return "".join(part.get("text", "") for part in result["content"])


# --- hosted, without an account (a real database) ---------------------------------------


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
        other = asked(c, **{"X-Forwarded-For": OFFICE, "Origin": SITE})
        elsewhere = rpc(c, "tools/list", Origin="https://elsewhere.example")
        cookie = rpc(c, "tools/list", Cookie="permitnav_session=whatever")
    assert first["isError"] is False
    assert "Questions left today without an account: 0" in text_of(first)
    assert again["isError"] is True and GUEST_DAILY_LIMIT in text_of(again)
    assert other["isError"] is False
    assert elsewhere.status_code == 403  # another site's page cannot spend its visitors' questions
    assert cookie.status_code == 200  # a cookie is not a way in: still just a guest
    assert limit.asked() == 2


@pytest.mark.db
def test_without_guests_an_account_site_needs_a_token_over_mcp(corpus: str) -> None:
    from tests.test_conversations import Site

    site = Site(corpus)
    app = create_app(site.service, token=TOKEN, auth=site.auth, store=site.store, mcp=True)
    with TestClient(app) as c:
        assert rpc(c, "tools/list").status_code == 401
        assert rpc(c, "tools/list", **AUTH).status_code == 200
