"""The HTTP API with a fake answering service: auth, validation, response shape, failures."""

from __future__ import annotations

import json
import logging
import socket
import threading
import time
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from permitnav.answering.answerer import Answer, Citation
from permitnav.answering.context import today
from permitnav.api import API_DOCS, MAX_QUESTION_CHARS, NOTICE, create_app
from permitnav.llm.port import LLMError

TOKEN = "s3cret-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


class FakeService:
    counts = True  # whether a rating is counted (False: the database was away)
    judge: str | None = "queued"  # what record() says became of the live judge

    def __init__(self, answer: Answer | Exception | None = None, healthy: bool = True) -> None:
        self._answer = answer
        self._healthy = healthy
        self.asked: list[tuple[str, date]] = []
        self.histories: list[list[str]] = []

    def answer(self, question: str, as_of: date, history: list[str], progress=None) -> Answer:
        self.asked.append((question, as_of))
        self.histories.append(history)
        for stage in ("understanding",) * bool(history) + ("searching", "writing"):
            if progress:
                progress(stage)
        if isinstance(self._answer, Exception):
            raise self._answer
        return self._answer or Answer(kind="answered", text="Svar [S1].", citations=CITATIONS)

    def healthy(self) -> bool:
        return self._healthy

    def record(self, answer, question, history, trace_id, undelivered=False) -> str | None:
        self.undelivered = [*getattr(self, "undelivered", []), undelivered]
        self.recorded = [*getattr(self, "recorded", []), (answer.kind, question, trace_id)]
        return self.judge

    def record_failure(self, trace_id) -> None:
        self.failures = [*getattr(self, "failures", []), trace_id]

    def rate(self, trace_id, helpful, count=True) -> bool:
        self.ratings = [*getattr(self, "ratings", []), (trace_id, helpful)]
        self.counted = [*getattr(self, "counted", []), count]
        return self.counts

    def save_feedback(self, case, new=True) -> bool:
        from permitnav.feedback import FeedbackRefused, identifiers_in

        if identifiers_in(case.question, case.answer, case.comment):
            raise FeedbackRefused("The text contains an email address. Remove it and save again.")
        stored = getattr(self, "feedback", {})
        if not new and case.withdraw_code not in stored:
            return False
        self.feedback = {**stored, case.withdraw_code: case}
        return True

    def withdraw_feedback(self, code: str) -> bool:
        return getattr(self, "feedback", {}).pop(code, None) is not None

    def source(self, version_id: int) -> dict[str, str] | None:
        if version_id != 7:
            return None
        return {
            "unit_id": "sfs:2005:716/6kap/2§",
            "heading": "6 kap. 2 §",
            "authority": "law",
            "url": "https://x",
            "dates": "applies from 2026-06-01",
            "text": "Arbetstillstånd får ges (older wording)",
        }

    def search(self, query: str, as_of: date) -> list[dict]:
        self.searched = [*getattr(self, "searched", []), (query, as_of)]
        if isinstance(self._answer, Exception):
            raise self._answer
        return [
            {
                "version_id": 7,
                "unit_id": "sfs:2005:716/6kap/2§",
                "role": "retrieved",
                "authority": "law",
                "heading": "6 kap. 2 §",
                "url": "https://x",
                "dates": "applies from 2026-06-01",
                "text": "Arbetstillstånd får ges till en utlänning med ett erbjudande",
            }
        ]


CITATIONS = [
    Citation(
        "S1",
        "sfs:2005:716/6kap/2§",
        "6 kap. 2 §",
        "https://x",
        "law",
        "applies from 2026-06-01",
        "lönen",
        "the salary",
    ),
    Citation("S2", "mig:2017:24", "MIG 2017:24", "https://y", "ruling", "decided on 2017-12-13"),
    Citation("S3", "sfs:2005:716/6kap/3§", "6 kap. 3 §", "https://z", "law", "applies"),
]


def client(service: FakeService | None = None, token: str | None = TOKEN) -> TestClient:
    return TestClient(create_app(service or FakeService(), token=token))


def test_ask_needs_the_token() -> None:
    with client() as c:
        assert c.post("/ask", json={"question": "Lönekrav?"}).status_code == 401
        wrong = {"Authorization": "Bearer nope"}
        assert c.post("/ask", json={"question": "Lönekrav?"}, headers=wrong).status_code == 401
        assert c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH).status_code == 200


def test_ask_returns_the_answer_with_citations_credits_and_notice() -> None:
    service = FakeService()
    with client(service) as c:
        body = c.post(
            "/ask", json={"question": "Lönekrav?", "as_of": "2026-11-01"}, headers=AUTH
        ).json()
    assert service.asked == [("Lönekrav?", date(2026, 11, 1))]
    assert body["kind"] == "answered" and body["text"] == "Svar [S1]."
    assert body["as_of"] == "2026-11-01" and body["notice"] == NOTICE
    assert body["citations"][0] == {
        "marker": "S1",
        "unit_id": "sfs:2005:716/6kap/2§",
        "heading": "6 kap. 2 §",
        "url": "https://x",
        "authority": "law",
        "dates": "applies from 2026-06-01",
        "quote": "lönen",
        "translation": "the salary",
        "version_id": None,
    }
    assert body["credits"] == ["Källa: Sveriges riksdag", "Källa: Sveriges Domstolar"]  # once each


def test_as_of_defaults_to_today() -> None:
    service = FakeService()
    with client(service) as c:
        c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH)
    assert service.asked[0][1] == today()  # Sweden's day, not the server's


def test_today_is_the_day_in_sweden() -> None:
    """The server's clock is UTC: half past midnight in Stockholm is still yesterday there,
    and a date in a rule ("by 1 December") is a Swedish day."""
    assert today(datetime(2026, 11, 30, 23, 30, tzinfo=UTC)) == date(2026, 12, 1)
    assert today(datetime(2026, 11, 30, 22, 30, tzinfo=UTC)) == date(2026, 11, 30)
    assert today(datetime(2026, 6, 30, 22, 30, tzinfo=UTC)) == date(2026, 7, 1)  # summer time


@pytest.mark.parametrize(
    "payload",
    [
        {},
        {"question": ""},
        {"question": "x" * (MAX_QUESTION_CHARS + 1)},
        {"question": "q", "as_of": "nope"},
    ],
)
def test_bad_requests_are_rejected_before_any_model_call(payload: dict) -> None:
    service = FakeService()
    with client(service) as c:
        assert c.post("/ask", json=payload, headers=AUTH).status_code == 422
    assert service.asked == []


def test_a_failed_model_call_is_a_502() -> None:
    with client(FakeService(LLMError("upstream timeout"))) as c:
        response = c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH)
    assert response.status_code == 502


def test_health_needs_no_token_and_reports_the_database() -> None:
    with client(FakeService(healthy=True)) as c:
        assert c.get("/health").json() == {"status": "ok"}
    with client(FakeService(healthy=False)) as c:
        assert c.get("/health").status_code == 503


def test_the_app_refuses_to_start_without_a_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.delenv("PERMITNAV_ALLOW_NO_AUTH", raising=False)
    with pytest.raises(RuntimeError, match="API_TOKEN"), client(token=None):
        pass


def test_local_use_without_a_token_must_be_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.setenv("PERMITNAV_ALLOW_NO_AUTH", "1")
    with client(token=None) as c:
        assert c.post("/ask", json={"question": "Lönekrav?"}).status_code == 200


def test_the_token_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("API_TOKEN", "from-env")
    with client(token=None) as c:
        assert c.post("/ask", json={"question": "q"}, headers=AUTH).status_code == 401
        ok = {"Authorization": "Bearer from-env"}
        assert c.post("/ask", json={"question": "q"}, headers=ok).status_code == 200


def test_the_bearer_scheme_is_required_and_case_insensitive() -> None:
    with client() as c:
        ask = {"question": "Lönekrav?"}
        assert c.post("/ask", json=ask, headers={"Authorization": TOKEN}).status_code == 401
        lower = {"Authorization": f"bearer {TOKEN}"}
        assert c.post("/ask", json=ask, headers=lower).status_code == 200


def test_a_whitespace_question_is_rejected_and_questions_are_trimmed() -> None:
    service = FakeService()
    with client(service) as c:
        assert c.post("/ask", json={"question": "   "}, headers=AUTH).status_code == 422
        c.post("/ask", json={"question": "  Lönekrav?  "}, headers=AUTH)
    assert [q for q, _ in service.asked] == ["Lönekrav?"]


def test_provider_errors_are_not_passed_to_the_client() -> None:
    error = LLMError("OpenRouter HTTP 402: insufficient credits on account acct_123")
    with client(FakeService(error)) as c:
        response = c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH)
    assert response.status_code == 502
    assert response.json() == {"detail": "model call failed"}


def test_an_unreadable_reply_is_a_502_not_a_success() -> None:
    with client(FakeService(Answer(kind="failed", text=""))) as c:
        response = c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH)
    assert response.status_code == 502


# --- phase 5: conversation memory (history) ---------------------------------------------


def test_earlier_questions_reach_the_service_and_none_means_none() -> None:
    service = FakeService()
    with client(service) as c:
        c.post("/ask", json={"question": "Och min make?"}, headers=AUTH)
        c.post(
            "/ask",
            json={"question": "Och min make?", "history": [" Jag har arbetstillstånd. "]},
            headers=AUTH,
        )
    assert service.histories == [[], ["Jag har arbetstillstånd."]]  # stripped like the question


def test_a_whole_conversation_is_accepted_up_to_a_bound() -> None:
    """A client may send the whole conversation; intake uses only the last few."""
    from permitnav.agent.intake import MAX_HISTORY, MAX_HISTORY_ACCEPTED

    service = FakeService()
    with client(service) as c:

        def status(history) -> int:
            body = {"question": "q?", "history": history}
            return c.post("/ask", json=body, headers=AUTH).status_code

        assert status(["q"] * (MAX_HISTORY + 1)) == 200  # more than intake reads: still fine
        assert status(["q"] * MAX_HISTORY_ACCEPTED) == 200
        assert status(["q"] * (MAX_HISTORY_ACCEPTED + 1)) == 422
        assert status(["x" * (MAX_QUESTION_CHARS + 1)]) == 422
        assert status([""]) == 422
        assert status("one string") == 422


def test_how_a_follow_on_was_understood_is_returned_to_the_asker() -> None:
    from permitnav.agent.intake import Intake

    rewritten = Answer(kind="answered", text="Svar [S1].", citations=CITATIONS)
    rewritten.intake = Intake(
        asked="Och min make?", question="Jag har arbetstillstånd. Kan min make komma hit?",
        rewritten=True, situation={"permit": "arbetstillstånd", "family": "make"},
    )  # fmt: skip
    with client(FakeService(rewritten)) as c:
        body = c.post(
            "/ask", json={"question": "Och min make?", "history": ["x"]}, headers=AUTH
        ).json()
    assert body["understood_as"] == "Jag har arbetstillstånd. Kan min make komma hit?"
    assert body["situation"] == {"permit": "arbetstillstånd", "family": "make"}
    with client() as c:  # a single question: nothing to show
        body = c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH).json()
    assert body["understood_as"] is None and body["situation"] == {}


def test_traces_record_how_many_earlier_questions_never_their_text(spans) -> None:
    secret = "Mitt namn är Anna och jag jobbar på Volvo."
    with client() as c:
        c.post("/ask", json={"question": "Och lönen?", "history": [secret]}, headers=AUTH)
    (ask,) = [s for s in spans.get_finished_spans() if s.name == "ask"]
    assert ask.attributes["permitnav.history_turns"] == 1
    for span in spans.get_finished_spans():
        assert all(secret not in str(v) for v in span.attributes.values())


# --- phase 6: the chat UI's endpoints ----------------------------------------------------


def test_a_token_can_be_checked_without_asking_a_question() -> None:
    service = FakeService()
    with client(service) as c:
        assert c.get("/auth-check").status_code == 401
        assert c.get("/auth-check", headers={"Authorization": "Bearer nope"}).status_code == 401
        assert c.get("/auth-check", headers=AUTH).json() == {"ok": True, "recorded": False}
    assert service.asked == []  # no question, no model call


def test_a_cited_source_is_returned_by_its_exact_version() -> None:
    """An older wording shares its unit with the current one: the citation carries the
    version, and the panel asks for it in a POST body (never a URL an access log keeps)."""
    with client() as c:
        assert c.post("/source", json={"version_id": 7}).status_code == 401
        body = c.post("/source", json={"version_id": 7}, headers=AUTH).json()
        assert body["text"] == "Arbetstillstånd får ges (older wording)"
        assert c.post("/source", json={"version_id": 8}, headers=AUTH).status_code == 404
        for bad in ({"version_id": 0}, {"version_id": "x"}, {}):
            assert c.post("/source", json=bad, headers=AUTH).status_code == 422
        assert c.get("/source", headers=AUTH).status_code in (404, 405)


def test_citations_carry_the_version_they_quote() -> None:
    cited = Answer(kind="answered", text="Svar [S1].", citations=[
        Citation("S1", "sfs:2005:716/6kap/2§", "6 kap. 2 §", "https://x", "law", "d", version_id=42)
    ])  # fmt: skip
    with client(FakeService(cited)) as c:
        body = c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH).json()
    assert body["citations"][0]["version_id"] == 42


def test_the_built_ui_is_served_and_the_api_still_wins(tmp_path) -> None:
    (tmp_path / "index.html").write_text("<title>PermitNav</title>", encoding="utf-8")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")
    with TestClient(create_app(FakeService(), token=TOKEN, web_dir=str(tmp_path))) as c:
        assert "PermitNav" in c.get("/").text
        notice = c.get("/privacy")  # the privacy notice: the same page, open without a token
        assert "PermitNav" in notice.text and notice.headers["cache-control"] == "no-cache"
        assert c.get("/privacy/x").status_code == 404
        mine = c.get("/account")  # a person's own account: the page asks who is signed in
        assert "PermitNav" in mine.text and mine.headers["cache-control"] == "no-cache"
        assert c.get("/assets/app.js").status_code == 200
        assert c.get("/health").json() == {"status": "ok"}
        assert c.post("/ask", json={"question": "q?"}).status_code == 401  # still protected
        assert c.get("/no-such-page").status_code == 404  # no catch-all
        moved = c.post("/ask/", json={"question": "q?"}, follow_redirects=False)
        assert moved.status_code == 307  # the API's trailing-slash redirect still works
    with TestClient(create_app(FakeService(), token=TOKEN, web_dir=str(tmp_path / "none"))) as c:
        assert c.get("/").status_code == 404  # no build: API only


# --- phase 6 slice 2: progress as server-sent events -------------------------------------


def events(body: str) -> list[tuple[str, dict]]:
    import json

    out = []
    for block in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        out.append((lines["event"], json.loads(lines["data"])))
    return out


def test_the_stream_sends_each_stage_then_the_answer() -> None:
    with client() as c:
        body = {"question": "Och lönen?", "history": ["Jag har arbetstillstånd."]}
        r = c.post("/ask/stream", json=body, headers=AUTH)
    assert r.headers["content-type"].startswith("text/event-stream")
    assert "no-transform" in r.headers["cache-control"]  # proxies must not buffer or compress it
    got = events(r.text)
    assert [d["stage"] for e, d in got if e == "stage"] == ["understanding", "searching", "writing"]
    kind, answer = got[-1]
    assert kind == "answer" and answer["text"] == "Svar [S1]." and answer["citations"]


def test_a_failure_arrives_as_an_error_event_and_auth_comes_first() -> None:
    with client(FakeService(LLMError("OpenRouter HTTP 402: billing details"))) as c:
        assert c.post("/ask/stream", json={"question": "q?"}).status_code == 401
        assert c.post("/ask/stream", json={"question": ""}, headers=AUTH).status_code == 422
        got = events(c.post("/ask/stream", json={"question": "q?"}, headers=AUTH).text)
    assert got[-1] == ("error", {"status": 502, "message": "model call failed"})  # no billing text


def test_a_streamed_question_is_one_trace(spans) -> None:
    with client() as c:
        c.post("/ask/stream", json={"question": "Lönekrav?"}, headers=AUTH)
    finished = spans.get_finished_spans()
    (root,) = [s for s in finished if s.parent is None]
    (ask,) = [s for s in finished if s.name == "ask"]
    assert root.name.startswith("POST") and ask.context.trace_id == root.context.trace_id
    assert ask.attributes["permitnav.streamed"] is True


class SlowService(FakeService):
    """Stages a little apart, recording how far it got."""

    def __init__(self) -> None:
        super().__init__()
        self.reached: list[str] = []
        self.stopped = False

    def answer(self, question, as_of, history, progress=None):
        import time

        import anyio

        from permitnav.api import ClientGone

        try:
            for stage in ("searching", "writing"):
                if progress:
                    progress(stage)
                self.reached.append(stage)
                time.sleep(0.8)  # a model call's worth of time
        except (ClientGone, anyio.BrokenResourceError, anyio.ClosedResourceError):
            self.stopped = True  # told the client left, or nobody listens to its stages
            raise
        return super().answer(question, as_of, history)


@contextmanager
def served(app) -> Iterator[str]:
    """The app on a real server (uvicorn), reached over a real connection: the test client
    never reports a disconnect."""
    # The server takes the socket itself: a port that was only looked up could be somebody
    # else's by the time it is used, with other tests running beside this one.
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
    thread = threading.Thread(target=server.run, args=([listener],), daemon=True)
    thread.start()
    try:
        deadline = time.time() + 10
        while not server.started:
            assert thread.is_alive() and time.time() < deadline, "the server did not start"
            time.sleep(0.05)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
        listener.close()


def leave_at(stage: str, url: str, body: dict, headers: dict[str, str]) -> None:
    """Ask over a stream and hang up as soon as `stage` is announced."""
    with httpx.stream("POST", f"{url}/ask/stream", json=body, headers=headers, timeout=5) as r:
        assert r.status_code == 200
        assert any(line == f'data: {{"stage": "{stage}"}}' for line in r.iter_lines())


def wait_for(done: Callable[[], object], timeout_s: float = 5.0) -> None:
    deadline = time.time() + timeout_s
    while not done():
        assert time.time() < deadline, "it did not happen in time"
        time.sleep(0.05)


def test_a_client_that_goes_away_stops_the_answer_at_the_next_stage() -> None:
    """Deleting a conversation aborts the request; the server must not keep paying for
    model calls nobody will read."""
    service = SlowService()
    with served(create_app(service, token=TOKEN)) as url:
        leave_at("searching", url, {"question": "q?"}, AUTH)
        wait_for(lambda: service.stopped)
        assert service.reached == ["searching"]  # never started writing


def test_an_answer_finished_after_the_client_left_is_recorded_as_undelivered() -> None:
    service = SlowService()
    with served(create_app(service, token=TOKEN)) as url:
        leave_at("writing", url, {"question": "q?"}, AUTH)
        wait_for(lambda: hasattr(service, "recorded"))
        assert not service.stopped and [k for k, _, _ in service.recorded] == ["answered"]
        assert service.undelivered == [True]
        # Somebody who stays gets the answer, and it is recorded as any other.
        r = httpx.post(f"{url}/ask/stream", json={"question": "q?"}, headers=AUTH, timeout=10)
        assert events(r.text)[-1][0] == "answer"
        assert service.undelivered == [True, False]


# --- phase 6 slice 3: feedback with consent -----------------------------------------------

CODE = "c" * 43
CASE = {
    "consent": True, "withdraw_code": CODE, "question": "Lönekrav?", "answer": "Svar [S1].",
    "comment": "Fel belopp.", "kind": "answered", "as_of": "2026-11-25",
    "cited": ["sfs:2005:716/6kap/2§"],
}  # fmt: skip


def test_feedback_is_saved_only_with_the_explicit_consent() -> None:
    service = FakeService()
    with client(service) as c:
        assert c.post("/feedback", json=CASE).status_code == 401
        assert c.post("/feedback", json=CASE, headers=AUTH).json() == {"saved": True}
        for consent in (False, None, "yes", 1, "true"):
            refused = c.post("/feedback", json={**CASE, "consent": consent}, headers=AUTH)
            assert refused.status_code == 422, consent
        for missing in ("consent", "withdraw_code"):
            without = {k: v for k, v in CASE.items() if k != missing}
            assert c.post("/feedback", json=without, headers=AUTH).status_code == 422
        weak = {**CASE, "withdraw_code": "short"}
        assert c.post("/feedback", json=weak, headers=AUTH).status_code == 422
    assert list(service.feedback) == [CODE] and service.feedback[CODE].question == "Lönekrav?"


def test_identifying_text_is_refused_with_a_message_for_the_person() -> None:
    with client() as c:
        r = c.post("/feedback", json={**CASE, "comment": "mejla anna@example.com"}, headers=AUTH)
    assert r.status_code == 422 and "email address" in r.json()["detail"]


def test_a_submission_is_withdrawn_with_the_code_it_was_saved_under() -> None:
    with client() as c:
        c.post("/feedback", json=CASE, headers=AUTH)
        mine = {"withdraw_code": CODE}
        assert c.post("/feedback/withdraw", json=mine).status_code == 401
        other = {"withdraw_code": "d" * 43}
        assert c.post("/feedback/withdraw", json=other, headers=AUTH).status_code == 404
        assert c.post("/feedback/withdraw", json=mine, headers=AUTH).json() == {"withdrawn": True}
        assert c.post("/feedback/withdraw", json=mine, headers=AUTH).status_code == 404


def test_feedback_leaves_no_trace_and_no_log_line(spans, caplog) -> None:
    import logging

    with caplog.at_level(logging.DEBUG), client() as c:
        c.post("/feedback", json={**CASE, "question": "En ovanlig formulering xyzzy"}, headers=AUTH)
        c.post("/feedback/withdraw", json={"withdraw_code": CODE}, headers=AUTH)
    assert spans.get_finished_spans() == ()  # the sampler keeps only questions
    assert "xyzzy" not in caplog.text
    ours = [r for r in caplog.records if r.name.startswith(("permitnav", "uvicorn"))]
    assert not any("feedback" in r.getMessage().lower() for r in ours)  # the client's own aside


def test_the_feedback_endpoints_are_kept_out_of_the_access_log() -> None:
    import logging

    with client():
        access = logging.getLogger("uvicorn.access")

        def kept(path: str) -> bool:
            args = ("203.0.113.9:5000", "POST", path, "1.1", 200)
            record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "%s", args, None)
            return access.filter(record) is not False

        assert not kept("/feedback") and not kept("/feedback/withdraw")
        assert not kept("/feedback/") and not kept("/feedback?x=1") and kept("/feedbacks")
        assert kept("/ask/stream") and kept("/health")
    caddy = (Path(__file__).parent.parent / "deploy" / "Caddyfile").read_text(encoding="utf-8")
    assert "log_skip @feedback\n" in caddy and "@feedback path /feedback /feedback/*" in caddy
    # a failed request too (Caddy writes errors to a second log unless they are handled)
    assert "handle_errors {" in caddy and "log_skip @feedback_failed" in caddy


def test_a_reached_spend_cap_is_a_429_with_a_plain_message(caplog) -> None:
    from permitnav.api import SPEND_CAP_MESSAGE
    from permitnav.spend import SpendCapReached

    reached = SpendCapReached("today's model spend has reached the cap of $5.00")
    with client(FakeService(reached)) as c:
        response = c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH)
        got = events(c.post("/ask/stream", json={"question": "q?"}, headers=AUTH).text)
    assert response.status_code == 429
    assert response.json() == {"detail": SPEND_CAP_MESSAGE}
    assert got[-1] == ("error", {"status": 429, "message": SPEND_CAP_MESSAGE})
    assert "question declined" in caplog.text  # an error in the log: it usually means a leak


MAINTAINER = "maintainer-token-of-at-least-32-characters"
MINE = {"Authorization": f"Bearer {MAINTAINER}"}
CONVERSATION = "c0nversation-id-0001"


class ModeService(FakeService):
    """Notes the trace content mode in force while the question is being answered."""

    def answer(self, question, as_of, history, progress=None):
        from permitnav import tracing

        self.modes = [*getattr(self, "modes", []), tracing.content_mode()]
        with tracing.span("answer") as current:
            tracing.text(current, input=question)
        return super().answer(question, as_of, history, progress)


def both(service: FakeService | None = None) -> TestClient:
    app = create_app(service or FakeService(), token=TOKEN, maintainer_token=MAINTAINER)
    return TestClient(app)


def test_the_maintainers_token_is_accepted_everywhere_the_ordinary_one_is() -> None:
    with both() as c:
        assert c.get("/auth-check", headers=MINE).json() == {"ok": True, "recorded": True}
        assert c.get("/auth-check", headers=AUTH).json() == {"ok": True, "recorded": False}
        assert c.post("/ask", json={"question": "Lönekrav?"}, headers=MINE).status_code == 200
        assert c.post("/source", json={"version_id": 7}, headers=MINE).status_code == 200
        wrong = {"Authorization": f"Bearer {MAINTAINER}x"}
        assert c.get("/auth-check", headers=wrong).status_code == 401
        assert c.get("/auth-check").status_code == 401


def test_only_the_maintainers_own_question_is_traced_with_its_text(spans) -> None:
    service = ModeService()
    with both(service) as c:
        c.post("/ask", json={"question": "Min egen fråga?"}, headers=MINE)
        c.post("/ask", json={"question": "Någon annans fråga?"}, headers=AUTH)
        with c.stream(
            "POST", "/ask/stream", json={"question": "Min strömmade?"}, headers=MINE
        ) as mine:
            mine.read()
        with c.stream(
            "POST", "/ask/stream", json={"question": "Annans strömmade?"}, headers=AUTH
        ) as theirs:
            theirs.read()
    assert service.modes == ["full", "metadata", "full", "metadata"]
    recorded = str([dict(s.attributes or {}) for s in spans.get_finished_spans()])
    assert "Min egen fråga?" in recorded and "Min strömmade?" in recorded
    assert "annans" not in recorded.lower()
    asks = [dict(s.attributes or {}) for s in spans.get_finished_spans() if s.name == "ask"]
    assert [a.get("langfuse.user.id") for a in asks] == ["maintainer", None, "maintainer", None]


def test_without_a_maintainer_token_nobody_is_recorded(spans, monkeypatch) -> None:
    service = ModeService()
    with client(service) as c:
        assert c.get("/auth-check", headers=AUTH).json()["recorded"] is False
        c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH)
    assert service.modes == ["metadata"]
    monkeypatch.delenv("API_TOKEN", raising=False)
    monkeypatch.setenv("PERMITNAV_ALLOW_NO_AUTH", "1")
    with TestClient(create_app(ModeService(), token=None)) as c:  # local use without tokens
        assert c.get("/auth-check").json() == {"ok": True, "recorded": False}


@pytest.mark.parametrize("bad", [TOKEN, "short"])
def test_the_maintainers_token_must_be_a_secret_of_its_own(bad: str) -> None:
    app = create_app(FakeService(), token=TOKEN, maintainer_token=bad)
    with pytest.raises(RuntimeError, match="MAINTAINER_TOKEN"), TestClient(app):
        pass


def test_the_maintainers_token_comes_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("MAINTAINER_TOKEN", f" {MAINTAINER} ")
    with client() as c:
        assert c.get("/auth-check", headers=MINE).json()["recorded"] is True
    monkeypatch.setenv("MAINTAINER_TOKEN", "")
    with client() as c:
        assert c.get("/auth-check", headers=MINE).status_code == 401


def test_a_conversations_questions_share_a_session(spans) -> None:
    with client() as c:
        for question in ("Lönekrav?", "Och för min make?"):
            body = {"question": question, "conversation": CONVERSATION}
            assert c.post("/ask", json=body, headers=AUTH).status_code == 200
        c.post("/ask", json={"question": "Utan id?"}, headers=AUTH)  # an older page: still answered
    asks = [dict(s.attributes or {}) for s in spans.get_finished_spans() if s.name == "ask"]
    assert [a.get("langfuse.session.id") for a in asks] == [CONVERSATION, CONVERSATION, None]


@pytest.mark.parametrize("conversation", ["short", "x" * 65, "with spaces in the id!", 7, ""])
def test_a_conversation_id_cannot_carry_text(conversation) -> None:
    with client() as c:
        body = {"question": "Lönekrav?", "conversation": conversation}
        assert c.post("/ask", json=body, headers=AUTH).status_code == 422


def test_an_answer_names_its_trace_and_is_recorded_for_online_evals(spans) -> None:
    service = FakeService()
    with client(service) as c:
        body = c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH).json()
    (ask,) = [s for s in spans.get_finished_spans() if s.name == "ask"]
    assert body["trace_id"] == format(ask.context.trace_id, "032x")
    assert service.recorded == [("answered", "Lönekrav?", body["trace_id"])]


def test_a_failed_answer_is_recorded_too(spans) -> None:
    service = FakeService(Answer(kind="failed", text="", problem="not JSON"))
    with client(service) as c:
        assert c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH).status_code == 502
    assert [kind for kind, _, _ in service.recorded] == ["failed"]


def test_recording_can_never_cost_the_answer(caplog) -> None:
    class Broken(FakeService):
        def record(self, answer, question, history, trace_id, undelivered=False) -> None:
            raise RuntimeError(f"cannot record {question}")

    with client(Broken()) as c:
        reply = c.post("/ask", json={"question": "Hemlig fråga?"}, headers=AUTH)
    assert reply.status_code == 200 and reply.json()["kind"] == "answered"
    assert "RuntimeError" in caplog.text and "Hemlig" not in caplog.text


def test_a_rating_is_a_click_and_the_trace_it_belongs_to() -> None:
    service = FakeService()
    trace = "0123456789abcdef0123456789abcdef"
    with client(service) as c:
        assert c.post("/rating", json={"helpful": True}).status_code == 401
        saved = c.post("/rating", json={"helpful": True, "trace_id": trace}, headers=AUTH)
        assert saved.status_code == 200 and saved.json() == {"saved": True}
        assert c.post("/rating", json={"helpful": False}, headers=AUTH).status_code == 200
        for bad in (
            {"helpful": "yes"},
            {"helpful": 1},
            {},
            {"helpful": True, "trace_id": "not a trace id"},
            {"helpful": True, "trace_id": trace.upper()},
            {"helpful": True, "trace_id": trace + "\nmore"},
        ):
            assert c.post("/rating", json=bad, headers=AUTH).status_code == 422, bad
    assert service.ratings == [(trace, True), (None, False)]


def test_a_rating_that_cannot_be_recorded_is_not_an_error_page(caplog) -> None:
    class Broken(FakeService):
        def rate(self, trace_id, helpful, count=True) -> bool:
            raise RuntimeError("database away")

    with client(Broken()) as c:
        reply = c.post("/rating", json={"helpful": True}, headers=AUTH)
    assert reply.status_code == 200 and reply.json() == {"saved": False}  # the buttons stay
    assert "rating not recorded: RuntimeError" in caplog.text
    uncounted = FakeService()
    uncounted.counts = False  # the database was away: the service says so
    with client(uncounted) as c:
        reply = c.post("/rating", json={"helpful": True}, headers=AUTH)
    assert reply.json() == {"saved": False}


def test_an_answer_says_when_it_was_recorded_with_its_text() -> None:
    with both() as c:
        mine = c.post("/ask", json={"question": "Lönekrav?"}, headers=MINE).json()
        theirs = c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH).json()
    assert (mine["recorded"], theirs["recorded"]) == (True, False)


def test_the_traces_are_flushed_even_when_closing_the_service_fails(monkeypatch) -> None:
    from permitnav import tracing

    class Failing(FakeService):
        def close(self) -> None:
            raise RuntimeError("stuck")

    flushed: list[bool] = []
    monkeypatch.setattr(tracing, "flush", lambda: flushed.append(True))
    with pytest.raises(RuntimeError, match="stuck"), client(Failing()):
        pass
    assert flushed == [True]


def test_shutting_down_lets_the_service_finish_its_online_evals() -> None:
    class Closing(FakeService):
        closed = False

        def close(self) -> None:
            self.closed = True

    service = Closing()
    with client(service):
        assert not service.closed
    assert service.closed


def test_the_first_row_of_the_maintainers_trace_shows_the_question_and_answer(spans) -> None:
    """A list of traces shows the first span's input and output: the HTTP request's."""
    with both() as c:
        mine = {"question": "Min egen fråga?", "conversation": CONVERSATION}
        c.post("/ask", json=mine, headers=MINE)
        with c.stream("POST", "/ask/stream", json=mine, headers=MINE) as streamed:
            streamed.read()
        theirs = {"question": "Någon annans fråga?", "conversation": CONVERSATION}
        c.post("/ask", json=theirs, headers=AUTH)
        with c.stream("POST", "/ask/stream", json=theirs, headers=AUTH) as streamed:
            streamed.read()
    tops = [dict(s.attributes or {}) for s in spans.get_finished_spans() if s.parent is None]
    assert len(tops) == 4
    by_path = sorted(tops, key=lambda a: "langfuse.user.id" not in a)
    for top in by_path[:2]:  # the maintainer's: plain and streamed
        assert json.loads(str(top["langfuse.observation.input"])) == "Min egen fråga?"
        assert json.loads(str(top["langfuse.observation.output"])) == "Svar [S1]."
        assert top["langfuse.user.id"] == "maintainer"
        assert top["langfuse.session.id"] == CONVERSATION
    for top in by_path[2:]:  # anyone else's: the conversation, never a text
        assert "langfuse.observation.input" not in top
        assert "langfuse.observation.output" not in top
        assert "langfuse.user.id" not in top
        assert top["langfuse.session.id"] == CONVERSATION


def test_a_maintainers_question_that_fails_shows_as_failed_on_the_first_row(spans) -> None:
    from permitnav.llm.port import LLMError

    service = FakeService(LLMError("OpenRouter HTTP 402: account acct_123 has no credit"))
    with both(service) as c:
        ask = {"question": "Min egen fråga?"}
        assert c.post("/ask", json=ask, headers=MINE).status_code == 502
        with c.stream("POST", "/ask/stream", json=ask, headers=MINE) as streamed:
            assert streamed.status_code == 200 and "event: error" in streamed.read().decode()
        assert c.post("/ask", json=ask, headers=AUTH).status_code == 502
    tops = [dict(s.attributes or {}) for s in spans.get_finished_spans() if s.parent is None]
    mine = [t for t in tops if "langfuse.observation.input" in t]
    assert len(tops) == 3 and len(mine) == 2  # nothing on the other person's
    for top in mine:
        failed = {"error": 502, "detail": "model call failed"}
        assert json.loads(str(top["langfuse.observation.output"])) == failed
        assert top["langfuse.observation.level"] == "ERROR"
    assert "acct_123" not in str(tops)  # the provider's message is never recorded


def test_a_caller_cannot_choose_whether_or_under_which_parent_it_is_traced(spans) -> None:
    parent = {"traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"}
    with client() as c:
        assert c.get("/health", headers=parent).status_code == 200
        assert c.get("/auth-check", headers={**AUTH, **parent}).status_code == 200
    assert spans.get_finished_spans() == ()  # asking to be traced does not make it so
    unsampled = {"traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-00"}
    with client() as c:
        c.post("/ask", json={"question": "Lönekrav?"}, headers={**AUTH, **unsampled})
    assert "ask" in [s.name for s in spans.get_finished_spans()]  # nor can it opt out


def test_the_kind_is_a_tag_on_the_trace_and_the_judges_fate_an_attribute(spans) -> None:
    from permitnav.llm.port import LLMError

    with client() as c:
        c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH)
    service = FakeService(LLMError("OpenRouter HTTP 500: upstream"))
    with client(service) as c:
        c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH)
    failed = FakeService(Answer(kind="failed", text="", problem="not JSON"))
    failed.judge = "ineligible"
    with client(failed) as c:
        c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH)
    finished = spans.get_finished_spans()
    asks = [dict(s.attributes or {}) for s in finished if s.name == "ask"]
    tops = [dict(s.attributes or {}) for s in finished if s.parent is None]
    # ... beside whose question it was, as a label: here the shared access token's
    # ... and one word for its subject, "unknown" where no source says
    expected = [
        ["kind:answered", "traffic:token", "topic:work_permit"],
        ["kind:error", "traffic:token", "topic:unknown"],
        ["kind:failed", "traffic:token", "topic:unknown"],
    ]
    assert [list(a["langfuse.trace.tags"]) for a in asks] == expected
    assert [list(t["langfuse.trace.tags"]) for t in tops] == expected  # the first row too
    assert [a.get("permitnav.judge") for a in asks] == ["queued", None, "ineligible"]
    assert len(service.failures) == 1 and not hasattr(service, "recorded")  # counted as an error


def test_the_topic_comes_from_the_sources_and_brings_no_words_into_the_trace(spans) -> None:
    from permitnav.answering.context import Source
    from permitnav.topics import TOPICS

    secret = "Jag heter Anna och vill bli svensk medborgare"
    text = "Uppehållstillstånd för din make kräver försörjning."
    found = Source("S1", "sfs:2005:716/5kap/3§", 1, "retrieved", "law", text, "u", text, "d")
    service = FakeService(Answer(kind="not_settled", text=text, sources=[found]))
    with client(service) as c:
        c.post("/ask", json={"question": secret}, headers=AUTH)
        with c.stream("POST", "/ask/stream", json={"question": secret}, headers=AUTH) as streamed:
            streamed.read()
    finished = spans.get_finished_spans()
    tagged = [a for s in finished if "langfuse.trace.tags" in (a := dict(s.attributes or {}))]
    assert len(tagged) == 4  # each question's `ask` span and its first row
    for attributes in tagged:
        tags = list(attributes["langfuse.trace.tags"])
        assert tags == ["kind:not_settled", "traffic:token", "topic:family"]
        assert tags[-1].removeprefix("topic:") in TOPICS
    everything = str([(s.name, dict(s.attributes or {}), s.events) for s in finished])
    assert "Anna" not in everything and "försörjning" not in everything


def test_a_failure_that_cannot_be_recorded_still_gets_its_error_reply(caplog) -> None:
    from permitnav.llm.port import LLMError

    class Broken(FakeService):
        def record_failure(self, trace_id) -> None:
            raise RuntimeError("database away")

    with client(Broken(LLMError("OpenRouter HTTP 500: upstream"))) as c:
        assert c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH).status_code == 502
    assert "failure not recorded for online evals: RuntimeError" in caplog.text


def test_any_crash_while_answering_is_counted_as_a_question_without_an_answer(spans) -> None:
    service = FakeService(RuntimeError("database away"))
    with TestClient(create_app(service, token=TOKEN), raise_server_exceptions=False) as c:
        assert c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH).status_code == 500
    (ask,) = [dict(s.attributes or {}) for s in spans.get_finished_spans() if s.name == "ask"]
    assert list(ask["langfuse.trace.tags"]) == ["kind:error", "traffic:token", "topic:unknown"]
    assert len(service.failures) == 1  # or an outage would show as a day of valid outputs


def test_a_crash_is_logged_by_its_type_and_place_never_by_its_message(caplog, spans) -> None:
    # An exception's text can repeat what it was working on; a traceback prints it.
    secret = "Mitt namn är Anna och jag jobbar på Volvo"
    service = FakeService(RuntimeError(f"could not store {secret!r}"))
    with TestClient(create_app(service, token=TOKEN), raise_server_exceptions=False) as c:
        plain = c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH)
        with c.stream("POST", "/ask/stream", json={"question": "Lönekrav?"}, headers=AUTH) as r:
            streamed = r.read().decode()
    assert plain.status_code == 500 and plain.json() == {"detail": "the answer failed"}
    assert "the answer failed" in streamed and secret not in streamed
    crashes = [r for r in caplog.records if r.getMessage().startswith("request crashed")]
    assert len(crashes) == 2
    for record in crashes:
        # Our own frames, file and line only: enough to find the call, nothing of its data.
        assert record.getMessage().startswith("request crashed: RuntimeError at permitnav/api.py:")
        assert record.getMessage().count("permitnav/api.py:") >= 2  # the path through our code
        assert " > tests/test_api.py:" in record.getMessage()  # then where it was raised
        assert record.exc_info is None  # no traceback
    assert secret not in caplog.text and "Traceback" not in caplog.text
    for span in spans.get_finished_spans():
        assert secret not in str(dict(span.attributes or {}))


def test_a_crash_outside_answering_is_logged_without_its_message_too(caplog) -> None:
    secret = "Failing row contains (Anna, Volvo, ...)"

    class Broken(FakeService):
        def save_feedback(self, case, new=True) -> bool:
            raise RuntimeError(secret)

        def withdraw_feedback(self, code: str) -> bool:
            raise RuntimeError(secret)

        def source(self, version_id: int):
            raise RuntimeError(secret)

    with TestClient(create_app(Broken(), token=TOKEN), raise_server_exceptions=False) as c:
        saved = c.post("/feedback", json=CASE, headers=AUTH)
        withdrawn = c.post(
            "/feedback/withdraw", json={"withdraw_code": CASE["withdraw_code"]}, headers=AUTH
        )
        opened = c.post("/source", json={"version_id": 7}, headers=AUTH)
    assert [r.status_code for r in (saved, withdrawn, opened)] == [500, 500, 500]
    assert secret not in saved.text + withdrawn.text + opened.text
    assert secret not in caplog.text and "Traceback" not in caplog.text
    # A report's failure names no place: with the moment of the request it could be matched.
    assert "feedback not saved: RuntimeError" in caplog.messages
    assert "feedback not withdrawn: RuntimeError" in caplog.messages
    assert any(m.startswith("request crashed: RuntimeError at ") for m in caplog.messages)


def test_an_unexpected_error_anyone_logs_says_its_kind_and_place_never_its_text(caplog) -> None:
    # Outside the handlers that call `_crashed`, an error reaches uvicorn ("Exception in ASGI
    # application", with the traceback) or a library's log.exception; its text can repeat a
    # row or a question. Once the app is made, every such record says only kind and place.
    create_app(FakeService(), token=TOKEN)
    secret = "Failing row contains (Anna, Volvo, dömd 2019)"

    def store() -> None:
        try:
            raise ValueError(secret)
        except ValueError as inner:
            raise RuntimeError(f"export failed: {secret}") from inner

    try:
        store()
    except RuntimeError as error:
        logging.getLogger("uvicorn.error").error("Exception in ASGI application\n", exc_info=error)
    try:
        store()
    except RuntimeError:
        logging.getLogger("some.library").exception("could not finish %s", "the export")

    asgi, library = caplog.records[-2:]
    assert asgi.getMessage().startswith(
        "Exception in ASGI application [RuntimeError from ValueError at tests/test_api.py:"
    )
    assert library.getMessage().startswith(
        "could not finish %s [RuntimeError from ValueError at tests/test_api.py:"
    )
    for record in (asgi, library):
        assert record.exc_info is None and record.exc_text is None
    assert secret not in caplog.text and "Traceback" not in caplog.text
    assert "Anna" not in caplog.text


def test_making_the_app_twice_installs_one_record_factory() -> None:
    create_app(FakeService(), token=TOKEN)
    first = logging.getLogRecordFactory()
    create_app(FakeService(), token=TOKEN)
    assert logging.getLogRecordFactory() is first
    record = logging.getLogger("x").makeRecord(
        "x", logging.INFO, "f", 1, "plain %s", ("text",), None
    )
    assert record.getMessage() == "plain text"  # a record without an exception is untouched


def test_failures_that_bypass_exc_info_are_said_without_their_text_too(caplog) -> None:
    create_app(FakeService(), token=TOKEN)
    secret = "Failing row contains (Anna, Volvo)"
    # uvicorn logs a failed startup as the traceback's text (Starlette's format_exc)
    try:
        raise RuntimeError(secret)
    except RuntimeError:
        text = traceback.format_exc()
    logging.getLogger("uvicorn.error").error(text)
    # asyncio: the exception's repr in later lines of the message, and exc_info
    try:
        raise ValueError(secret)
    except ValueError as error:
        logging.getLogger("asyncio").error(
            f"Task exception was never retrieved\nfuture: <Task exception={error!r}>",
            exc_info=error,
        )
    # a crashed thread goes through logging, not straight to stderr
    worker = threading.Thread(target=lambda: (_ for _ in ()).throw(KeyError(secret)), name="w")
    worker.start()
    worker.join()
    # a template that cannot be formatted no longer raises in the caller
    try:
        raise OSError(secret)
    except OSError:
        logging.getLogger("lib").exception("failed for %d", "not a number")

    startup, task, thread, unformattable = [r.getMessage() for r in caplog.records[-4:]]
    assert startup.startswith("failed [RuntimeError at tests/test_api.py:")
    assert task.startswith("Task exception was never retrieved [ValueError at tests/test_api.py:")
    assert thread.startswith("a background thread crashed [KeyError at ")
    assert unformattable.startswith("failed for %d [OSError at tests/test_api.py:")
    assert (
        secret not in caplog.text and "Traceback" not in caplog.text and "Anna" not in caplog.text
    )


@pytest.mark.parametrize(
    ("environment", "served"),
    [("production", False), (" production ", False), ("development", True), (None, True)],
)
def test_the_api_documentation_is_not_served_in_production(
    monkeypatch: pytest.MonkeyPatch, environment: str | None, served: bool
) -> None:
    """The production site answers 404 on every address of FastAPI's documentation, with a
    token or without; anywhere else they open. Nothing else about the API changes."""
    if environment is None:
        monkeypatch.delenv("PERMITNAV_ENV", raising=False)
    else:
        monkeypatch.setenv("PERMITNAV_ENV", environment)
    with TestClient(create_app(FakeService(), token=TOKEN, web_dir=None)) as client:
        for path in sorted(API_DOCS):
            for headers in ({}, AUTH):
                assert client.get(path, headers=headers).status_code == (200 if served else 404), (
                    path
                )
        assert client.get("/health").status_code == 200
        assert client.post("/ask", json={"question": "Q?"}, headers=AUTH).status_code == 200
