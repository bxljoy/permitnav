"""The answering service: shared models behind a lock, no question text kept on disk."""

from __future__ import annotations

import threading
import time
from datetime import date

import pytest

from permitnav.retrieval.retriever import RetrievalConfig
from permitnav.retrieval.translate import LLMTranslator
from permitnav.service import AnswerService


class SlowEmbedder:
    model_id = "fake"
    dims = 3

    def __init__(self) -> None:
        self.active = 0
        self.most_at_once = 0

    def embed_query(self, text: str) -> list[float]:
        self.active += 1
        self.most_at_once = max(self.most_at_once, self.active)
        time.sleep(0.02)
        self.active -= 1
        return [1.0, 0.0, 0.0]

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self.embed_query(t) for t in texts]


def test_the_shared_embedder_is_called_by_one_thread_at_a_time() -> None:
    embedder = SlowEmbedder()
    service = AnswerService(model="m", embedder=embedder, llm=None, config=RetrievalConfig())
    threads = [threading.Thread(target=service.embedder.embed_query, args=("q",)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert embedder.most_at_once == 1


def test_each_request_gets_its_own_translator_that_keeps_nothing_on_disk() -> None:
    config = RetrievalConfig(translate=True, keyword_weight=0.5)
    service = AnswerService(
        model="m", embedder=SlowEmbedder(), llm=object(), config=config, translate_model="t"
    )
    first, second = service._translator(), service._translator()
    assert isinstance(first, LLMTranslator) and first is not second
    assert first._cache_path is None


def test_no_translator_when_translation_is_off() -> None:
    service = AnswerService(
        model="m", embedder=SlowEmbedder(), llm=object(), config=RetrievalConfig(translate=False)
    )
    assert service._translator() is None


@pytest.mark.db
def test_a_source_is_read_in_the_exact_wording_that_was_cited(fresh_database_url) -> None:
    """The citation panel (phase 6) shows the wording the answer was given from."""

    import psycopg

    from tests.test_ingest import FIXTURE, ingest

    with psycopg.connect(fresh_database_url) as conn:
        ingest(conn, FIXTURE, 20)
        conn.commit()
    service = AnswerService(
        model="m", embedder=SlowEmbedder(), llm=None, config=RetrievalConfig(),
        database_url=fresh_database_url,
    )  # fmt: skip
    with psycopg.connect(fresh_database_url) as conn:
        row = conn.execute(  # a section with an older and a newer wording
            "SELECT unit_id FROM unit_version GROUP BY unit_id HAVING count(*) > 1 LIMIT 1"
        ).fetchone()
        assert row is not None
        unit = row[0]
        versions = conn.execute(
            "SELECT id, text, valid_from FROM unit_version WHERE unit_id = %s ORDER BY id",
            (unit,),
        ).fetchall()
    assert len(versions) >= 2
    for version_id, text, valid_from in versions:  # each exactly as cited, older ones too
        got = service.source(version_id)
        assert got is not None and got["text"] == text and got["unit_id"] == unit
        assert str(valid_from) in got["dates"] if valid_from else True
    assert service.source(10**9) is None


@pytest.mark.db
def test_a_question_is_declined_before_any_work_once_the_days_cap_is_reached(
    fresh_database_url,
) -> None:
    import psycopg

    from permitnav import spend

    class NeverCalled:
        def complete(self, request):
            raise AssertionError("no model call after the cap is reached")

    service = AnswerService(
        model="m", embedder=SlowEmbedder(), llm=NeverCalled(), config=RetrievalConfig(),
        database_url=fresh_database_url, spend_cap_usd=1.0,
    )  # fmt: skip
    with psycopg.connect(fresh_database_url) as conn:
        spend.record_call(conn, 1.0)
    with pytest.raises(spend.SpendCapReached):
        service.answer("Lönekrav?", date(2026, 11, 25))
    with psycopg.connect(fresh_database_url) as conn:
        assert spend.days(conn)[0].refused == 1  # counted although the question failed


def test_online_evals_are_optional_and_reached_through_the_service() -> None:
    from permitnav.answering.answerer import Answer

    class Online:
        def __init__(self) -> None:
            self.calls: list[tuple] = []

        def answered(self, answer, question, history, trace_id, undelivered) -> None:
            self.calls.append(("answered", answer.kind, question, history, trace_id, undelivered))

        def rated(self, trace_id, helpful, count=True) -> bool:
            self.calls.append(("rated", trace_id, helpful) if count else ("changed", trace_id))
            return True

        def close(self) -> None:
            self.calls.append(("close",))

    answer = Answer(kind="answered", text="x")
    without = AnswerService(model="m", embedder=SlowEmbedder(), llm=None, config=RetrievalConfig())
    without.record(answer, "q", [], "t")  # nothing configured: nothing happens
    assert without.rate("t", True) is False  # not counted anywhere: not "saved"
    without.close()
    online = Online()
    service = AnswerService(
        model="m", embedder=SlowEmbedder(), llm=None, config=RetrievalConfig(), online=online
    )
    service.record(answer, "q", ["earlier"], "t")
    service.record(answer, "q", [], "t", undelivered=True)
    assert service.rate(None, False) is True
    assert service.rate("t", True, count=False) is True  # a changed click: said as one
    service.close()
    assert online.calls == [
        ("answered", "answered", "q", ["earlier"], "t", False),
        ("answered", "answered", "q", [], "t", True),
        ("rated", None, False),
        ("changed", "t"),
        ("close",),
    ]


@pytest.mark.db
def test_a_search_keeps_a_floor_for_translated_queries(
    fresh_database_url, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An answer leaves a translated question to its model (XIA-139). MCP's `search` has no
    model to decline it: nothing when neither the query nor its translation is near a source."""
    import psycopg

    from permitnav.corpus.indexing import build_chunks, embed_chunks
    from permitnav.llm.fake import ScriptedLLM
    from tests.test_ingest import FIXTURE, ingest
    from tests.test_retriever import FAKE

    with psycopg.connect(fresh_database_url) as conn:
        ingest(conn, FIXTURE, 20)
        build_chunks(conn, "structure")
        embed_chunks(conn, FAKE)
        conn.commit()

    def search(translation: str) -> list[dict]:
        config = RetrievalConfig(
            mode="hybrid", translate=True, keyword_weight=0.5, translated_page_weight=1.0
        )
        return AnswerService(
            model="m", embedder=FAKE, llm=ScriptedLLM(translation), config=config,
            translate_model="m", database_url=fresh_database_url,
        ).search("wage?", date(2026, 11, 20))  # fmt: skip

    # The fake embedder's scores are of another size than bge-m3's.
    monkeypatch.setattr("permitnav.service.BGE_M3_FLOOR", 0.1)
    assert search("lönen medianlönen procent lönekravet")  # found through its translation
    assert search("xyzzy") == []


@pytest.mark.db
def test_a_search_gives_the_sources_an_answer_would_be_written_from(fresh_database_url) -> None:
    """MCP's `search`: the answer's retrieval and context, without the answer model."""
    import psycopg

    from permitnav.corpus.indexing import build_chunks, embed_chunks
    from tests.test_ingest import FIXTURE, ingest
    from tests.test_retriever import FAKE

    with psycopg.connect(fresh_database_url) as conn:
        ingest(conn, FIXTURE, 20)
        build_chunks(conn, "structure")
        embed_chunks(conn, FAKE)
        conn.commit()

    class NeverCalled:
        def complete(self, request):
            raise AssertionError("a search writes no answer")

    service = AnswerService(
        model="m", embedder=FAKE, llm=NeverCalled(), config=RetrievalConfig(mode="hybrid"),
        database_url=fresh_database_url,
    )  # fmt: skip
    found = service.search("Vad säger 6 kap. 3 § utlänningslagen?", date(2026, 11, 20))
    assert found[0]["unit_id"] == "sfs:2005:716/6kap/3§"
    assert found[0]["role"] == "retrieved"
    assert len({s["version_id"] for s in found}) == len(found)
    for source in found:
        assert set(source) == {
            "version_id", "unit_id", "role", "authority", "heading", "url", "dates", "text",
        }  # fmt: skip
        assert source["text"] and source["dates"]
        assert service.source(source["version_id"]) is not None  # what `fetch` opens
