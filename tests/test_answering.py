"""Answering: context assembly, prompt, parsing, citation checks, the OpenRouter adapter."""

from __future__ import annotations

import dataclasses
import email.message
import io
import json
from datetime import date

import psycopg
import pytest

from permitnav.answering.answerer import AnswerConfig, Answerer, _json_object, parse_answer
from permitnav.answering.context import Context, Source, _section_of, build_context
from permitnav.corpus.indexing import build_chunks, embed_chunks
from permitnav.llm import openrouter
from permitnav.llm.fake import ScriptedLLM
from permitnav.llm.openrouter import LLMError, OpenRouterLLM
from permitnav.llm.port import Completion, CompletionRequest
from permitnav.retrieval.retriever import Retriever
from tests.test_ingest import FIXTURE, ingest
from tests.test_retriever import FAKE

# --- parsing (no database) --------------------------------------------------------------------


def context_with(*texts: str) -> Context:
    return Context(
        sources=[
            Source(
                f"S{i}",
                f"sfs:2005:716/6kap/{i}§",
                i,
                "retrieved",
                "law",
                f"6 kap. {i} §",
                "https://x",
                text,
                "applies from 2026-06-01",
            )
            for i, text in enumerate(texts, start=1)
        ]
    )


def reply(obj: dict) -> Completion:
    return Completion(text=json.dumps(obj, ensure_ascii=False), model="m")


def test_citations_to_unknown_sources_are_removed() -> None:
    ctx = context_with("Lönen ska vara minst 90 procent av medianlönen.")
    answer = parse_answer(
        reply({"kind": "answered", "answer": "At least 90 percent [S1] [S7]."}), ctx
    )
    assert answer.text == "At least 90 percent [S1]."
    assert answer.dropped_markers == ["S7"]
    assert [c.unit_id for c in answer.citations] == ["sfs:2005:716/6kap/1§"]


def test_only_exact_quotes_are_shown() -> None:
    ctx = context_with("Lönen ska vara minst 90 procent av medianlönen.")
    good = {
        "source": "S1",
        "swedish": "minst 90  procent av medianlönen",
        "translation": "at least 90 percent",
    }
    answer = parse_answer(reply({"kind": "answered", "answer": "Yes [S1].", "quotes": [good]}), ctx)
    assert answer.citations[0].quote == good["swedish"]
    invented = {"source": "S1", "swedish": "minst 80 procent", "translation": "at least 80 percent"}
    answer = parse_answer(
        reply({"kind": "answered", "answer": "Yes [S1].", "quotes": [invented]}), ctx
    )
    assert answer.citations[0].quote == "" and answer.citations[0].translation == ""


def test_kinds_and_lenient_json() -> None:
    ctx = context_with("x")
    fenced = '```json\n{"kind": "out_of_scope", "answer": "I cannot help with asylum."}\n```'
    assert parse_answer(Completion(text=fenced, model="m"), ctx).kind == "out_of_scope"
    assert parse_answer(reply({"kind": "weird", "answer": "a"}), ctx).kind == "answered"
    assert parse_answer(Completion(text="no json at all", model="m"), ctx).kind == "failed"
    assert _json_object('text {"a": "brace } in \\"string\\""} after') == {
        "a": 'brace } in "string"'
    }


def test_statute_references_in_provisions_use_the_written_form() -> None:
    assert _section_of("sfs:2005:716/6kap/2§") == ("sfs:2005:716", "6", "2")
    assert _section_of("sfs:2005:716/5akap/2b§") == ("sfs:2005:716", "5 a", "2 b")
    assert _section_of("web:sv/x#y") is None


# --- with a database ----------------------------------------------------------------------------


@pytest.fixture
def stored(conn: psycopg.Connection) -> Retriever:
    ingest(conn, FIXTURE, 20)
    build_chunks(conn, "structure")
    embed_chunks(conn, FAKE)
    return Retriever(conn, FAKE)


@pytest.mark.db
def test_context_adds_only_the_transitional_points_that_concern_the_section(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    hits = stored.search("lönen medianlönen procent lönekravet", as_of=date(2026, 11, 20), k=1)
    assert hits[0].unit_id == "sfs:2005:716/6kap/2§"
    ctx = build_context(conn, hits, date(2026, 11, 20))
    provisions = [s.unit_id for s in ctx.sources if s.role == "transitional"]
    # Points 2 and 3 name 6 kap. 2 §; point 4 names 20 kap. and is left out; point 1 names none.
    assert "sfs:2026:295/övergång/2" in provisions
    assert "sfs:2026:295/övergång/3" in provisions
    assert "sfs:2026:295/övergång/4" not in provisions
    assert ctx.sources[0].dates == "applies from 2026-06-01"
    assert ctx.render().startswith("[S1] 6 kap. Arbetstillstånd, 2 §")


@pytest.mark.db
def test_context_follows_a_transitional_point_back_to_the_older_wording(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    query = "utlänning ansökt beviljats tillstånd före inresan"
    hits = [
        h
        for h in stored.search(query, as_of=date(2028, 2, 1), k=20)
        if h.unit_id.endswith("6kap/4§")
    ]
    ctx = build_context(conn, hits, date(2028, 2, 1))
    roles = [(s.role, s.unit_id) for s in ctx.sources]
    assert ("transitional", "sfs:2026:1687/övergång/2") in roles
    assert ("older_wording", "sfs:2005:716/6kap/4§") in roles


@pytest.mark.db
def test_a_retrieved_transitional_point_brings_the_sections_it_names_in_both_wordings(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    """Phase 4, slice 4: "… gäller 6 kap. 2 § första stycket 1 i den äldre lydelsen" is no use
    to the model without 6 kap. 2 § in today's wording and in the older one it keeps alive."""
    point, section = "sfs:2026:295/övergång/2", "sfs:2005:716/6kap/2§"
    current = conn.execute(
        "SELECT id, download_id FROM unit_version WHERE unit_id = %s AND NOT withdrawn"
        " AND pending IS DISTINCT FROM 'starts' AND valid_from <= '2026-11-20'"
        " AND (valid_to IS NULL OR valid_to > '2026-11-20') ORDER BY valid_from DESC LIMIT 1",
        (section,),
    ).fetchone()
    assert current is not None
    older = conn.execute(
        "INSERT INTO unit_version (unit_id, text, text_hash, time_basis, valid_from, valid_to,"
        " amended_by, observed_from, download_id) VALUES (%s, 'Äldre lydelse: god försörjning.',"
        " 'h', 'valid', '2023-11-01', '2026-06-01', '2022:1847', now(), %s) RETURNING id",
        (section, current[1]),
    ).fetchone()
    assert older is not None
    conn.execute(
        "INSERT INTO unit_link (from_unit_id, to_version_id, kind)"
        " VALUES (%s, %s, 'transitional_ended')",
        (point, older[0]),
    )
    query = "förlängning arbetstillstånd registrerats Migrationsverket senast 1 december 2026"
    hits = [h for h in stored.search(query, as_of=date(2026, 11, 20), k=30) if h.unit_id == point]
    assert hits, "the point itself is retrieved"
    roles = [
        (s.role, s.unit_id, s.version_id)
        for s in build_context(conn, hits, date(2026, 11, 20)).sources
    ]
    assert ("referenced", section, current[0]) in roles  # the wording that applies today
    assert ("older_wording", section, older[0]) in roles  # the one the point keeps alive


def _point_and_section_hits(stored: Retriever) -> tuple:
    query = "förlängning arbetstillstånd registrerats Migrationsverket senast 1 december 2026"
    hits = stored.search(query, as_of=date(2026, 11, 20), k=40)
    point = next(h for h in hits if h.unit_id == "sfs:2026:295/övergång/2")
    section = next(
        h
        for h in stored.search("lönen medianlönen procent lönekravet", as_of=date(2026, 11, 20))
        if h.unit_id == "sfs:2005:716/6kap/2§"
    )
    return point, section


@pytest.mark.db
def test_a_named_section_that_is_also_retrieved_keeps_its_place_as_a_hit(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    point, section = _point_and_section_hits(stored)
    sources = build_context(conn, [point, section], date(2026, 11, 20)).sources
    roles = [(s.role, s.unit_id) for s in sources if s.unit_id == section.unit_id]
    assert roles == [("retrieved", section.unit_id)]  # not shortened as a `referenced` source


@pytest.mark.db
def test_a_point_naming_its_statute_still_brings_the_section(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    point, _ = _point_and_section_hits(stored)
    conn.execute(  # "6 kap. 2 § utlänningslagen …": the statute's name follows the section
        "UPDATE unit_version SET text = replace(text, '6 kap. 2 § första stycket 1',"
        " '6 kap. 2 § utlänningslagen (2005:716) första stycket 1') WHERE id = %s",
        (point.version_id,),
    )
    units = [s.unit_id for s in build_context(conn, [point], date(2026, 11, 20)).sources]
    assert "sfs:2005:716/6kap/2§" in units


@pytest.mark.db
def test_sections_brought_by_points_have_a_budget(
    conn: psycopg.Connection, stored: Retriever, monkeypatch: pytest.MonkeyPatch
) -> None:
    from permitnav.answering import context

    point, _ = _point_and_section_hits(stored)
    monkeypatch.setattr(context, "MAX_NAMED", 0)
    assert [s.unit_id for s in build_context(conn, [point], date(2026, 11, 20)).sources] == [
        point.unit_id
    ]


@pytest.mark.db
def test_a_transitional_point_naming_no_section_brings_nothing(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    point = "sfs:2026:295/övergång/1"  # "Denna lag träder i kraft den 1 juni 2026."
    hits = [
        h
        for h in stored.search("träder i kraft 1 juni 2026", as_of=date(2026, 11, 20), k=40)
        if h.unit_id == point
    ]
    assert hits
    assert [s.unit_id for s in build_context(conn, hits, date(2026, 11, 20)).sources] == [point]


@pytest.mark.db
def test_answerer_sends_sources_and_the_date_and_returns_cited_answers(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    llm = ScriptedLLM(
        json.dumps({"kind": "answered", "answer": "Minst 90 procent av medianlönen [S1]."})
    )
    answerer = Answerer(conn, stored, llm, AnswerConfig(model="test-model", k=3))
    answer = answerer.answer("lönen medianlönen procent lönekravet", as_of=date(2026, 11, 20))
    (request,) = llm.requests
    assert answer.as_of == date(2026, 11, 20)  # the date its model was told: a judge's too
    assert request.model == "test-model"
    assert "as of 2026-11-20" in request.system
    assert "[S1] 6 kap. Arbetstillstånd, 2 §" in request.system
    assert request.messages == [{"role": "user", "content": "lönen medianlönen procent lönekravet"}]
    assert answer.kind == "answered"
    assert answer.citations[0].unit_id == "sfs:2005:716/6kap/2§"


# --- the OpenRouter adapter (network stubbed) ---------------------------------------------------


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args) -> None:
        return None


def test_openrouter_request_shape_and_cost(monkeypatch) -> None:
    sent = []

    def urlopen(request, timeout, context):
        sent.append(json.loads(request.data))
        return FakeResponse(
            json.dumps(
                {
                    "model": "anthropic/claude-haiku-5.5",
                    "choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2, "cost": 0.000012},
                }
            ).encode()
        )

    monkeypatch.setattr(openrouter.urllib.request, "urlopen", urlopen)
    result = OpenRouterLLM("key").complete(
        CompletionRequest(
            model="anthropic/claude-haiku-5.5",
            system="sys",
            messages=[{"role": "user", "content": "q"}],
        )
    )
    assert (result.text, result.input_tokens, result.output_tokens, result.cost_usd) == (
        "hi",
        10,
        2,
        0.000012,
    )
    body = sent[0]
    assert body["messages"][0] == {"role": "system", "content": "sys"}
    assert "temperature" not in body and "top_p" not in body  # current Claude models reject them
    assert "reasoning" not in body  # only sent when a request asks for it
    assert "response_format" not in body and "provider" not in body  # only with a schema

    schema = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}
    OpenRouterLLM("key").complete(
        CompletionRequest(
            model="anthropic/claude-haiku-5.5",
            system="sys",
            messages=[{"role": "user", "content": "q"}],
            response_schema=schema,
        )
    )
    assert sent[-1]["response_format"] == {
        "type": "json_schema",
        "json_schema": {"name": "reply", "strict": True, "schema": schema},
    }
    # Never an endpoint that would ignore the schema and send free text.
    assert sent[-1]["provider"] == {"require_parameters": True}
    sent.pop()

    OpenRouterLLM("key").complete(
        CompletionRequest(
            model="mistralai/mistral-large-4-0",
            system="sys",
            messages=[{"role": "user", "content": "q"}],
            reasoning_effort="low",
        )
    )
    assert sent[1]["reasoning"] == {"effort": "low"}


def test_openrouter_is_told_where_a_question_may_go_only_when_set(monkeypatch) -> None:
    sent = []

    def urlopen(request, timeout, context):
        sent.append(json.loads(request.data))
        reply = {"model": "m", "choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}]}
        return FakeResponse(json.dumps(reply).encode())

    monkeypatch.setattr(openrouter.urllib.request, "urlopen", urlopen)
    ask = CompletionRequest(model="m", system="s", messages=[{"role": "user", "content": "q"}])
    schema = {"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}

    OpenRouterLLM("key").complete(ask)
    assert "provider" not in sent[-1]  # unset: the request is what it always was
    monkeypatch.setenv("OPENROUTER_DATA_POLICY", " ZDR ")
    OpenRouterLLM("key").complete(ask)
    assert sent[-1]["provider"] == {"zdr": True, "data_collection": "deny"}
    OpenRouterLLM("key").complete(dataclasses.replace(ask, response_schema=schema))
    assert sent[-1]["provider"] == {  # together with what a schema asks of the routing
        "zdr": True,
        "data_collection": "deny",
        "require_parameters": True,
    }
    OpenRouterLLM("key", data_policy="").complete(ask)  # given: the environment is not read
    assert "provider" not in sent[-1]
    monkeypatch.setenv("OPENROUTER_DATA_POLICY", "strict")
    with pytest.raises(ValueError, match="OPENROUTER_DATA_POLICY"):  # a typo must not mean "off"
        OpenRouterLLM("key")


def test_openrouter_says_when_no_endpoint_took_the_request(monkeypatch) -> None:
    from permitnav.llm.port import LLMNotRouted

    def urlopen(request, timeout, context):
        raise openrouter.urllib.error.HTTPError(
            "u", 404, "Not Found", email.message.Message(), io.BytesIO(b'{"error":"No endpoints"}')
        )

    monkeypatch.setattr(openrouter.urllib.request, "urlopen", urlopen)
    ask = CompletionRequest(model="m", system="s", messages=[{"role": "user", "content": "q"}])
    with pytest.raises(LLMNotRouted, match="HTTP 404"):
        OpenRouterLLM("key", data_policy="zdr").complete(ask)


def test_openrouter_retries_rate_limits_then_gives_up(monkeypatch) -> None:
    import urllib.error

    calls = []

    def urlopen(request, timeout, context):
        calls.append(1)
        raise urllib.error.HTTPError(request.full_url, 429, "busy", {}, io.BytesIO(b"rate limited"))  # type: ignore[arg-type]

    monkeypatch.setattr(openrouter.urllib.request, "urlopen", urlopen)
    slept = []
    llm = OpenRouterLLM("key", retries=2, sleep=slept.append)
    with pytest.raises(LLMError, match="429"):
        llm.complete(CompletionRequest(model="m", system="s", messages=[]))
    assert len(calls) == 3 and slept == [2.0, 4.0]


def test_openrouter_needs_a_key() -> None:
    with pytest.raises(LLMError, match="OPENROUTER_API_KEY"):
        OpenRouterLLM("")


# --- regressions from the slice 6 code review (2026-11-22) -------------------------------------


def test_section_lists_ranges_and_other_statutes_in_provisions() -> None:
    from permitnav.answering.context import section_refs

    law = "sfs:2005:716"
    assert section_refs("5 kap. 1 § och 6 kap. 2 och 3 §§ i den äldre lydelsen", law) == {
        ("5", "1"),
        ("6", "2"),
        ("6", "3"),
    }
    assert ("10", "9") in section_refs("upphävda 10 kap. 1–17 §§ gäller", law)
    assert section_refs("6 kap. 2, 2 a och 3 §§", law) == {("6", "2"), ("6", "2 a"), ("6", "3")}
    assert section_refs("enligt 8 kap. 2 § utlänningsförordningen", law) == set()
    assert section_refs("enligt 8 kap. 2 § utlänningslagen", law) == {("8", "2")}


def test_grouped_and_ranged_citations_are_split_and_checked() -> None:
    ctx = context_with("a", "b", "c")
    answer = parse_answer(
        reply({"kind": "answered", "answer": "Yes [S1, S2] and [S2–S3] not [S1, S9]."}), ctx
    )
    assert answer.text == "Yes [S1][S2] and [S2][S3] not [S1]."
    assert answer.dropped_markers == ["S9"]
    assert [c.marker for c in answer.citations] == ["S1", "S2", "S3"]


def test_malformed_model_output_never_crashes() -> None:
    ctx = context_with("x")
    assert parse_answer(reply({"kind": "follow_up", "answer": None}), ctx).kind == "failed"
    assert parse_answer(reply({"kind": "answered"}), ctx).kind == "failed"
    odd = {"answer": "x [S1]", "quotes": 5}
    assert parse_answer(reply(odd), ctx).citations[0].quote == ""
    odd = {"answer": "x [S1]", "quotes": [{"source": ["S1"], "swedish": "x"}]}
    assert parse_answer(reply(odd), ctx).citations[0].quote == ""


def test_the_first_exact_quote_per_source_is_used() -> None:
    ctx = context_with("Lönen ska vara minst 90 procent av medianlönen.")
    quotes = [
        {"source": "S1", "swedish": "en parafras", "translation": "a paraphrase"},
        {
            "source": "S1",
            "swedish": "minst 90 procent av medianlönen",
            "translation": "at least 90%",
        },
    ]
    answer = parse_answer(reply({"answer": "Yes [S1].", "quotes": quotes}), ctx)
    assert answer.citations[0].quote == "minst 90 procent av medianlönen"
    assert answer.citations[0].translation == "at least 90%"


def test_the_prompt_ships_with_the_package() -> None:
    from permitnav.answering.answerer import load_prompt

    assert "{sources}" in load_prompt() and "{as_of}" in load_prompt()
    assert "{language}" in load_prompt()  # rule 8: the answer language is set per question


@pytest.mark.db
def test_a_reply_cut_off_at_the_token_limit_is_retried_larger(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    from permitnav.llm.port import Completion as C

    class CutOffOnce(ScriptedLLM):
        def complete(self, request: CompletionRequest) -> C:
            self.requests.append(request)
            if len(self.requests) == 1:
                return C(
                    text='{"kind": "answered", "answer": "Lo',
                    model="m",
                    extra={"finish_reason": "length"},
                )
            return C(
                text='{"kind": "answered", "answer": "Done [S1]."}',
                model="m",
                extra={"finish_reason": "stop"},
            )

    llm = CutOffOnce("")
    answer = Answerer(conn, stored, llm, AnswerConfig(model="m", max_tokens=1000)).answer("lönen")
    assert [r.max_tokens for r in llm.requests] == [1000, 2000]
    assert answer.kind == "answered"


@pytest.mark.db
def test_transitional_provisions_that_do_not_apply_on_the_date_are_left_out(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    conn.execute(
        "UPDATE unit_version SET pending = 'starts', valid_from = NULL WHERE unit_id = %s",
        ("sfs:2026:295/övergång/2",),
    )
    hits = stored.search("lönen medianlönen procent lönekravet", as_of=date(2026, 11, 20), k=1)
    ids = [s.unit_id for s in build_context(conn, hits, date(2026, 11, 20)).sources]
    assert "sfs:2026:295/övergång/2" not in ids
    assert "sfs:2026:295/övergång/3" in ids


def test_openrouter_retries_a_dropped_connection_and_a_non_json_reply(monkeypatch) -> None:
    import http.client

    calls = []

    def urlopen(request, timeout, context):
        calls.append(1)
        if len(calls) == 1:
            raise http.client.RemoteDisconnected("closed mid-reply")
        if len(calls) == 2:
            return FakeResponse(b"<html>gateway</html>")
        return FakeResponse(
            json.dumps({"choices": [{"message": {"content": "ok"}}], "usage": {}}).encode()
        )

    monkeypatch.setattr(openrouter.urllib.request, "urlopen", urlopen)
    result = OpenRouterLLM("key", sleep=lambda s: None).complete(
        CompletionRequest(model="m", system="s", messages=[])
    )
    assert result.text == "ok" and len(calls) == 3


# --- relevance floor and the behaviour eval (phase 2, slice 2) --------------------------------


@pytest.mark.db
def test_questions_nothing_relevant_matches_never_reach_the_model(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    llm = ScriptedLLM(json.dumps({"kind": "answered", "answer": "x [S1]."}))
    answerer = Answerer(conn, stored, llm, AnswerConfig(model="m", min_score=0.99))
    answer = answerer.answer("How do I exchange my driving licence?", as_of=date(2026, 11, 20))
    assert llm.requests == []
    assert answer.kind == "out_of_scope"
    assert "Migrationsverket" in answer.text and answer.citations == []


@pytest.mark.parametrize(
    ("score", "translated", "relevant"),
    [
        (0.60, None, True),  # a Swedish question: its own score alone
        (0.50, None, False),
        (0.50, 0.60, True),  # found, and close, only through the translation (XIA-139)
        (0.60, 0.50, True),  # a translation never costs a question its answer
        (0.50, 0.54, False),
    ],
)
def test_the_floor_takes_the_higher_of_a_questions_two_scores(
    score: float, translated: float | None, relevant: bool
) -> None:
    from datetime import UTC, datetime

    from permitnav.answering.answerer import BGE_M3_FLOOR, _relevant
    from permitnav.retrieval.retriever import Hit

    seen = datetime(2026, 12, 1, tzinfo=UTC)
    hit = Hit(
        "u", 1, 1, "t", score, "law", "h", "https://x", None, None, seen, "hash",
        translated_score=translated,
    )  # fmt: skip
    assert _relevant("blue card", [hit], BGE_M3_FLOOR) is relevant
    assert _relevant("blue card", [], BGE_M3_FLOOR) is False


@pytest.mark.db
def test_a_translated_question_is_left_to_the_model_whatever_its_score(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    """The floor declines only what was searched as asked (XIA-139)."""
    from permitnav.retrieval.retriever import RetrievalConfig
    from tests.test_retriever import FAKE
    from tests.test_translate import Dictionary

    config = RetrievalConfig(
        mode="hybrid", translate=True, keyword_weight=0.5, translated_page_weight=1.0
    )
    searcher = Retriever(conn, FAKE, config, Dictionary({"lost my job": "förlorat arbetet"}))
    llm = ScriptedLLM(json.dumps({"kind": "follow_up", "answer": "Which permit do you hold?"}))
    answerer = Answerer(conn, searcher, llm, AnswerConfig(model="m", min_score=0.99))
    assert answerer.answer("lost my job", as_of=date(2026, 11, 20)).kind == "follow_up"
    assert len(llm.requests) == 1

    # Swedish, and a question the translator gave back as it was: searched as asked.
    for question in ("Hur byter jag mitt körkort?", "weather tomorrow"):
        assert answerer.answer(question, as_of=date(2026, 11, 20)).kind == "out_of_scope"
    assert len(llm.requests) == 1


@pytest.mark.db
def test_a_section_the_question_names_is_answered_whatever_its_score(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    llm = ScriptedLLM(json.dumps({"kind": "answered", "answer": "It says… [S1]."}))
    answerer = Answerer(conn, stored, llm, AnswerConfig(model="m", min_score=0.99))
    answerer.answer("Vad säger 6 kap. 3 § utlänningslagen?", as_of=date(2026, 11, 20))
    assert len(llm.requests) == 1


@pytest.mark.db
def test_the_floor_is_off_unless_configured(conn: psycopg.Connection, stored: Retriever) -> None:
    llm = ScriptedLLM(json.dumps({"kind": "out_of_scope", "answer": "No."}))
    Answerer(conn, stored, llm, AnswerConfig(model="m")).answer("körkort", date(2026, 11, 20))
    assert len(llm.requests) == 1


def test_the_prompt_declines_any_topic_outside_the_service() -> None:
    from permitnav.answering.answerer import load_prompt

    rule = next(line for line in load_prompt().splitlines() if "**Out of scope.**" in line)
    assert "asylum" in rule.lower() and "any other topic" in rule.lower()


def test_the_prompt_declines_a_person_with_a_removal_decision_and_says_who_is_still_answered() -> (
    None
):
    from permitnav.answering.answerer import load_prompt

    rule = next(line for line in load_prompt().splitlines() if "**Out of scope.**" in line)
    # Declined (2026-11-27): the ordinary requirements would mislead a person in that position.
    assert "a decision to deport, expel or remove them that is final or otherwise in force" in rule
    assert "the one asking, or the one they ask about" in rule
    assert "refused asylum and holds no permit today" in rule
    # Still answered: without these a refused application or an extension would be declined.
    assert "A person who holds a permit today or is a Swedish citizen is answered" in rule
    assert "can still be appealed, or is under appeal, is in scope" in rule
    assert "extending a work permit before it runs out is answered" in rule


def test_the_prompt_covers_citizenship_but_not_protection_status() -> None:
    from permitnav.answering.answerer import NOTHING_RELEVANT, load_prompt

    prompt = load_prompt()
    rule = next(line for line in prompt.splitlines() if "**Out of scope.**" in line)
    # Citizenship step 4 (2026-12-12): in scope, with every way of acquiring and losing it.
    assert "and Swedish citizenship: how it is acquired" in rule
    assert "regaining" in rule and "a declaration that someone is a Swedish citizen" in rule
    assert "citizenship" not in rule.split("any other topic", 1)[1].split(".", 1)[0]
    assert "A citizenship question is answered even when the person is a refugee" in rule
    assert "or temporary protection" in rule and "their own Swedish citizenship" in rule
    assert "about a work permit or citizenship" in rule  # the removal clause still declines
    assert 'For out-of-scope questions set "kind"' in rule
    assert "Swedish citizenship" in prompt.splitlines()[0]
    assert "Swedish citizenship" in NOTHING_RELEVANT and "svenskt medborgarskap" in NOTHING_RELEVANT


def test_intake_always_carries_a_removal_decision_into_a_follow_on_question() -> None:
    from importlib import resources

    text = (resources.files("permitnav.prompts") / "intake.md").read_text(encoding="utf-8")
    assert (
        "a decision to deport, expel or remove the person, or that they were refused asylum" in text
    )
    assert "is always one of the facts that matter: keep it in the rewritten question" in text


@pytest.mark.db
def test_the_behaviour_eval_compares_answer_kinds_with_the_golden_flags(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    from permitnav.evals.answers import kind_table, run_answers
    from tests.test_retriever import item

    def reply(request: CompletionRequest) -> str:
        question = request.messages[0]["content"]
        kind = "out_of_scope" if "asyl" in question else "answered"
        return json.dumps({"kind": kind, "answer": "x"})

    items = [
        item("a", "lönen medianlönen", [["sfs:2005:716/6kap/2§"]]),
        item("b", "asylum question", [], expected_kind="out_of_scope"),
        item("c", "do I need to say more?", [], expected_kind="follow_up"),
    ]
    answerer = Answerer(conn, stored, ScriptedLLM(reply), AnswerConfig(model="m"))
    results = run_answers(items, answerer)
    assert [(r.item.id, r.kind) for r in results] == [
        ("a", "answered"),
        ("b", "out_of_scope"),
        ("c", "answered"),
    ]
    rows = {row.expected: row for row in kind_table(results)}
    assert (rows["answered"].n, rows["answered"].correct) == (1, 1)
    assert (rows["out_of_scope"].n, rows["out_of_scope"].correct) == (1, 1)
    assert (rows["follow_up"].correct, dict(rows["follow_up"].got)) == (0, {"answered": 1})


@pytest.mark.db
def test_with_the_floor_off_even_no_sources_reach_the_model(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    llm = ScriptedLLM(json.dumps({"kind": "not_settled", "answer": "The sources are silent."}))
    answer = Answerer(conn, stored, llm, AnswerConfig(model="m")).answer("lönen", date(2020, 1, 1))
    assert len(llm.requests) == 1 and answer.kind == "not_settled"


@pytest.mark.db
def test_a_named_section_reaches_the_model_in_every_retrieval_mode(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    from permitnav.retrieval.retriever import RetrievalConfig
    from tests.test_retriever import FAKE

    llm = ScriptedLLM(json.dumps({"kind": "answered", "answer": "It says… [S1]."}))
    vector = Retriever(conn, FAKE, RetrievalConfig(mode="vector"))
    Answerer(conn, vector, llm, AnswerConfig(model="m", min_score=0.99)).answer(
        "Vad säger 6 kap. 3 § utlänningslagen?", date(2026, 11, 20)
    )
    assert len(llm.requests) == 1


@pytest.mark.db
def test_a_model_failure_on_one_item_keeps_the_rest_of_the_run(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    from permitnav.evals.answers import kind_table, run_answers
    from tests.test_retriever import item

    def reply(request: CompletionRequest) -> str:
        if "fails" in request.messages[0]["content"]:
            raise LLMError("OpenRouter: HTTP 502")
        return json.dumps({"kind": "answered", "answer": "x"})

    items = [item("a", "lönen", []), item("b", "this one fails", []), item("c", "lönen", [])]
    results = run_answers(items, Answerer(conn, stored, ScriptedLLM(reply), AnswerConfig("m")))
    assert [r.kind for r in results] == ["answered", "failed", "answered"]
    assert "HTTP 502" in results[1].answer.text
    (row,) = kind_table(results)
    assert (row.n, row.correct, dict(row.got)) == (3, 2, {"failed": 1})


def test_combined_expects_flags_are_rejected(tmp_path) -> None:
    from permitnav.evals.golden import load_golden

    line = {
        "id": "x",
        "question": "q",
        "original_language": "en",
        "translation_of": None,
        "type": "not-settled",
        "as_of": "2026-11-20",
        "expected": [],
        "review": "draft",
        "expects_follow_up": True,
        "expects_not_settled": True,
        "expects_out_of_scope": False,
    }
    path = tmp_path / "g.jsonl"
    path.write_text(json.dumps(line) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="at most one"):
        load_golden(path)


# --- cross-references (phase 2, slice 3) --------------------------------------------------------


def test_cited_units_resolve_chapterless_references_to_the_same_chapter() -> None:
    from permitnav.parsing.references import cited_units

    law = "sfs:2005:716"
    text = (
        "får förlängas om anställningen uppfyller förutsättningarna i 2 § första stycket. Om "
        "ansökan avser en ny anställning gäller även det som föreskrivs i 2 § andra stycket. "
        "Förlängning ska vägras om ... enligt 7 kap. 7 e § första stycket 1."
    )
    assert cited_units(text, law, "6") == ["sfs:2005:716/6kap/2§", "sfs:2005:716/7kap/7e§"]
    # Lists with "eller" and "och", and a range; the chapter comes from the citing section.
    assert cited_units("med stöd av 3 eller 3 a § eller 10–11 §§", law, "5") == [
        "sfs:2005:716/5kap/3§",
        "sfs:2005:716/5kap/3a§",
        "sfs:2005:716/5kap/10§",
        "sfs:2005:716/5kap/11§",
    ]
    # Other statutes: named ours resolve to them; anything else is left out.
    assert cited_units("enligt 5 kap. 3 § utlänningslagen", "sfs:2006:97", "4") == [
        "sfs:2005:716/5kap/3§"
    ]
    assert cited_units("enligt 4 kap. 1 a eller 1 b § brottsbalken", law, "20") == []
    assert cited_units("enligt 8 § lagen (2016:752) om tillfälliga begränsningar", law, "5") == []
    assert cited_units("Lag (2022:303).", law, "6") == []


@pytest.mark.db
def test_context_adds_the_sections_a_retrieved_section_refers_to(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    hits = stored.search("Vad säger 6 kap. 4 a § utlänningslagen?", date(2026, 11, 20), k=1)
    assert hits[0].unit_id == "sfs:2005:716/6kap/4a§"
    ctx = build_context(conn, hits, date(2026, 11, 20))
    referenced = [s for s in ctx.sources if s.role == "referenced"]
    # "2 § andra stycket" is 6 kap. 2 §; 7 kap. 7 e § is not in the fixture, so it is skipped.
    assert [s.unit_id for s in referenced] == ["sfs:2005:716/6kap/2§"]
    assert referenced[0].dates == "applies from 2026-06-01"
    assert "| referenced |" in ctx.render()


@pytest.mark.db
def test_a_referenced_section_already_in_the_context_is_not_repeated(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    hits = stored.search("Vad säger 6 kap. 2 och 4 a §§ utlänningslagen?", date(2026, 11, 20), k=2)
    ctx = build_context(conn, hits, date(2026, 11, 20))
    assert [s.unit_id for s in ctx.sources].count("sfs:2005:716/6kap/2§") == 1


@pytest.mark.db
def test_references_are_capped(
    conn: psycopg.Connection, stored: Retriever, monkeypatch: pytest.MonkeyPatch
) -> None:
    from permitnav.answering import context

    monkeypatch.setattr(context, "MAX_REFERENCES", 0)
    hits = stored.search("Vad säger 6 kap. 4 a § utlänningslagen?", date(2026, 11, 20), k=1)
    assert not [
        s for s in build_context(conn, hits, date(2026, 11, 20)).sources if s.role == "referenced"
    ]


def test_the_prompt_explains_referenced_sources() -> None:
    from permitnav.answering.answerer import load_prompt

    assert "`referenced`" in load_prompt()


def test_reference_parsing_review_cases() -> None:
    from permitnav.parsing.references import cited_units, ordered_section_refs

    law = "sfs:2005:716"
    # An unknown document still skips references to other acts (finding 2).
    assert ordered_section_refs("6 kap. 2 § lagen (2016:752)", "") == []
    # The chapter named after a chapterless reference, or before it in a joined list (4).
    assert cited_units("enligt 2 § i 5 kap. gäller", law, "6") == ["sfs:2005:716/5kap/2§"]
    assert cited_units("6 kap. 2 § och 3 §", law, "7") == [
        "sfs:2005:716/6kap/2§",
        "sfs:2005:716/6kap/3§",
    ]
    assert cited_units("8 kap. 2 § brottsbalken och 3 §", law, "7") == []
    # Letter ranges (6).
    assert cited_units("enligt 1 a–1 c §§", law, "6") == [
        "sfs:2005:716/6kap/1a§",
        "sfs:2005:716/6kap/1b§",
        "sfs:2005:716/6kap/1c§",
    ]
    # Common words are not statute names (7).
    assert cited_units("enligt 2 § i förslagen", law, "6") == ["sfs:2005:716/6kap/2§"]


@pytest.mark.db
def test_a_section_search_found_keeps_its_role_when_an_earlier_hit_cites_it(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    hits = stored.search("Vad säger 6 kap. 4 a och 2 §§ utlänningslagen?", date(2026, 11, 20), k=2)
    assert [h.unit_id for h in hits] == ["sfs:2005:716/6kap/4a§", "sfs:2005:716/6kap/2§"]
    ctx = build_context(conn, hits, date(2026, 11, 20))
    roles = {s.unit_id: s.role for s in ctx.sources}
    assert roles["sfs:2005:716/6kap/2§"] == "retrieved"


def test_a_long_paragraph_is_cut_at_a_sentence() -> None:
    from permitnav.answering.context import WHOLE_UNIT_TOKENS, _shortened

    text = "Första meningen. " * (WHOLE_UNIT_TOKENS // 3)
    short = _shortened(text)
    assert short.endswith("meningen. […]")
    assert len(short) <= WHOLE_UNIT_TOKENS * 4 + 4


def test_a_reply_with_literal_line_breaks_inside_strings_is_read() -> None:
    """The model sometimes writes real line breaks inside JSON strings. Strict JSON rejects
    them, and the parser then returned the first quote object instead of the reply."""
    ctx = context_with("Lönen ska vara minst 90 procent av medianlönen.")
    quote = '{"source": "S1", "swedish": "minst 90 procent", "translation": "at least 90 percent"}'
    raw = (
        '```json\n{\n  "kind": "answered",\n'
        '  "answer": "First paragraph [S1].\n\nSecond paragraph.",\n'
        f'  "quotes": [{quote}]\n}}\n```'
    )
    answer = parse_answer(Completion(text=raw, model="m"), ctx)
    assert answer.kind == "answered"
    assert answer.text.startswith("First paragraph [S1].")


@pytest.mark.db
def test_an_unreadable_reply_is_asked_for_again_once(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    replies = iter(
        [
            "The salary must be at least 90 percent of the median salary.",  # no JSON at all
            json.dumps({"kind": "answered", "answer": "At least 90 percent [S1]."}),
        ]
    )
    llm = ScriptedLLM(lambda request: next(replies))
    answer = Answerer(conn, stored, llm, AnswerConfig(model="m")).answer(
        "lönen", date(2026, 11, 20)
    )
    assert answer.kind == "answered"
    first, second = llm.requests
    assert second.messages[0] == first.messages[0]  # the question
    assert second.messages[1] == {
        "role": "assistant",
        "content": "The salary must be at least 90 percent of the median salary.",
    }
    assert "JSON" in second.messages[2]["content"]


@pytest.mark.db
def test_a_second_unreadable_reply_fails_without_a_third_call(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    llm = ScriptedLLM("Not JSON either time.")
    answer = Answerer(conn, stored, llm, AnswerConfig(model="m")).answer(
        "lönen", date(2026, 11, 20)
    )
    assert answer.kind == "failed" and len(llm.requests) == 2


@pytest.mark.db
def test_an_empty_reply_is_asked_again_without_an_empty_assistant_turn(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    replies = iter(["", json.dumps({"kind": "answered", "answer": "Svar [S1]."})])
    llm = ScriptedLLM(lambda request: next(replies))
    answer = Answerer(conn, stored, llm, AnswerConfig(model="m")).answer(
        "lönen", date(2026, 11, 20)
    )
    assert answer.kind == "answered"
    assert llm.requests[1].messages == llm.requests[0].messages  # the same request, repeated


@pytest.mark.db
def test_a_failing_re_ask_keeps_the_first_answer_and_its_cost(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    from permitnav.llm.port import Completion as C

    class FailsSecond(ScriptedLLM):
        def complete(self, request: CompletionRequest) -> C:
            self.requests.append(request)
            if len(self.requests) == 2:
                raise LLMError("OpenRouter: timeout")
            return C(text="Prose, no JSON.", model="m", cost_usd=0.001)

    llm = FailsSecond("")
    answer = Answerer(conn, stored, llm, AnswerConfig(model="m")).answer(
        "lönen", date(2026, 11, 20)
    )
    assert answer.kind == "failed"
    assert answer.completion is not None and answer.completion.cost_usd == 0.001
    assert answer.earlier == []


@pytest.mark.db
def test_a_re_asked_reply_that_is_cut_off_says_it_was_too_long(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    from permitnav.llm.port import Completion as C

    class CutOffSecond(ScriptedLLM):
        def complete(self, request: CompletionRequest) -> C:
            self.requests.append(request)
            if len(self.requests) == 1:
                return C(text="Prose.", model="m", extra={"finish_reason": "stop"})
            return C(
                text='{"kind": "answered", "answer": "Lo',
                model="m",
                extra={"finish_reason": "length"},
            )

    llm = CutOffSecond("")
    answer = Answerer(conn, stored, llm, AnswerConfig(model="m")).answer(
        "lönen", date(2026, 11, 20)
    )
    assert [r.max_tokens for r in llm.requests] == [4000, 4000, 8000, 16000]
    assert answer.kind == "failed" and "too long" in answer.text


@pytest.mark.db
def test_a_re_asked_reply_cut_off_once_is_asked_again_larger(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    """Seen in the 2026-12 evals: a re-ask after a refused answer ran out at 4,000 tokens,
    and without the doubling the person got "too long"."""
    from permitnav.llm.port import Completion as C

    class CutOffSecondOnly(ScriptedLLM):
        def complete(self, request: CompletionRequest) -> C:
            self.requests.append(request)
            n = len(self.requests)
            if n == 1:
                return C(text="Prose.", model="m", cost_usd=0.01, extra={"finish_reason": "stop"})
            if n == 2:
                return C(
                    text='{"kind": "answered", "answer": "Lo',
                    model="m",
                    cost_usd=0.02,
                    extra={"finish_reason": "length"},
                )
            return C(
                text='{"kind": "answered", "answer": "Done [S1]."}',
                model="m",
                cost_usd=0.04,
                extra={"finish_reason": "stop"},
            )

    llm = CutOffSecondOnly("")
    answer = Answerer(conn, stored, llm, AnswerConfig(model="m")).answer(
        "lönen", date(2026, 11, 20)
    )
    assert [r.max_tokens for r in llm.requests] == [4000, 4000, 8000]
    assert llm.requests[2].messages == llm.requests[1].messages
    assert answer.kind == "answered" and answer.text.startswith("Done")
    assert answer.completion is not None
    costs = [answer.completion.cost_usd, *(e.cost_usd for e in answer.earlier)]
    assert sorted(c or 0.0 for c in costs) == [0.01, 0.02, 0.04]  # every call's cost is kept


def test_the_re_ask_covers_a_missing_answer_field_and_costs_are_floats() -> None:
    from permitnav.answering.answerer import REASK, Answer
    from permitnav.evals.answers import AnswerResult
    from tests.test_retriever import item

    assert '"answer" field' in REASK
    cost = AnswerResult(item("a", "q", []), Answer(kind="out_of_scope", text="x")).cost_usd
    assert cost == 0.0 and isinstance(cost, float)


@pytest.mark.db
def test_the_answer_language_is_set_from_the_question(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    llm = ScriptedLLM(json.dumps({"kind": "answered", "answer": "Svar [S1]."}))
    answerer = Answerer(conn, stored, llm, AnswerConfig(model="m"))
    answerer.answer("Hur hög lön krävs för arbetstillstånd?", date(2026, 11, 20))
    answerer.answer("What salary is required for a work permit?", date(2026, 11, 20))
    answerer.answer("Kann mein Ehepartner in Schweden arbeiten?", date(2026, 11, 20))
    answerer.answer("Kan jag få a work permit?", date(2026, 11, 20))  # a tie
    swedish, english, german, tie = (r.system for r in llm.requests)
    assert "Answer in Swedish" in swedish and "Answer in English" in english
    # Neither clearly Swedish nor English: no language is imposed.
    for system in (german, tie):
        assert "Answer in the language of the question" in system


def test_the_behaviour_eval_counts_answers_in_the_questions_language() -> None:
    from permitnav.answering.answerer import Answer
    from permitnav.evals.answers import AnswerResult, language_matches
    from permitnav.llm.port import Completion
    from tests.test_retriever import item

    def result(question: str, language: str, text: str, kind: str = "answered") -> AnswerResult:
        answer = Answer(kind=kind, text=text, completion=Completion(text=text, model="m"))
        return AnswerResult(item("x", question, [], language=language), answer)

    results = [
        result("Hur hög lön krävs?", "sv", "Lönen måste vara minst 90 procent av medianlönen."),
        result("Hur hög lön krävs?", "sv", "The salary must be at least 90 percent of the median."),
        result("What salary?", "en", "The salary must be at least 90 percent of the median."),
        # English with quoted Swedish law text is still English.
        result(
            "What salary?",
            "en",
            'The law says "lönen ska vara minst 90 procent av medianlönen" for the permit [S1].',
        ),
        # A decline the model wrote counts; one PermitNav wrote itself (no model call) does not.
        result("Får jag medborgarskap?", "sv", "This is outside the service.", kind="out_of_scope"),
        AnswerResult(
            item("y", "Får jag?", [], language="sv"), Answer(kind="out_of_scope", text="Nothing.")
        ),
    ]
    assert language_matches(results) == (3, 5)


@pytest.mark.db
def test_a_second_search_adds_its_sources_for_the_answer_and_its_cost_is_counted(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    from permitnav.agent.second_search import SecondSearcher
    from permitnav.evals.answers import AnswerResult
    from permitnav.llm.port import Completion
    from tests.test_retriever import item

    class Costed:
        """The evidence check asks for 6 kap. 4 §; the answer cites the first source."""

        def __init__(self) -> None:
            self.requests: list = []

        def complete(self, request):
            self.requests.append(request)
            check = request.system.startswith("You check whether")
            plan = {"enough": False, "missing": "x", "steps": [
                {"tool": "get_section", "statute": "utlänningslagen", "chapter": "6",
                 "section": "4"}]}  # fmt: skip
            text = json.dumps(plan if check else {"kind": "answered", "answer": "Svar [S1]."})
            return Completion(text=text, model=request.model, cost_usd=0.001)

    llm = Costed()
    second = SecondSearcher(stored, llm, model="check-m")
    answerer = Answerer(conn, stored, llm, AnswerConfig(model="m", k=1), second)
    answer = answerer.answer("lönen medianlönen procent lönekravet", as_of=date(2026, 11, 20))
    check, generate = llm.requests
    assert check.model == "check-m" and "# Table of contents" in check.system
    assert answer.search is not None and answer.search.added == ["sfs:2005:716/6kap/4§"]
    (added,) = [src for src in answer.sources if src.unit_id == "sfs:2005:716/6kap/4§"]
    assert added.text in generate.system  # the added section reached the answer model
    assert AnswerResult(item("a", "q", []), answer).cost_usd == pytest.approx(0.002)


def test_the_conclusion_first_check_is_about_shape_only() -> None:
    from permitnav.evals.answers import LEAD_MAX_CHARS, lead_first

    assert lead_first("answered", "Yes, if the salary is at least 90 percent [S1].\n\nDetails…")
    assert not lead_first("answered", "Yes, usually.\n\nThe law says… [S1]")  # conclusion uncited
    assert not lead_first("answered", "x" * (LEAD_MAX_CHARS + 1) + " [S1]\n\nMore")  # a wall
    assert lead_first("not_settled", "The sources do not settle this.\n\nWhat they say… [S2]")
    assert lead_first("answered", "One short cited paragraph [S1].")  # nothing more is fine
    assert lead_first("answered", "Yes [S1].\n \n" + "x" * 500)  # a blank line with a space
    assert lead_first("answered", "Yes [S1].\r\n\r\n" + "x" * 500)
    assert lead_first("follow_up", "Which permit do you have?") is None
    assert lead_first("out_of_scope", "I cannot help with this.") is None


@pytest.mark.db
def test_the_answer_models_reasoning_effort_comes_from_the_environment(
    conn: psycopg.Connection, stored: Retriever, monkeypatch: pytest.MonkeyPatch
) -> None:
    reply = json.dumps({"kind": "answered", "answer": "At least 90 percent [S1]."})

    def effort_sent() -> str | None:
        llm = ScriptedLLM(reply)
        Answerer(conn, stored, llm, AnswerConfig(model="m", k=3)).answer(
            "lönen medianlönen procent lönekravet", as_of=date(2026, 11, 20)
        )
        return llm.requests[-1].reasoning_effort

    monkeypatch.delenv("ANSWER_REASONING_EFFORT", raising=False)
    assert effort_sent() is None  # the model's default
    monkeypatch.setenv("ANSWER_REASONING_EFFORT", " Low ")
    assert effort_sent() == "low"
    monkeypatch.setenv("ANSWER_REASONING_EFFORT", "fast")
    with pytest.raises(ValueError, match="ANSWER_REASONING_EFFORT"):
        AnswerConfig(model="m")


@pytest.mark.db
def test_the_reply_is_held_to_a_schema_only_when_configured(
    conn: psycopg.Connection, stored: Retriever, monkeypatch: pytest.MonkeyPatch
) -> None:
    from permitnav.answering.answerer import ANSWER_SCHEMA, KINDS

    reply = json.dumps({"kind": "answered", "answer": "At least 90 percent [S1].", "quotes": []})

    def schema_sent(config: AnswerConfig) -> dict | None:
        llm = ScriptedLLM(reply)
        Answerer(conn, stored, llm, config).answer(
            "lönen medianlönen procent lönekravet", as_of=date(2026, 11, 20)
        )
        return llm.requests[-1].response_schema

    # Off by default (measured 2026-11-27: DESIGN.md).
    assert schema_sent(AnswerConfig(model="m", k=3)) is None
    assert schema_sent(AnswerConfig(model="m", k=3, structured=True)) is ANSWER_SCHEMA
    monkeypatch.setenv("ANSWER_STRUCTURED", " True ")
    assert schema_sent(AnswerConfig(model="m", k=3)) is ANSWER_SCHEMA
    monkeypatch.setenv("ANSWER_STRUCTURED", "0")
    assert schema_sent(AnswerConfig(model="m", k=3)) is None
    # A mistyped value is an error, not "off": a measurement must not run as free text unnoticed.
    monkeypatch.setenv("ANSWER_STRUCTURED", "yes")
    with pytest.raises(ValueError, match="ANSWER_STRUCTURED"):
        AnswerConfig(model="m")
    # The schema is the object the prompt describes: the same kinds, every field required.
    assert ANSWER_SCHEMA["properties"]["kind"]["enum"] == list(KINDS)
    assert ANSWER_SCHEMA["required"] == ["kind", "answer", "quotes"]


def test_the_prompt_answers_for_the_ordinary_work_permit_and_keeps_its_limits() -> None:
    """Rule 5: "What salary do I need for a work permit?" was asked back ("which permit?") in
    five of six production answers (2026-11-26). The default has limits that were each added
    after a measured or reviewed failure; a later edit must not drop them."""
    from permitnav.answering.answerer import load_prompt

    rule = next(line for line in load_prompt().splitlines() if line.startswith("5. "))
    assert "means the ordinary work permit for an employee" in rule
    assert "neither names nor describes a special kind" in rule  # a company transfer, berries
    assert "if the sources show that other kinds of work permit" in rule  # rule 1: sources only
    assert "has said which permit they hold" in rule  # "I have a work permit" is not asked back
    assert "work while an application is pending" in rule  # still asked back


def test_the_prompt_does_not_take_a_section_it_was_not_shown_for_a_gap_in_the_law() -> None:
    """Rule 3: the three months after a job ends are in 7 kap. 3 § utlänningslagen, which the
    search does not find for the short question; 3 of 20 answers then said the period is
    guidance "and not the law" (2026-12-04). Four wordings were measured (DESIGN.md); each
    part held here was in the one kept, and a later edit must not drop one unmeasured."""
    from permitnav.answering.answerer import load_prompt

    rule = next(line for line in load_prompt().splitlines() if line.startswith("3. "))
    assert "a selection, never the whole law" in rule
    # Only what a web page alone states: a position paper is still called the agency's view.
    assert "a rule that only a `web_page` source states" in rule
    assert "never write that such a rule is not in the law" in rule
    assert "unless a source says so in its own words" in rule  # a source may say it
    assert "and stop there" in rule
    assert "is always about a section you were shown and names it" in rule
    # Measured and dropped: the permission that tripled "my sources hold no law text"
    # (untrue ones included), and an example taken from a question the rule was measured on.
    assert "include no law text" not in rule
    assert '("X kap. Y § does not …")' in rule and "6 kap. 2 § does not" not in rule
    assert "binding for its own staff but not for courts" in rule  # untouched by the above


@pytest.mark.parametrize(
    "text",
    [
        "(se ovan)",  # the reply seen on 2026-11-26
        "Se ovan.",
        "  SE OVAN  ",
        "[se ovan]",
        "Se ovan [S1].",
        "See above.",
        "(See the answer above)",
        "As above",
        "Enligt ovan.",
        "Se svaret ovan!",
        "[S1]",
        "[S1][S2].",
        "[S1, S3]",
        "Se ovan (S1).",  # markers written in other ways
        "Se ovan [s1].",
        "Se ovan [S1 och S2].",
        "See above [1].",
        "[S1-3]",
        "[S1, 2]",
        "(see reasoning)",
        "Please see above.",
        "Svar: se ovan",
        "Se resonemanget ovan.",
        "Ibid.",
        "se ovansta\u030aende",  # "å" as "a" + a combining ring
        "…",
        "-",
        "   ",
        "",
    ],
)
def test_an_answer_that_only_points_elsewhere_or_says_nothing_is_unusable(text: str) -> None:
    from permitnav.answering.answerer import unusable_answer

    assert unusable_answer(text)


@pytest.mark.parametrize(
    "text",
    [
        "Ja [S1].",
        "No [S2].",
        "Nej.",
        "Yes",
        "90 procent [S1].",
        "Två år [S2].",
        "See above for the dates: the rule itself is in 6 kap. 2 § [S1].",  # a pointer inside text
        "Se ovan nämnda krav i 6 kap. 2 § [S1].",
        "As above, the salary must be at least 90 percent [S1].",
        "4 år [S1].",  # a number is part of the answer, not of the marker
        "90",
        "Ja, 2 år (S1 och S2).",
        "Svar: ja [S1].",
    ],
)
def test_a_short_answer_is_still_an_answer(text: str) -> None:
    """Length is not the test: a legal answer can be one word with its source."""
    from permitnav.answering.answerer import unusable_answer

    assert not unusable_answer(text)


@pytest.mark.db
def test_a_placeholder_answer_is_asked_for_again_and_never_shown(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    placeholder = json.dumps({"kind": "answered", "answer": "(se ovan)"})
    replies = iter([placeholder, json.dumps({"kind": "answered", "answer": "Ja [S1]."})])
    llm = ScriptedLLM(lambda request: next(replies))
    answer = Answerer(conn, stored, llm, AnswerConfig(model="m")).answer(
        "lönen", date(2026, 11, 20)
    )
    assert answer.kind == "answered" and answer.text == "Ja [S1]."  # a short answer is fine
    first, second = llm.requests
    assert second.messages[1] == {"role": "assistant", "content": placeholder}
    assert "whole answer written out" in second.messages[2]["content"]  # says what was wrong
    assert "JSON object described" not in second.messages[2]["content"]  # not the JSON re-ask


@pytest.mark.db
def test_a_second_placeholder_answer_is_a_controlled_failure(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    replies = iter(
        [
            json.dumps({"kind": "answered", "answer": "(se ovan)"}),
            json.dumps({"kind": "answered", "answer": "[S1]"}),  # only a source marker
        ]
    )
    llm = ScriptedLLM(lambda request: next(replies))
    answer = Answerer(conn, stored, llm, AnswerConfig(model="m")).answer(
        "lönen", date(2026, 11, 20)
    )
    assert answer.kind == "failed" and len(llm.requests) == 2  # no third call
    assert answer.text == "The model's reply could not be read. Please try again."
    assert "se ovan" not in answer.text and not answer.citations
    assert answer.problem == "no answer in the answer field"  # for the log, never shown


SWEDISH_QUESTION = "Vilken lön krävs för att jag ska få ett arbetstillstånd och hur räknas den?"
IN_ENGLISH = "The salary must be at least 90 percent of the median salary when you apply [S1]."
IN_SWEDISH = "Lönen ska vara minst 90 procent av medianlönen när du ansöker om tillståndet [S1]."


def test_only_a_clear_mismatch_counts_as_the_wrong_language() -> None:
    from permitnav.answering.answerer import single_language, wrong_language

    assert wrong_language(IN_ENGLISH, "sv") and wrong_language(IN_SWEDISH, "en")
    assert not wrong_language(IN_SWEDISH, "sv") and not wrong_language(IN_ENGLISH, "en")
    assert not wrong_language("Ja [S1].", "en")  # too short to tell: never asked again
    assert not wrong_language(IN_ENGLISH, None)  # the question's language is not single
    # An English answer that quotes Swedish law outside quotation marks is mixed, not Swedish.
    quoting = (
        "No. The law says that en utlänning som ska arbeta i Sverige ska ha arbetstillstånd "
        "[S1], and that is the rule for your case: you need the permit before you start."
    )
    assert not wrong_language(quoting, "en")
    # The form seen on 2026-11-26: a Swedish opening sentence, the rest in English.
    drifting = (
        "Ja, men bara i den meningen att ansökan kan lämnas in [S1]. The sources do not say "
        "that a new application is refused for this reason, so this is the limit of what "
        "can be said. According to the agency, you must apply before the permit expires, "
        "and if you apply later the application is treated in another way [S1]."
    )
    assert wrong_language(drifting, "sv")

    assert single_language(SWEDISH_QUESTION) == "sv"
    assert (
        single_language("Jag har lämnat in en ansökan enligt 6 kap. 2 a §. Vad händer nu?") == "sv"
    )
    assert single_language("What salary do I need to get a work permit?") == "en"
    pasted = (
        "My decision letter says ansökan avslås eftersom anställningsvillkoren är sämre än "
        "kollektivavtal. Can I appeal?"
    )
    assert single_language(pasted) is None  # English with a pasted Swedish sentence
    assert single_language("Can I change jobs?") is None  # too little to tell


@pytest.mark.db
def test_an_answer_in_the_other_language_is_asked_for_again_in_the_questions(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    first = json.dumps({"kind": "answered", "answer": IN_ENGLISH})
    replies = iter([first, json.dumps({"kind": "answered", "answer": IN_SWEDISH})])
    llm = ScriptedLLM(lambda request: next(replies))
    answer = Answerer(conn, stored, llm, AnswerConfig(model="m")).answer(
        SWEDISH_QUESTION, date(2026, 11, 20)
    )
    assert answer.kind == "answered" and answer.text == IN_SWEDISH and not answer.other_language
    one, two = llm.requests
    assert two.messages[1] == {"role": "assistant", "content": first}
    assert "asked in Swedish" in two.messages[2]["content"]
    assert len(answer.earlier) == 1  # the first call is still counted


@pytest.mark.db
def test_an_answer_still_in_the_other_language_is_shown_and_flagged(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    llm = ScriptedLLM(json.dumps({"kind": "answered", "answer": IN_ENGLISH}))
    answer = Answerer(conn, stored, llm, AnswerConfig(model="m")).answer(
        SWEDISH_QUESTION, date(2026, 11, 20)
    )
    assert answer.kind == "answered" and answer.text == IN_ENGLISH  # useful, so it is shown
    assert answer.other_language and len(llm.requests) == 2  # asked once more, not twice
    assert len(answer.earlier) == 1  # both calls are counted


@pytest.mark.db
def test_a_broken_second_reply_does_not_replace_a_usable_first_one(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    replies = iter([json.dumps({"kind": "answered", "answer": IN_ENGLISH}), "not JSON"])
    llm = ScriptedLLM(lambda request: next(replies))
    answer = Answerer(conn, stored, llm, AnswerConfig(model="m")).answer(
        SWEDISH_QUESTION, date(2026, 11, 20)
    )
    assert answer.kind == "answered" and answer.text == IN_ENGLISH and answer.other_language


@pytest.mark.db
def test_the_right_language_and_short_answers_cost_no_second_call(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    for question, reply in (
        (SWEDISH_QUESTION, IN_SWEDISH),
        ("What salary do I need to get a work permit, and how is it counted?", IN_ENGLISH),
        (SWEDISH_QUESTION, "Ja [S1]."),  # too short to tell
    ):
        llm = ScriptedLLM(json.dumps({"kind": "answered", "answer": reply}))
        answer = Answerer(conn, stored, llm, AnswerConfig(model="m")).answer(
            question, date(2026, 11, 20)
        )
        assert answer.text == reply and len(llm.requests) == 1 and not answer.other_language


@pytest.mark.db
@pytest.mark.parametrize(
    "second",
    [
        {"kind": "not_settled", "answer": IN_SWEDISH},  # another verdict
        {"kind": "answered", "answer": "Kontakta Migrationsverket."},  # too short to tell
        {"kind": "answered", "answer": IN_SWEDISH.replace(" [S1]", "")},  # lost its source
    ],
)
def test_a_second_reply_is_used_only_when_it_is_the_same_answer_in_the_right_language(
    conn: psycopg.Connection, stored: Retriever, second: dict
) -> None:
    replies = iter([json.dumps({"kind": "answered", "answer": IN_ENGLISH}), json.dumps(second)])
    llm = ScriptedLLM(lambda request: next(replies))
    answer = Answerer(conn, stored, llm, AnswerConfig(model="m")).answer(
        SWEDISH_QUESTION, date(2026, 11, 20)
    )
    assert answer.text == IN_ENGLISH and answer.kind == "answered" and answer.citations
    assert answer.other_language and len(llm.requests) == 2


@pytest.mark.db
def test_a_question_that_mixes_languages_is_never_held_to_one(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    llm = ScriptedLLM(json.dumps({"kind": "answered", "answer": IN_ENGLISH}))
    pasted = (
        "My decision letter says lönen är lägre än medianlönen och ansökan avslås därför. "
        "Can I appeal?"
    )
    answer = Answerer(conn, stored, llm, AnswerConfig(model="m")).answer(pasted, date(2026, 11, 20))
    assert answer.text == IN_ENGLISH and len(llm.requests) == 1 and not answer.other_language


@pytest.mark.db
def test_an_answer_that_needed_the_other_re_ask_is_still_flagged(
    conn: psycopg.Connection, stored: Retriever
) -> None:
    replies = iter(["not JSON", json.dumps({"kind": "answered", "answer": IN_ENGLISH})])
    llm = ScriptedLLM(lambda request: next(replies))
    answer = Answerer(conn, stored, llm, AnswerConfig(model="m")).answer(
        SWEDISH_QUESTION, date(2026, 11, 20)
    )
    assert answer.text == IN_ENGLISH and answer.other_language  # counted, not asked a third time
    assert len(llm.requests) == 2


def test_a_reply_with_a_slip_in_its_json_is_read_by_its_fields() -> None:
    # The shapes of the four replies that were unreadable twice on 2026-11-27.
    from permitnav.answering.answerer import _recovered_object

    quotes = '[{"source": "S1", "swedish": "högst två år", "translation": ""}]'
    want = {
        "kind": "answered",
        "answer": "Högst två år [S1].\n\nDet avgörs i ditt ärende.",
        "quotes": [{"source": "S1", "swedish": "högst två år", "translation": ""}],
    }
    body = '"answer": "Högst två år [S1].\\n\\nDet avgörs i ditt ärende."'
    no_comma = f'```json\n{{\n  "kind": "answered",\n  {body}\n  "quotes": {quotes}\n}}\n```'
    stray_bracket = f'{{"kind":"answered",{body}],"quotes":{quotes}}}'
    # As JSON neither is the object asked for: the first object that parses is a quote.
    for slip in (no_comma, stray_bracket):
        assert "answer" not in (_json_object(slip) or {})
    assert _recovered_object(no_comma) == want
    assert _recovered_object(stray_bracket) == want
    # A quotation mark inside the answer that was not escaped; one that was stays as it is.
    inner = '{"kind": "not_settled", "answer": "Lagen säger "får" och \\"ska\\" [S1]."}'
    assert _recovered_object(inner) == {
        "kind": "not_settled",
        "answer": 'Lagen säger "får" och "ska" [S1].',
        "quotes": [],
    }


def test_nothing_is_guessed_when_recovering_a_reply() -> None:
    from permitnav.answering.answerer import _recovered_object

    assert _recovered_object("The salary must be at least 90 percent.") is None  # no fields
    assert _recovered_object('{"answer": "Ja [S1]." "quotes": []}') is None  # no kind
    assert _recovered_object('{"kind": "maybe", "answer": "Ja [S1]." "quotes": []}') is None
    assert _recovered_object('{"kind": "answered", "answer": "Ja, om') is None  # no end
    # Quotes that are not a valid list, or that never end: asked for again, so that the
    # second reply can bring them (review, 2026-11-27).
    broken = '{"kind": "answered", "answer": "Ja [S1]." "quotes": [{"source": "S1" "swedish"]}'
    assert _recovered_object(broken) is None
    assert (
        _recovered_object('{"kind": "answered", "answer": "Ja." "quotes": [{"source": "S') is None
    )
    # Two objects (a draft, then a corrected one), or another field after the answer: the
    # answer's end is not certain, and JSON must not end up in the text.
    one = '{"kind": "answered", "answer": "A." "quotes": []}'
    assert _recovered_object(one) is not None
    assert _recovered_object(one + "\n\n" + one.replace("A.", "B.")) is None
    assert _recovered_object('{"kind": "answered", "answer": "Ja "x".", "sure": "yes"}') is None
    # "kind" said twice with different values (text before the object): not chosen between.
    assert _recovered_object('The "kind": "follow_up" does not fit.\n' + one) is None
    assert _recovered_object('Again, "kind": "answered".\n' + one) == {
        "kind": "answered",
        "answer": "A.",
        "quotes": [],
    }


def test_a_recovered_reply_is_an_answer_and_a_cut_off_one_is_not() -> None:
    from permitnav.answering.answerer import Context
    from permitnav.llm.port import Completion

    quote = '[{"source": "S1", "swedish": "x", "translation": ""}]'
    text = f'{{"kind": "answered", "answer": "Ja, det går." "quotes": {quote}}}'
    read = parse_answer(Completion(text=text, model="m"), Context(sources=[]))
    assert (read.kind, read.text, read.problem) == ("answered", "Ja, det går.", "")
    assert read.recovered  # counted in logs and eval output
    valid = json.dumps({"kind": "answered", "answer": "Ja, det går."})
    assert not parse_answer(Completion(text=valid, model="m"), Context(sources=[])).recovered
    cut = Completion(text=text, model="m", extra={"finish_reason": "length"})
    assert parse_answer(cut, Context(sources=[])).kind == "failed"
    # A recovered answer still passes the same checks as any other.
    pointer = '{"kind": "answered", "answer": "(se ovan)" "quotes": []}'
    failed = parse_answer(Completion(text=pointer, model="m"), Context(sources=[]))
    assert (failed.kind, failed.problem) == ("failed", "no answer in the answer field")


def test_the_language_verdict_keeps_what_cannot_be_told_apart_from_a_match() -> None:
    from permitnav.answering.answerer import language_verdict

    swedish = "Ja, du kan byta arbetsgivare om du har haft arbetstillstånd i minst två år."
    english = "Yes, you can change employer if you have held a work permit for two years."
    assert language_verdict(swedish, "sv") == "match"
    assert language_verdict(english, "sv") == "mismatch"
    assert language_verdict(english, "en") == "match"
    assert language_verdict("Ja [S1].", "sv") == "unknown"  # too short to tell: not a match
    assert language_verdict(swedish, None) == "unknown"  # the question was not in one language


def test_quotes_left_out_are_counted_not_kept() -> None:
    ctx = context_with("Lönen ska vara minst 90 procent av medianlönen.")
    exact = {"source": "S1", "swedish": "minst 90 procent av medianlönen", "translation": "x"}
    again = {"source": "S1", "swedish": "Lönen ska vara", "translation": "a second, also exact"}
    invented = {"source": "S1", "swedish": "minst 80 procent", "translation": "x"}
    elsewhere = {"source": "S9", "swedish": "minst 90 procent", "translation": "x"}
    answer = parse_answer(
        reply({"kind": "answered", "answer": "Yes [S1].", "quotes": [exact, again]}), ctx
    )
    assert answer.dropped_quotes == 0  # a second quote for a source is not an error
    answer = parse_answer(
        reply({"kind": "answered", "answer": "Yes [S1].", "quotes": [invented, elsewhere]}), ctx
    )
    assert answer.dropped_quotes == 2  # not in the source's words; for a source not given


def test_an_item_can_accept_another_kind_as_right() -> None:
    import dataclasses

    from permitnav.answering.answerer import Answer
    from permitnav.evals.answers import AnswerResult, kind_table
    from tests.test_retriever import item

    asks = item("c", "can I apply?", [], expected_kind="follow_up")
    lenient = dataclasses.replace(asks, id="d", also_accepts=("answered",))
    results = [
        AnswerResult(asks, Answer(kind="answered", text="x")),
        AnswerResult(lenient, Answer(kind="answered", text="x")),
        AnswerResult(lenient, Answer(kind="follow_up", text="x")),
        AnswerResult(lenient, Answer(kind="not_settled", text="x")),
    ]
    assert [r.correct for r in results] == [False, True, True, False]
    (row,) = kind_table(results)
    assert (row.n, row.correct) == (4, 2)


def test_the_validator_checks_also_accepts(tmp_path) -> None:
    import subprocess
    import sys
    from pathlib import Path

    lines = [
        json.loads(text)
        for text in Path("evals/golden.citizenship.jsonl").read_text().splitlines()
        if text.startswith('{"id": "cit-can-i-apply-1112-')
    ]
    assert len(lines) == 2  # the English item and its Swedish translation
    for value, ok in ((["answered"], True), (["maybe"], False), ([], False)):
        for line in lines:
            line["also_accepts"] = value
        path = tmp_path / "golden.jsonl"
        path.write_text("".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines))
        run = subprocess.run(
            [sys.executable, "scripts/validate_golden.py", str(path)], capture_output=True
        )
        assert (run.returncode == 0) is ok, value
