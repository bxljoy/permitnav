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

from permitnav.api import MCP_BUSY, TOO_MANY_SEARCHES, create_app  # noqa: E402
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


def test_only_so_many_mcp_calls_run_at_once(monkeypatch) -> None:
    import threading

    from permitnav import api

    monkeypatch.setattr(api, "MCP_AT_ONCE", 1)
    started, release = threading.Event(), threading.Event()

    class Slow(FakeService):
        def search(self, query: str, as_of: date) -> list[dict]:
            started.set()
            release.wait(5)
            return super().search(query, as_of)

    with hosted(Slow()) as c:
        first: list[dict] = []
        running = threading.Thread(
            target=lambda: first.append(called(c, "search", {"query": "lön"}, **AUTH))
        )
        running.start()
        assert started.wait(5)
        second = called(c, "search", {"query": "lön"}, **AUTH)
        release.set()
        running.join(5)
    assert second["isError"] is True and MCP_BUSY in text_of(second)
    assert first[0]["isError"] is False


# --- an assistant signed in as a person (OAuth; a real database) ---------------------------


def b64(data: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class Signed:
    """A site with accounts, a quota and MCP; Anna's browser, and an assistant (no Origin)."""

    def __init__(self, corpus: str, daily: int = 2) -> None:
        from tests.test_auth import SITE
        from tests.test_conversations import Site
        from tests.test_quota import quota

        self.site = Site(corpus)
        self.url = corpus
        self.app = create_app(
            self.site.service, token=TOKEN, auth=self.site.auth, store=self.site.store,
            quota=quota(corpus, daily), mcp=True,
        )  # fmt: skip
        self.site.app = self.app
        self.SITE = SITE
        self.resource = f"{SITE}/mcp"

    def assistant(self) -> TestClient:
        return TestClient(self.app, base_url=self.SITE, follow_redirects=False)

    def connect(self, browser: TestClient, assistant: TestClient, allow: bool = True):
        """The whole round: register, authorize, consent in the browser, exchange the code.
        Returns the token response (or the consent page when not allowed)."""
        import hashlib
        import re
        import secrets
        from urllib.parse import parse_qs, urlparse

        registered = assistant.post(
            "/register",
            json={
                "client_name": "Claude",
                "redirect_uris": ["http://localhost:33418/callback"],
                "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
            },
        )
        assert registered.status_code == 201, registered.text
        client_id = registered.json()["client_id"]
        verifier = secrets.token_urlsafe(48)
        challenge = b64(hashlib.sha256(verifier.encode()).digest())
        asked = browser.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": "http://localhost:33418/callback",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": "st4te",
                "resource": self.resource,
            },
        )
        assert asked.status_code == 302, asked.text
        consent = urlparse(asked.headers["location"])
        page = browser.get(f"{consent.path}?{consent.query}")
        assert "Claude" in page.text and ANNA in page.text
        request = parse_qs(consent.query)["request"][0]
        decided = browser.post(
            "/oauth/consent",
            data={"request": request, "decision": "allow" if allow else "deny"},
        )
        assert decided.status_code == 200, decided.text
        back = re.search(r'url=([^"]+)"', decided.text)
        assert back
        query = parse_qs(urlparse(back.group(1).replace("&amp;", "&")).query)
        assert query["state"] == ["st4te"]
        if not allow:
            return query
        code = query["code"][0]
        exchange = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": "http://localhost:33418/callback",
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": self.resource,
        }
        tokens = assistant.post("/token", data=exchange)
        assert tokens.status_code == 200, tokens.text
        again = assistant.post("/token", data=exchange)
        assert again.status_code == 400  # a code is used once
        return {**tokens.json(), "client_id": client_id}


ANNA = "anna@example.org"


@pytest.mark.db
def test_an_assistant_learns_where_to_sign_in(corpus: str) -> None:
    signed = Signed(corpus)
    with signed.assistant() as c:
        refused = rpc(c, "tools/list")
        resource = c.get("/.well-known/oauth-protected-resource/mcp").json()
        server = c.get("/.well-known/oauth-authorization-server").json()
    assert refused.status_code == 401
    assert refused.headers["www-authenticate"] == (
        f'Bearer resource_metadata="{signed.SITE}/.well-known/oauth-protected-resource/mcp"'
    )
    assert resource["resource"] == signed.resource
    assert resource["authorization_servers"] == [signed.SITE]
    assert server["issuer"] == signed.SITE
    assert server["authorization_endpoint"] == f"{signed.SITE}/authorize"
    assert server["registration_endpoint"] == f"{signed.SITE}/register"
    assert "S256" in server["code_challenge_methods_supported"]


@pytest.mark.db
def test_a_person_connects_an_assistant_which_then_asks_as_them(corpus: str) -> None:
    from tests.test_conversations import count

    signed = Signed(corpus, daily=1)
    with signed.site.browser(ANNA) as anna, signed.assistant() as assistant:
        tokens = signed.connect(anna, assistant)
        bearer = {"Authorization": f"Bearer {tokens['access_token']}"}
        assert tokens["token_type"] == "Bearer" and tokens["scope"] == "mcp"
        first = asked(assistant, **bearer)
        second = asked(assistant, **bearer)
        searched = called(assistant, "search", {"query": "lön"}, **bearer)

        refreshed = assistant.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": tokens["client_id"],
            },
        )
        assert refreshed.status_code == 200, refreshed.text
        fresh = {"Authorization": f"Bearer {refreshed.json()['access_token']}"}
        assert rpc(assistant, "tools/list", **fresh).status_code == 200

        # Signing out in the browser that allowed it ends the assistant's access.
        assert anna.post("/auth/logout").status_code == 200
        after = rpc(assistant, "tools/list", **fresh)
        refresh_after = assistant.post(
            "/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": refreshed.json()["refresh_token"],
                "client_id": tokens["client_id"],
            },
        )
    assert first["isError"] is False
    assert second["isError"] is True and "limit of questions for today" in text_of(second)
    assert searched["isError"] is False  # a search is not one of the day's questions
    assert count(signed.url, "conversation") == 0  # an assistant's questions are not kept
    assert after.status_code == 401 and 'error="invalid_token"' in after.headers["www-authenticate"]
    assert refresh_after.status_code == 400


@pytest.mark.db
def test_consent_needs_the_person_signed_in_and_their_own_form(corpus: str) -> None:
    from urllib.parse import urlparse

    signed = Signed(corpus)
    with signed.assistant() as assistant:
        registered = assistant.post(
            "/register", json={"redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]}
        ).json()
        asked = assistant.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": registered["client_id"],
                "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                "code_challenge": "x" * 43,
                "code_challenge_method": "S256",
            },
        )
        consent = urlparse(asked.headers["location"])
        nobody = assistant.get(f"{consent.path}?{consent.query}")
        forged = assistant.post(
            "/oauth/consent",
            data={"request": consent.query.split("=", 1)[1], "decision": "allow"},
            headers={"Origin": "https://elsewhere.example"},
        )
        expired = assistant.get("/oauth/consent?request=nonsense")
    assert "client_secret" in registered  # a confidential client gets a derived secret
    assert "Sign in to PermitNav first" in nobody.text
    assert forged.status_code == 403
    assert expired.status_code == 400


@pytest.mark.db
def test_a_person_may_refuse(corpus: str) -> None:
    signed = Signed(corpus)
    with signed.site.browser(ANNA) as anna, signed.assistant() as assistant:
        said = signed.connect(anna, assistant, allow=False)
    assert said["error"] == ["access_denied"]


@pytest.mark.db
def test_registrations_and_tokens_that_are_not_ours_are_refused(corpus: str) -> None:
    signed = Signed(corpus)
    with signed.assistant() as c:
        for uri in ("http://evil.example/cb", "javascript:alert(1)"):
            assert c.post("/register", json={"redirect_uris": [uri]}).status_code == 400
        forged = rpc(c, "tools/list", Authorization="Bearer eyJzaCI6Inh4In0.c2lnbmF0dXJl")
        asked_elsewhere = c.get(
            "/authorize",
            params={
                "response_type": "code",
                "client_id": c.post(
                    "/register", json={"redirect_uris": ["http://127.0.0.1:9/cb"]}
                ).json()["client_id"],
                "redirect_uri": "http://127.0.0.1:9/cb",
                "code_challenge": "x" * 43,
                "resource": "https://elsewhere.example/mcp",
            },
        )
    assert forged.status_code == 401
    assert (
        asked_elsewhere.status_code == 302
        and "invalid_target" in asked_elsewhere.headers["location"]
    )


@pytest.mark.db
def test_searches_are_limited_per_account(corpus: str, monkeypatch) -> None:
    from permitnav import api

    monkeypatch.setattr(api, "MCP_SEARCHES", (2, 3600.0))
    signed = Signed(corpus)
    with signed.site.browser(ANNA) as anna, signed.assistant() as assistant:
        bearer = {"Authorization": f"Bearer {signed.connect(anna, assistant)['access_token']}"}
        results = [called(assistant, "search", {"query": "lön"}, **bearer) for _ in range(3)]
        token = called(assistant, "search", {"query": "lön"}, **AUTH)  # counted apart
    assert [r["isError"] for r in results] == [False, False, True]
    assert TOO_MANY_SEARCHES in text_of(results[2])
    assert token["isError"] is False
