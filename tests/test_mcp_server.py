"""MCP at /mcp on the API (permitnav.mcp_server, permitnav.mcp_oauth), spoken as an MCP
client speaks it (JSON-RPC over Streamable HTTP, stateless): the tools, the ways in and the
limits, and an assistant signed in as a person through OAuth."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
from base64 import urlsafe_b64encode
from datetime import date
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

pytest.importorskip("mcp")

from fastapi.testclient import TestClient  # noqa: E402

from permitnav import mcp_server  # noqa: E402
from permitnav.api import create_app  # noqa: E402
from permitnav.llm.port import LLMError  # noqa: E402
from permitnav.spend import SpendCapReached  # noqa: E402
from tests.test_api import AUTH, MAINTAINER, TOKEN, FakeService  # noqa: E402

VERSION = "2025-06-18"
WIRE = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": VERSION}
ANNA = "anna@example.org"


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


def text_of(result: dict) -> str:
    return "".join(part.get("text", "") for part in result["content"])


def hosted(service: FakeService | None = None) -> TestClient:
    app = create_app(service or FakeService(), token=TOKEN, maintainer_token=MAINTAINER, mcp=True)
    return TestClient(app)


# --- with tokens -----------------------------------------------------------------------


def test_an_assistant_finds_three_tools_in_the_shapes_clients_expect() -> None:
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
    assert "history" not in tools["ask"]["inputSchema"]["properties"]  # the assistant has it
    for tool in tools.values():
        assert "ctx" not in tool["inputSchema"]["properties"]
        assert tool["annotations"]["readOnlyHint"] is True


def test_search_fetch_and_ask_relay_the_apis_own_answers() -> None:
    service = FakeService()
    with hosted(service) as c:
        search = called(c, "search", {"query": "salary", "as_of": "2026-07-01"}, **AUTH)
        fetched = called(c, "fetch", {"id": "7"}, **AUTH)
        answer = called(c, "ask", {"question": "Hur hög lön?"}, **AUTH)
    found = search["structuredContent"]
    assert found["as_of"] == "2026-07-01"
    assert found["results"][0] == {
        "id": "7",
        "title": "6 kap. 2 §",
        "url": "https://x",
        "authority": "law",
        "dates": "applies from 2026-06-01",
        "role": "retrieved",
        "text": "Arbetstillstånd får ges till en utlänning med ett erbjudande",
    }
    assert json.loads(text_of(search)) == found  # the same, as JSON text (ChatGPT)
    assert service.searched == [("salary", date(2026, 7, 1))]
    assert fetched["structuredContent"]["metadata"]["unit"] == "sfs:2005:716/6kap/2§"
    assert "structuredContent" not in answer  # the answer once, as JSON text
    said = json.loads(text_of(answer))
    assert said["text"] == "Svar [S1]." and said["citations"][0]["quote"] == "lönen"
    assert "Not legal advice" in said["notice"] and "trace_id" not in said
    assert [q for q, _ in service.asked] == ["Hur hög lön?"]  # only `ask` wrote an answer


def test_mcp_needs_a_token_and_is_off_unless_asked_for(monkeypatch) -> None:
    with hosted() as c:
        nobody, wrong = rpc(c, "tools/list"), rpc(c, "tools/list", Authorization="Bearer nope")
        maintainer = rpc(c, "tools/list", Authorization=f"Bearer {MAINTAINER}")
    assert nobody.status_code == wrong.status_code == 401
    assert nobody.headers["www-authenticate"].startswith("Bearer")
    assert maintainer.status_code == 200
    with TestClient(create_app(FakeService(), token=TOKEN)) as c:  # MCP_ENABLED unset
        assert rpc(c, "tools/list", **AUTH).status_code == 404
    monkeypatch.setenv("MCP_ENABLED", "1")
    with TestClient(create_app(FakeService(), token=TOKEN)) as c:
        assert rpc(c, "tools/list", **AUTH).status_code == 200
    monkeypatch.setenv("MCP_ENABLED", "yes please")
    with pytest.raises(RuntimeError, match="MCP_ENABLED"):
        create_app(FakeService(), token=TOKEN)


@pytest.mark.parametrize(
    ("service", "tool", "arguments", "said"),
    [
        (
            FakeService(LLMError("account 123 over budget")),
            "ask",
            {"question": "Q"},
            "model call failed",
        ),
        (FakeService(SpendCapReached("cap")), "search", {"query": "lön"}, "limit for today"),
        (FakeService(), "search", {"query": "   "}, "1 to"),
        (FakeService(), "fetch", {"id": "8"}, "no such source"),
        (FakeService(), "fetch", {"id": "../7"}, "no such source"),
    ],
)
def test_refusals_are_tool_errors_in_the_apis_words(service, tool, arguments, said) -> None:
    with hosted(service) as c:
        result = called(c, tool, arguments, **AUTH)
    assert result["isError"] is True and said in text_of(result)
    assert "account 123" not in text_of(result)  # a provider's words stay in the log


def test_local_use_without_tokens_is_for_this_computer_only(monkeypatch) -> None:
    monkeypatch.setenv("PERMITNAV_ALLOW_NO_AUTH", "1")
    monkeypatch.delenv("API_TOKEN", raising=False)
    with TestClient(
        create_app(FakeService(), token=None, mcp=True), base_url="http://127.0.0.1:8000"
    ) as c:
        assert called(c, "ask", {"question": "Q"})["isError"] is False
        assert rpc(c, "tools/list", Origin="https://elsewhere.example").status_code == 403


def test_an_mcp_question_is_traced_as_its_own_question(spans) -> None:
    with hosted() as c:
        called(c, "ask", {"question": "Q"}, **AUTH)
        rpc(c, "tools/list", **AUTH)
    roots = [s for s in spans.get_finished_spans() if s.parent is None]
    assert [s.name for s in roots] == ["ask"]  # not the HTTP request, and not tools/list
    assert roots[0].attributes["permitnav.via"] == "mcp"


def test_only_so_many_mcp_calls_run_at_once(monkeypatch) -> None:
    monkeypatch.setattr(mcp_server, "MCP_AT_ONCE", 1)
    started, release = threading.Event(), threading.Event()

    class Slow(FakeService):
        def search(self, query: str, as_of: date) -> list[dict]:
            started.set()
            release.wait(5)
            return super().search(query, as_of)

    with hosted(Slow()) as c:
        first: list[dict] = []
        running = threading.Thread(
            target=lambda: first.append(called(c, "search", {"query": "a"}, **AUTH))
        )
        running.start()
        assert started.wait(5)
        second = called(c, "search", {"query": "b"}, **AUTH)
        release.set()
        running.join(5)
    assert second["isError"] is True and mcp_server.BUSY in text_of(second)
    assert first[0]["isError"] is False


# --- an assistant signed in as a person (OAuth; a real database) ---------------------------


class Signed:
    """A site with accounts, a quota and MCP; Anna's browser, and an assistant (no Origin)."""

    REDIRECT = "http://localhost:33418/callback"

    def __init__(self, corpus: str, daily: int = 2) -> None:
        from tests.test_auth import SITE
        from tests.test_conversations import Site
        from tests.test_quota import quota

        self.site, self.url, self.SITE, self.resource = Site(corpus), corpus, SITE, f"{SITE}/mcp"
        self.site.app = create_app(
            self.site.service, token=TOKEN, auth=self.site.auth, store=self.site.store,
            quota=quota(corpus, daily), mcp=True,
        )  # fmt: skip

    def assistant(self) -> TestClient:
        return TestClient(self.site.app, base_url=self.SITE, follow_redirects=False)

    def register(self, assistant: TestClient, **metadata: Any) -> dict:
        metadata = {"client_name": "Claude", "redirect_uris": [self.REDIRECT], **metadata}
        return assistant.post("/register", json=metadata).json()

    def authorize(self, client: TestClient, client_id: str, challenge: str, **extra: str):
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": self.REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "st4te",
            "resource": self.resource,
            **extra,
        }
        return client.get("/authorize", params=params)

    def connect(self, browser: TestClient, assistant: TestClient, allow: bool = True) -> dict:
        """Register, authorize, consent in the browser and exchange the code (once only)."""
        client_id = self.register(assistant, token_endpoint_auth_method="none")["client_id"]
        verifier = secrets.token_urlsafe(48)
        challenge = urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
        consent = urlparse(
            self.authorize(browser, client_id, challenge.decode()).headers["location"]
        )
        page = browser.get(f"{consent.path}?{consent.query}")
        assert "Claude" in page.text and ANNA in page.text
        decided = browser.post(
            "/oauth/consent",
            data={
                "request": parse_qs(consent.query)["request"][0],
                "decision": "allow" if allow else "deny",
            },
        )
        back = re.search(r'url=([^"]+)"', decided.text)
        assert back
        query = parse_qs(urlparse(back.group(1).replace("&amp;", "&")).query)
        assert query["state"] == ["st4te"]
        if not allow:
            return query
        exchange = {
            "grant_type": "authorization_code",
            "code": query["code"][0],
            "redirect_uri": self.REDIRECT,
            "client_id": client_id,
            "code_verifier": verifier,
            "resource": self.resource,
        }
        tokens = assistant.post("/token", data=exchange)
        assert tokens.status_code == 200, tokens.text
        assert assistant.post("/token", data=exchange).status_code == 400  # a code is used once
        return {**tokens.json(), "client_id": client_id}

    def refresh(self, assistant: TestClient, tokens: dict):
        data = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}
        return assistant.post("/token", data={**data, "client_id": tokens["client_id"]})


@pytest.mark.db
def test_an_assistant_learns_where_to_sign_in(corpus: str) -> None:
    signed = Signed(corpus)
    with signed.assistant() as c:
        refused = rpc(c, "tools/list")
        resource = c.get("/.well-known/oauth-protected-resource/mcp").json()
        server = c.get("/.well-known/oauth-authorization-server").json()
    assert refused.status_code == 401
    metadata = f"{signed.SITE}/.well-known/oauth-protected-resource/mcp"
    assert f'resource_metadata="{metadata}"' in refused.headers["www-authenticate"]
    assert resource["resource"] == signed.resource
    assert resource["authorization_servers"] == [signed.SITE] == [server["issuer"]]
    assert server["registration_endpoint"] == f"{signed.SITE}/register"
    assert "S256" in server["code_challenge_methods_supported"]


@pytest.mark.db
def test_a_connected_assistant_asks_as_the_person_until_they_sign_out(
    corpus: str, monkeypatch
) -> None:
    from tests.test_conversations import count

    monkeypatch.setattr(mcp_server, "LOOKUPS", (2, 3600.0))
    signed = Signed(corpus, daily=1)
    with signed.site.browser(ANNA) as anna, signed.assistant() as assistant:
        tokens = signed.connect(anna, assistant)
        bearer = {"Authorization": f"Bearer {tokens['access_token']}"}
        asked = [called(assistant, "ask", {"question": "Q"}, **bearer) for _ in range(2)]
        searched = [called(assistant, "search", {"query": "lön"}, **bearer) for _ in range(3)]
        by_token = called(assistant, "search", {"query": "lön"}, **AUTH)  # counted apart
        refreshed = signed.refresh(assistant, tokens)
        assert refreshed.status_code == 200, refreshed.text
        fresh = {"Authorization": f"Bearer {refreshed.json()['access_token']}"}
        assert rpc(assistant, "tools/list", **fresh).status_code == 200
        assert anna.post("/auth/logout").status_code == 200  # in the browser that allowed it
        after = rpc(assistant, "tools/list", **fresh)
        refresh_after = signed.refresh(
            assistant, refreshed.json() | {"client_id": tokens["client_id"]}
        )
    assert tokens["token_type"] == "Bearer" and tokens["scope"] == "mcp"
    assert [a["isError"] for a in asked] == [False, True]  # Anna's own day: one question
    assert "limit of questions for today" in text_of(asked[1])
    assert [s["isError"] for s in searched] == [False, False, True]  # searches: by the hour
    assert mcp_server.TOO_MANY in text_of(searched[2])
    assert by_token["isError"] is False
    assert count(signed.url, "conversation") == 0  # an assistant's questions are not kept
    assert after.status_code == 401 and refresh_after.status_code == 400


@pytest.mark.db
def test_what_is_not_the_persons_own_is_refused(corpus: str) -> None:
    signed = Signed(corpus)
    with signed.site.browser(ANNA) as anna, signed.assistant() as c:
        denied = signed.connect(anna, c, allow=False)
        registered = signed.register(c, token_endpoint_auth_method="client_secret_post")
        consent = urlparse(
            signed.authorize(c, registered["client_id"], "x" * 43).headers["location"]
        )
        nobody = c.get(f"{consent.path}?{consent.query}")
        forged = c.post(
            "/oauth/consent",
            data={"request": parse_qs(consent.query)["request"][0], "decision": "allow"},
            headers={"Origin": "https://elsewhere.example"},
        )
        expired = c.get("/oauth/consent?request=nonsense")
        elsewhere = signed.authorize(
            c, registered["client_id"], "x" * 43, resource="https://elsewhere.example/mcp"
        )
        bad_uris = [
            c.post("/register", json={"redirect_uris": [u]})
            for u in ("http://evil.example/cb", "javascript:x")
        ]
        foreign_token = rpc(c, "tools/list", Authorization="Bearer eyJzaCI6Inh4In0.c2lnbmF0dXJl")
        foreign_page = rpc(c, "tools/list", Origin="https://elsewhere.example", **AUTH)
    assert denied["error"] == ["access_denied"]
    assert registered["token_endpoint_auth_method"] == "none"  # public: PKCE, no secret
    assert "Sign in to PermitNav first" in nobody.text
    assert forged.status_code == 403 and expired.status_code == 400
    assert "invalid_target" in elsewhere.headers["location"]
    assert [r.status_code for r in bad_uris] == [400, 400]
    assert foreign_token.status_code == 401
    assert foreign_page.status_code == 403  # another site's page, even with a token


# --- limits on searches, and failures said plainly (review of PR #164) ---------------------


def test_searches_are_limited_by_the_day_per_caller_and_for_all(monkeypatch) -> None:
    monkeypatch.setattr(mcp_server, "SEARCHES_PER_DAY", (2, 86400.0))
    with hosted() as c:
        own = [called(c, "search", {"query": "lön"}, **AUTH) for _ in range(3)]
        opened = called(c, "fetch", {"id": "7"}, **AUTH)  # opening a source is not a search
        maintainer = {"Authorization": f"Bearer {MAINTAINER}"}
        theirs = called(c, "search", {"query": "lön"}, **maintainer)  # not limited
    assert [s["isError"] for s in own] == [False, False, True]
    assert mcp_server.TOO_MANY_TODAY in text_of(own[2])
    assert opened["isError"] is False and theirs["isError"] is False

    monkeypatch.setattr(mcp_server, "SEARCHES_PER_DAY", (200, 86400.0))
    monkeypatch.setattr(mcp_server, "SEARCHES_ALL", (1, 86400.0))
    with hosted() as c:
        first, second = (called(c, "search", {"query": "lön"}, **AUTH) for _ in range(2))
    assert first["isError"] is False
    assert second["isError"] is True and mcp_server.ALL_USED in text_of(second)


def test_a_failed_answer_is_a_crash_not_a_question_of_the_wrong_length() -> None:
    from pydantic import BaseModel, ValidationError

    class Shape(BaseModel):
        n: int

    with pytest.raises(ValidationError) as broken:
        Shape(n="x")  # type: ignore[arg-type]
    with hosted(FakeService(broken.value)) as c:
        crashed = called(c, "ask", {"question": "Q"}, **AUTH)
        too_long = called(c, "ask", {"question": "x" * 5000}, **AUTH)
    assert crashed["isError"] is True and "the answer failed" in text_of(crashed)
    assert "characters" not in text_of(crashed)
    assert too_long["isError"] is True and "1 to" in text_of(too_long)


@pytest.mark.db
def test_sign_ins_that_cannot_be_checked_are_said_plainly_not_a_crash(
    corpus: str, monkeypatch, caplog
) -> None:
    import psycopg

    signed = Signed(corpus)
    with signed.site.browser(ANNA) as anna, signed.assistant() as assistant:
        tokens = signed.connect(anna, assistant)
        bearer = {"Authorization": f"Bearer {tokens['access_token']}"}
        accounts = signed.site.auth.accounts

        def away(session_hash: str):
            raise psycopg.OperationalError("connection to 10.0.0.5 refused")

        monkeypatch.setattr(accounts, "user_for_hash", away)
        down = rpc(assistant, "tools/list", **bearer)
        refresh_down = signed.refresh(assistant, tokens)
        monkeypatch.undo()
        monkeypatch.setattr(signed.site.auth, "paused", lambda: True)
        paused = rpc(assistant, "tools/list", **bearer)
        by_token = rpc(assistant, "tools/list", **AUTH)
        monkeypatch.undo()
        back = rpc(assistant, "tools/list", **bearer)
    assert down.status_code == 503 and "Try again" in down.text  # not 401: still signed in
    assert down.headers["retry-after"] == "30"
    assert refresh_down.status_code == 503
    assert paused.status_code == 503
    assert by_token.status_code == 200  # a token needs no sign-in: not paused with them
    assert back.status_code == 200
    assert "OperationalError" in caplog.text and "10.0.0.5" not in caplog.text
