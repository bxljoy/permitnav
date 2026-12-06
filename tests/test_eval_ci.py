"""The retrieval eval without models (CI): recorded queries and the eval corpus snapshot."""

from __future__ import annotations

import gzip
from datetime import date
from pathlib import Path

import psycopg
import pytest

from permitnav.evals.replay import (
    MissingQuery,
    QueryCache,
    RecordingEmbedder,
    RecordingTranslator,
    ReplayEmbedder,
    ReplayTranslator,
)
from tests.test_retriever import FAKE


class Translator:
    calls = 1
    cost_usd = 0.01
    cost_unknown = 0

    def translate(self, question: str) -> str:
        return "sv: " + question


def test_recorded_queries_replay_exactly(tmp_path: Path) -> None:
    cache = QueryCache()
    embedder = RecordingEmbedder(FAKE, cache)
    translator = RecordingTranslator(Translator(), cache)
    vector = embedder.embed_query("salary requirement")
    assert translator.translate("salary requirement") == "sv: salary requirement"
    assert translator.calls == 1  # the real translator's counters show through
    cache.save(tmp_path / "q.json")

    loaded = QueryCache.load(tmp_path / "q.json")
    assert loaded.model_id == FAKE.model_id
    assert ReplayEmbedder(loaded).embed_query("salary requirement") == vector
    assert ReplayTranslator(loaded).translate("salary requirement") == "sv: salary requirement"


def test_recorded_vectors_are_the_float32_values_replay_returns() -> None:
    cache = QueryCache()
    vector = RecordingEmbedder(FAKE, cache).embed_query("q")
    assert vector == cache.vectors["q"]  # the recording run already sees float32 values


def test_an_unrecorded_text_fails_loudly() -> None:
    with pytest.raises(MissingQuery, match="vector"):
        ReplayEmbedder(QueryCache()).embed_query("new question")
    with pytest.raises(MissingQuery, match="translation"):
        ReplayTranslator(QueryCache()).translate("new question")


def test_an_unknown_replay_format_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "q.json"
    path.write_text('{"format": 99}')
    with pytest.raises(ValueError, match="format"):
        QueryCache.load(path)


DESCRIPTION = "En beskrivning som en modell har skrivit, inte en källa."
PAPER = "Ställningstagandets egna ord: en tolkning som inte har publicerats här."


def _through_points(conn: psycopg.Connection, question: str) -> list[tuple[str, bool]]:
    """The sources for a question with points searched: each unit, and whether a point found it."""
    from permitnav.retrieval.retriever import RetrievalConfig, Retriever

    searcher = Retriever(conn, FAKE, RetrievalConfig(points=True))
    return [(h.unit_id, h.via_point) for h in searcher.search(question, date(2026, 11, 20), k=8)]


def _a_position_paper(conn: psycopg.Connection) -> None:
    """One section of a legal position paper, as the nightly refresh stores them."""
    from datetime import UTC, datetime

    from permitnav.corpus.store import ingest_position_paper
    from permitnav.parsing.types import ParsedUnit
    from permitnav.sources.raw import RawFetch

    paper = ParsedUnit(
        unit_id="rs:RS/900/2026/1",
        source_type="position_paper",
        authority="position_paper",
        language="sv",
        document="rs:RS/900/2026",
        heading="RS/900/2026 1",
        url="https://lifos.example/paper",
        text=PAPER,
        valid_from=date(2026, 1, 1),
    )
    raw = RawFetch(
        "lifos", "https://lifos.example/paper.pdf", datetime(2026, 11, 20, tzinfo=UTC), b"%PDF",
        "paper-hash", 200,
    )  # fmt: skip
    ingest_position_paper(conn, raw, [paper], "rs:RS/900/2026")


def _indexed_corpus(url: str) -> int:
    """A corpus with every kind of chunk and of source. Returns the number of point chunks."""
    from permitnav.corpus.indexing import build_chunks, build_points, embed_chunks
    from tests.test_ingest import FIXTURE, ingest

    with psycopg.connect(url) as conn:
        ingest(conn, FIXTURE, 20)
        _a_position_paper(conn)
        # A wording the sources no longer show: exported like any other.
        conn.execute(
            "UPDATE unit_version SET observed_to = now() WHERE id ="
            " (SELECT max(id) FROM unit_version WHERE unit_id LIKE 'sfs:%')"
        )
        build_chunks(conn, "structure")
        build_chunks(conn, "fixed500")
        points = build_points(conn)
        conn.execute(
            "INSERT INTO chunk (version_id, strategy, ordinal, text, ts_config, kind)"
            " SELECT version_id, strategy, 1000, %s, ts_config, 'description'"
            " FROM chunk WHERE kind = 'point' LIMIT 1",
            (DESCRIPTION,),
        )
        embed_chunks(conn, FAKE)
        conn.commit()
    return points


@pytest.mark.db
def test_the_snapshot_round_trips_and_searches_the_same(tmp_path: Path, database_url) -> None:
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    from permitnav import db
    from permitnav.corpus.snapshot import export_snapshot, import_snapshot
    from permitnav.retrieval.retriever import Retriever

    names = []
    urls = []
    with psycopg.connect(database_url, autocommit=True) as admin:
        for suffix in ("src", "dst"):
            name = f"{make_conninfo(database_url).split('dbname=')[-1].split()[0]}_{suffix}"
            admin.execute(
                sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
            )
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            names.append(name)
            urls.append(make_conninfo(database_url, dbname=name))
    try:
        for url in urls:
            with psycopg.connect(url) as conn:
                db.migrate(conn)
        points = _indexed_corpus(urls[0])
        path = tmp_path / "corpus.txt.gz"
        from permitnav.corpus import reread

        with psycopg.connect(urls[0]) as conn:
            with conn.transaction():
                reread.set_page_reading(conn, 2)  # how this corpus's pages were read
            manifest = export_snapshot(conn, path, "abc123")
            query = "lönen medianlönen procent lönekravet"
            before = [
                h.unit_id for h in Retriever(conn, FAKE).search(query, date(2026, 11, 20), k=8)
            ]
            # A point's own words as the question: its section is found through the point.
            (point,) = conn.execute(
                "SELECT substr(text, strpos(text, E'\\n\\n') + 2) FROM chunk"
                " WHERE kind = 'point' ORDER BY id LIMIT 1"
            ).fetchone()  # type: ignore[misc]
            through = _through_points(conn, point)
            assert any(via for _, via in through)
        assert manifest["commit"] == "abc123" and manifest["strategy"] == "structure"
        assert manifest["counts"]["chunk"] == manifest["counts"]["chunk_embedding_bge_m3"] > 0
        with gzip.open(path, "rt", encoding="utf-8") as f:
            written = f.read()
        assert "fixed500" not in written  # only the strategy the eval uses
        # A source's own text only: the points of law sections, never a model's description.
        assert DESCRIPTION not in written and "description" not in manifest["kinds"]
        assert points >= 2
        # Only the kinds of source decided on for publication: a position paper the service
        # holds and searches is not in the file, by its text, its id or its download.
        with psycopg.connect(urls[0]) as conn:
            held = conn.execute(
                "SELECT count(*) FROM chunk c JOIN unit_version v ON v.id = c.version_id"
                " WHERE v.unit_id LIKE 'rs:%' AND c.strategy = 'structure'"
            ).fetchone()
        assert held is not None and held[0] >= 1  # it was there to be left out
        assert "position_paper" not in manifest["source_types"]
        for trace in ("Ställningstagandets egna ord", "rs:RS/900/2026", "lifos", "paper-hash"):
            assert trace not in written
        # ... and the paper was among the sources here, so the search below has a place to fill.
        assert any(unit.startswith("rs:") for unit, _ in through) or any(
            unit.startswith("rs:") for unit in before
        )
        with psycopg.connect(urls[0]) as conn:
            wordings = conn.execute(
                "SELECT v.id, v.observed_to IS NOT NULL FROM unit_version v"
                " WHERE v.unit_id NOT LIKE 'rs:%' ORDER BY v.id"
            ).fetchall()
        assert any(closed for _, closed in wordings)

        with psycopg.connect(urls[1]) as conn:
            assert import_snapshot(conn, path)["counts"] == manifest["counts"]
            assert reread.page_reading(conn) == manifest["page_reading"] == 2
            # Every stored wording of the published kinds, the closed ones too: the export's
            # choice of wordings is by kind of source and by nothing else.
            assert (
                wordings
                == conn.execute(
                    "SELECT id, observed_to IS NOT NULL FROM unit_version ORDER BY id"
                ).fetchall()
            )
            sources = {r[0] for r in conn.execute("SELECT source_type FROM unit").fetchall()}
            assert sources and sources <= set(manifest["source_types"])
            assert not conn.execute("SELECT 1 FROM download WHERE source = 'lifos'").fetchall()
            kinds = dict(conn.execute("SELECT kind, count(*) FROM chunk GROUP BY 1").fetchall())
            assert set(kinds) == {"text", "point"} and kinds["point"] == points
            after = [
                h.unit_id for h in Retriever(conn, FAKE).search(query, date(2026, 11, 20), k=8)
            ]
            # The points search the same too: their vectors and their sections' text came over.
            # (Where the paper took a place among the sources, another section has it now:
            # what was found beside the paper is found here, in the same order.)
            kept = [hit for hit in through if not hit[0].startswith("rs:")]
            assert kept and [h for h in _through_points(conn, point) if h in kept] == kept
            # New rows after an import get fresh ids (the sequences were moved on).
            conn.execute(
                "INSERT INTO download (source, url, fetched_at, content_hash, storage_path,"
                " http_status) VALUES ('t', 'u', now(), 'h', 'p', 200)"
            )
            with pytest.raises(ValueError, match="already holds"):
                import_snapshot(conn, path)
        published = [unit for unit in before if not unit.startswith("rs:")]
        assert published and [unit for unit in after if unit in published] == published
    finally:
        with psycopg.connect(database_url, autocommit=True) as admin:
            for name in names:
                admin.execute(
                    sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
                )


@pytest.mark.db
def test_a_snapshot_from_another_schema_is_refused(
    tmp_path: Path, conn: psycopg.Connection
) -> None:
    from permitnav.corpus.snapshot import HEADER, import_snapshot

    path = tmp_path / "old.txt.gz"
    with gzip.open(path, "wt") as f:
        f.write(f'{HEADER}\n{{"schema": "999_future.sql", "counts": {{}}}}\n')
    with pytest.raises(ValueError, match="schema"):
        import_snapshot(conn, path)


def test_a_file_that_is_not_a_snapshot_is_refused(tmp_path: Path) -> None:
    from permitnav.corpus.snapshot import read_manifest

    path = tmp_path / "x.gz"
    with gzip.open(path, "wt") as f:
        f.write("something else\n")
    with pytest.raises(ValueError, match="not an eval corpus"):
        read_manifest(path)


@pytest.mark.db
def test_import_refuses_a_database_with_any_corpus_rows(
    tmp_path: Path, conn: psycopg.Connection
) -> None:
    from permitnav.corpus.snapshot import HEADER, import_snapshot, latest_migration

    path = tmp_path / "s.txt.gz"
    with gzip.open(path, "wt") as f:
        f.write(f'{HEADER}\n{{"schema": "{latest_migration(conn)}", "counts": {{}}}}\n')
    conn.execute(
        "INSERT INTO download (source, url, fetched_at, content_hash, storage_path, http_status)"
        " VALUES ('t', 'u', now(), 'h', 'p', 200)"
    )
    with pytest.raises(ValueError, match="download rows"):
        import_snapshot(conn, path)


@pytest.mark.db
def test_export_needs_a_connection_outside_a_transaction(
    tmp_path: Path, conn: psycopg.Connection
) -> None:
    from permitnav.corpus.snapshot import export_snapshot

    with pytest.raises(RuntimeError, match="outside a transaction"):
        export_snapshot(conn, tmp_path / "x.txt.gz", "c")


def test_recorded_queries_are_replayed_only_with_the_same_settings(tmp_path: Path, capsys) -> None:
    from permitnav import cli

    QueryCache(settings={"file": "other.jsonl"}).save(tmp_path / "q.json")
    status = cli.main(["eval", "--queries", str(tmp_path / "q.json")])
    assert status == 1
    assert "recorded with other settings" in capsys.readouterr().out


def test_a_missing_queries_file_is_a_message_not_a_traceback(tmp_path: Path, capsys) -> None:
    from permitnav import cli

    assert cli.main(["eval", "--queries", str(tmp_path / "nope.json")]) == 1
    assert "cannot read recorded queries" in capsys.readouterr().out


def test_recording_wrappers_refuse_document_embedding() -> None:
    with pytest.raises(NotImplementedError):
        RecordingEmbedder(FAKE, QueryCache()).embed_documents(["chunk text"])


def test_a_recording_survives_options_that_only_lay_results_out(tmp_path: Path, capsys) -> None:
    """Recorded queries hold question vectors and translations: slots and ranks don't change
    them, so a new layout option must not invalidate every recording (CI would fail)."""
    from permitnav import cli

    settings = {
        "file": "evals/golden.dev.jsonl", "include_drafts": False,
        "config": {"mode": "hybrid", "translate": True, "translated_vector": False,
                   "translated_page_weight": 1.0, "translated_pages_untranslated_only": True,
                   "keyword_weight": 0.5, "other_slots": 1},
    }  # fmt: skip
    same_texts = {**settings, "config": {**settings["config"], "paper_slots": 1, "other_rank": 9}}
    assert cli._query_settings(same_texts) == cli._query_settings(settings)
    other_texts = {**settings, "config": {**settings["config"], "translate": False}}
    assert cli._query_settings(other_texts) != cli._query_settings(settings)


def test_named_items_must_have_an_expected_source_among_the_answers_sources() -> None:
    """The check behind `eval --must-find`: item 104's rule (apply from outside Sweden) must
    reach the answer model from any authoritative source, statute or page."""
    from types import SimpleNamespace

    from permitnav.evals.run import ItemResult, RetrievalRun, must_find

    def result(item_id: str, *ranks: int | None) -> ItemResult:
        return ItemResult(item=SimpleNamespace(id=item_id), retrieved=(), ranks=ranks)  # type: ignore[arg-type]

    run = RetrievalRun(results=[result("found", 6), result("deep", 9), result("split", 2, None)])
    assert must_find(run, ["found"], 8) == ([], [])
    unscored, missing = must_find(run, ["found", "deep", "split", "gone"], 8)
    assert unscored == ["gone"]  # a renamed or skipped item must not pass silently
    assert missing == [
        "deep: no expected source in the top 8 (ranks 9)",
        "split: no expected source in the top 8 (ranks 2, -)",
    ]
    assert must_find(run, [], 8) == ([], [])
