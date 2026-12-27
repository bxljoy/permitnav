"""Building chunks and embeddings (corpus.indexing), against a real Postgres."""

from __future__ import annotations

import psycopg
import pytest

from permitnav.corpus.indexing import build_chunks, build_points, embed_chunks
from permitnav.embedding.fake import FakeEmbedder
from tests.test_ingest import FIXTURE, count, ingest

pytestmark = pytest.mark.db
TABLE = "chunk_embedding_bge_m3"


def test_every_version_gets_structure_chunks_once(conn: psycopg.Connection) -> None:
    ingest(conn, FIXTURE, 20)
    versions = count(conn, "SELECT count(*) FROM unit_version")
    created = build_chunks(conn, "structure")
    assert created >= versions
    assert count(conn, "SELECT count(DISTINCT version_id) FROM chunk") == versions
    assert build_chunks(conn, "structure") == 0  # incremental


def test_law_wordings_get_their_points_once_and_nothing_else_does(
    conn: psycopg.Connection,
) -> None:
    ingest(conn, FIXTURE, 20)
    assert build_points(conn) == 0  # a wording without text chunks is not indexed yet
    build_chunks(conn, "structure")
    build_chunks(conn, "fixed500")
    texts = count(conn, "SELECT count(*) FROM chunk WHERE kind = 'text'")
    created = build_points(conn)
    assert created >= 2
    assert build_points(conn) == 0  # incremental
    assert count(conn, "SELECT count(*) FROM chunk WHERE kind = 'text'") == texts
    rows = conn.execute(
        "SELECT u.source_type, u.heading, c.text, c.ordinal, c.strategy, c.ts_config::text,"
        " v.text FROM chunk c JOIN unit_version v ON v.id = c.version_id"
        " JOIN unit u ON u.id = v.unit_id WHERE c.kind = 'point'"
    ).fetchall()
    assert len(rows) == created
    for source_type, heading, text, ordinal, strategy, config, wording in rows:
        assert source_type in ("statute", "transitional") and strategy == "structure"
        assert ordinal >= 2000 and config == "swedish"
        head, body = text.split("\n\n", 1)
        assert head == heading and body in wording
        assert body[0].isdigit() or body[1] == ")"
    # Every wording of the salary section has its points: the one in force and the older.
    salary = conn.execute(
        "SELECT count(DISTINCT c.version_id) FROM chunk c JOIN unit_version v"
        " ON v.id = c.version_id WHERE c.kind = 'point' AND v.unit_id = 'sfs:2005:716/6kap/2§'"
    ).fetchone()
    assert salary is not None and salary[0] >= 1
    # Points are embedded with the rest.
    embed_chunks(conn, FakeEmbedder(dims=1024), table=TABLE, allow_foreign_model=True)
    embedded = f"SELECT count(*) FROM {TABLE} e JOIN chunk c ON c.id = e.chunk_id"  # noqa: S608
    assert count(conn, embedded + " WHERE c.kind = 'point'") == created


def test_chunks_are_keyword_searchable_in_swedish(conn: psycopg.Connection) -> None:
    ingest(conn, FIXTURE, 20)
    build_chunks(conn, "structure")
    # Swedish stemming maps "medianlönen" to "medianlön". (It does not map every definite
    # form: "anställningsavtalet" stays as it is; see DESIGN.md open points.)
    hits = conn.execute(
        "SELECT c.text FROM chunk c WHERE c.tsv @@ plainto_tsquery('swedish', 'medianlönen')"
    ).fetchall()
    assert any("6 kap. Arbetstillstånd, 2 §" in row[0] for row in hits)


def test_both_strategies_coexist(conn: psycopg.Connection) -> None:
    ingest(conn, FIXTURE, 20)
    build_chunks(conn, "structure")
    build_chunks(conn, "fixed500")
    strategies = {row[0] for row in conn.execute("SELECT DISTINCT strategy FROM chunk").fetchall()}
    assert strategies == {"structure", "fixed500"}


def test_embedding_is_incremental_and_vectors_have_the_models_size(
    conn: psycopg.Connection,
) -> None:
    ingest(conn, FIXTURE, 20)
    chunks = build_chunks(conn, "structure")
    fake = FakeEmbedder(dims=1024)
    batches = []
    assert (
        embed_chunks(
            conn,
            fake,
            table=TABLE,
            batch_size=10,
            on_batch=lambda d, t: batches.append(d),
            allow_foreign_model=True,
        )
        == chunks
    )
    assert batches[-1] == chunks
    assert count(conn, f"SELECT count(*) FROM {TABLE}") == chunks
    assert count(conn, f"SELECT min(vector_dims(embedding)) FROM {TABLE}") == 1024
    assert embed_chunks(conn, fake, table=TABLE, allow_foreign_model=True) == 0


def test_nearest_chunk_by_vector_is_the_matching_section(conn: psycopg.Connection) -> None:
    ingest(conn, FIXTURE, 20)
    build_chunks(conn, "structure")
    fake = FakeEmbedder(dims=1024)
    embed_chunks(conn, fake, table=TABLE, allow_foreign_model=True)
    from permitnav.corpus.indexing import to_pgvector

    query = to_pgvector(fake.embed_query("lönen medianlönen procent lönekravet"))
    (text,) = conn.execute(
        f"SELECT c.text FROM {TABLE} e JOIN chunk c ON c.id = e.chunk_id"
        " ORDER BY e.embedding <=> %s::vector LIMIT 1",
        (query,),
    ).fetchone()  # type: ignore[misc]
    assert text.startswith("6 kap. Arbetstillstånd, 2 §")


def test_a_wrong_vector_size_is_rejected(conn: psycopg.Connection) -> None:
    ingest(conn, FIXTURE, 20)
    build_chunks(conn, "structure")
    with pytest.raises(ValueError, match="wrong size"):

        class Broken(FakeEmbedder):
            def embed_documents(self, texts: list[str]) -> list[list[float]]:
                return [[0.0] * 3 for _ in texts]

        embed_chunks(conn, Broken(dims=1024), table=TABLE, allow_foreign_model=True)


# --- regressions from the slice 3 code review (2026-11-22) -------------------------------------


def test_another_models_vectors_are_refused_for_the_bge_m3_table(conn: psycopg.Connection) -> None:
    ingest(conn, FIXTURE, 20)
    build_chunks(conn, "structure")
    with pytest.raises(ValueError, match="holds BAAI/bge-m3 vectors"):
        embed_chunks(conn, FakeEmbedder(dims=1024), table=TABLE)


def test_nan_vectors_are_rejected_before_writing(conn: psycopg.Connection) -> None:
    ingest(conn, FIXTURE, 20)
    build_chunks(conn, "structure")

    class Overflow(FakeEmbedder):
        def embed_documents(self, texts: list[str]) -> list[list[float]]:
            return [[float("nan")] * 1024 for _ in texts]

    with pytest.raises(ValueError, match="NaN/inf for chunk"):
        embed_chunks(conn, Overflow(dims=1024), table=TABLE, allow_foreign_model=True)


def test_an_interrupted_embedding_run_keeps_the_batches_it_finished(
    fresh_database_url: str,
) -> None:
    with psycopg.connect(fresh_database_url) as setup:
        ingest(setup, FIXTURE, 20)
        build_chunks(setup, "structure")

    class FailsOnSecondBatch(FakeEmbedder):
        calls = 0

        def embed_documents(self, texts: list[str]) -> list[list[float]]:
            self.calls += 1
            if self.calls == 2:
                raise KeyboardInterrupt
            return super().embed_documents(texts)

    with pytest.raises(KeyboardInterrupt), psycopg.connect(fresh_database_url) as conn:
        embed_chunks(
            conn, FailsOnSecondBatch(), table=TABLE, batch_size=5, allow_foreign_model=True
        )
    with psycopg.connect(fresh_database_url) as check:
        assert count(check, f"SELECT count(*) FROM {TABLE}") == 5


@pytest.fixture
def index(fresh_database_url: str, monkeypatch: pytest.MonkeyPatch):
    """`permitnav index` on a database of its own, with a model that notes each load."""
    from permitnav import cli
    from permitnav.embedding import bge_m3

    loads: list[str] = []

    class Loaded(FakeEmbedder):
        model_id = bge_m3.BgeM3Embedder.model_id
        device = "cpu"

        def __init__(self) -> None:
            super().__init__(dims=1024)
            self.model_id = bge_m3.BgeM3Embedder.model_id
            loads.append(self.model_id)

    monkeypatch.setenv("DATABASE_URL", fresh_database_url)
    monkeypatch.setattr(bge_m3, "BgeM3Embedder", Loaded)

    def run(*args: str) -> int:
        """How many times the model was loaded."""
        loads.clear()
        assert cli.main(["index", *args]) == 0
        return len(loads)

    return run


def test_the_model_is_loaded_only_when_there_is_something_to_embed(
    fresh_database_url: str, index, capsys
) -> None:
    assert index() == 0  # an empty database
    with psycopg.connect(fresh_database_url) as conn:
        ingest(conn, FIXTURE, 20)
    assert index() == 1
    capsys.readouterr()
    assert index() == 0  # most nights: nothing new
    assert "nothing to embed; BAAI/bge-m3 not loaded" in capsys.readouterr().out

    with psycopg.connect(fresh_database_url) as conn:  # one vector gone, of any chunk
        conn.execute(f"DELETE FROM {TABLE} WHERE chunk_id = (SELECT max(chunk_id) FROM {TABLE})")
    assert index() == 1
    assert index() == 0


def test_a_changed_heading_alone_loads_the_model(fresh_database_url: str, index) -> None:
    with psycopg.connect(fresh_database_url) as conn:
        ingest(conn, FIXTURE, 20)
    index()
    with psycopg.connect(fresh_database_url) as conn:
        conn.execute(
            "UPDATE unit SET heading = heading || ' (ny)' WHERE id = 'sfs:2005:716/6kap/2§'"
        )
        without = f"SELECT count(*) FROM chunk WHERE id NOT IN (SELECT chunk_id FROM {TABLE})"
        assert count(conn, without) == 0  # every chunk has its vector
    index("--strategy", "fixed500")  # another strategy's chunks hold no headings to rebuild
    assert index("--strategy", "fixed500") == 0
    assert index() == 1
    with psycopg.connect(fresh_database_url) as conn:
        assert count(conn, "SELECT count(*) FROM chunk WHERE text LIKE '%% (ny)\n\n%%'") > 0
    assert index() == 0


def test_index_without_the_embed_extra_prints_the_install_hint(
    fresh_database_url: str, monkeypatch, capsys
) -> None:
    import sys

    from permitnav import cli

    monkeypatch.setenv("DATABASE_URL", fresh_database_url)
    monkeypatch.setitem(sys.modules, "torch", None)  # import torch -> ImportError
    assert cli.main(["index"]) == 0  # nothing to embed: PyTorch is not even asked for
    with psycopg.connect(fresh_database_url) as conn:
        ingest(conn, FIXTURE, 20)
    assert cli.main(["index"]) == 1
    assert "uv sync --extra embed" in capsys.readouterr().out
