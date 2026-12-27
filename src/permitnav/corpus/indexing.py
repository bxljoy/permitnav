"""Building chunks and embeddings for stored versions. Both steps are incremental: they only
work on versions without chunks, and chunks without a vector, so re-running is cheap."""

from __future__ import annotations

import math
from collections.abc import Callable

import psycopg
from psycopg import sql

from permitnav.corpus.chunking import STRATEGIES, chunk_text, points
from permitnav.embedding.port import Embedder

# One table per model, because dimensions differ and pgvector indexes are per column.
EMBEDDING_TABLES = {"BAAI/bge-m3": "chunk_embedding_bge_m3"}
TS_CONFIG = {"sv": "swedish", "en": "english"}

# What there is to embed. Read by the functions that do the work and by `needs_embedding`,
# which says whether there is any, so that the two cannot disagree.
STALE_HEADINGS = sql.SQL(
    """
    SELECT v.id, u.heading, v.text, u.language, u.source_type
    FROM unit_version v JOIN unit u ON u.id = v.unit_id
    WHERE EXISTS (
      SELECT 1 FROM chunk c WHERE c.version_id = v.id AND c.strategy = 'structure'
        AND left(c.text, length(u.heading) + 2) <> u.heading || E'\\n\\n')
    ORDER BY v.id
    """
)


def _without_vector(table: str) -> sql.Composed:
    return sql.SQL(
        "SELECT c.id, c.text FROM chunk c WHERE NOT EXISTS"
        " (SELECT 1 FROM {table} e WHERE e.chunk_id = c.id) ORDER BY c.id"
    ).format(table=sql.Identifier(table))


def needs_embedding(conn: psycopg.Connection, model_id: str, headings: bool) -> bool:
    """Whether `embed_chunks`, or with `headings` also `rebuild_stale_headings`, has anything
    to do: asked before the model is loaded, which most nights is for nothing (XIA-138)."""
    table = EMBEDDING_TABLES.get(model_id)
    if table is None:
        raise ValueError(f"no embedding table for model {model_id!r}")
    work: list[sql.Composable] = [_without_vector(table)]
    if headings:
        work.append(STALE_HEADINGS)
    with conn.transaction():
        return any(
            conn.execute(sql.SQL("SELECT EXISTS ({})").format(query)).fetchone() == (True,)
            for query in work
        )


def rebuild_stale_headings(
    conn: psycopg.Connection, embedder: Embedder, batch_size: int = 64, group: int = 50
) -> int:
    """Rebuild the chunks of wordings whose unit heading changed. Returns wordings rebuilt.

    Chunks are built once per wording and start with the unit's heading ("<heading>\\n\\n
    <body>"): a unit whose heading changed while its wording did not (a statute without
    chapters got its name and part in the heading, 2026-12-12; a page section renamed) keeps
    chunks with the old heading. The new text and point chunks, and the descriptions under
    the new heading (kept: they cost a model call to write), are embedded first and swapped
    in with their vectors in one transaction, so a wording is never without findable chunks
    (both searches join the vector table). Only the 'structure' strategy holds headings.
    Wordings are rebuilt `group` at a time, each group its own transaction.
    """
    table = EMBEDDING_TABLES.get(embedder.model_id)
    if table is None:
        raise ValueError(f"no embedding table for model {embedder.model_id!r}")
    with conn.transaction():  # end the read before the embedding
        stale = conn.execute(STALE_HEADINGS).fetchall()
    for start in range(0, len(stale), group):
        _rebuild(conn, embedder, table, stale[start : start + group], batch_size)
    return len(stale)


def _rebuild(
    conn: psycopg.Connection, embedder: Embedder, table: str, stale: list, batch_size: int
) -> None:
    ids = [row[0] for row in stale]
    with conn.transaction():
        descriptions = conn.execute(
            "SELECT id, version_id, text FROM chunk WHERE version_id = ANY(%s)"
            " AND strategy = 'structure' AND kind = 'description'",
            (ids,),
        ).fetchall()
    headings = {vid: heading for vid, heading, *_ in stale}
    new: list[tuple[int, int, str, str, str]] = []  # version, ordinal, text, config, kind
    for vid, heading, body, language, source_type in stale:
        config = TS_CONFIG[language]
        new += [
            (vid, n, text, config, "text")
            for n, text in enumerate(chunk_text(POINT_STRATEGY, heading, body))
        ]
        if source_type in POINT_SOURCE_TYPES:
            new += [
                (vid, FIRST_POINT_ORDINAL + n, text, config, "point")
                for n, text in enumerate(points(heading, body))
            ]
    # "<old heading>\\n\\n<description>": the same description under the new heading
    renamed = [
        (cid, headings[vid] + "\n\n" + text.split("\n\n", 1)[-1]) for cid, vid, text in descriptions
    ]
    texts = [row[2] for row in new] + [text for _, text in renamed]
    vectors: list[str] = []
    for start in range(0, len(texts), batch_size):
        batch = texts[start : start + batch_size]
        returned = embedder.embed_documents(batch)
        if len(returned) != len(batch):
            raise ValueError(
                f"{embedder.model_id} returned {len(returned)} vectors for {len(batch)}"
            )
        for vector in returned:
            if len(vector) != embedder.dims or not all(math.isfinite(x) for x in vector):
                raise ValueError(f"{embedder.model_id} returned an unusable vector")
            vectors.append(to_pgvector(vector))
    old = "SELECT id FROM chunk WHERE version_id = ANY(%s) AND strategy = 'structure'"
    with conn.transaction():
        for other in EMBEDDING_TABLES.values():  # a model not run here embeds them again
            conn.execute(
                sql.SQL("DELETE FROM {} WHERE chunk_id IN (" + old + ")").format(
                    sql.Identifier(other)
                ),
                (ids,),
            )
        conn.execute(
            "DELETE FROM chunk WHERE id IN (" + old + " AND kind IN ('text', 'point'))", (ids,)
        )
        insert_vector = sql.SQL(
            "INSERT INTO {} (chunk_id, embedding) VALUES (%s, %s::vector)"
        ).format(sql.Identifier(table))
        for (vid, ordinal, text, config, kind), vector in zip(
            new, vectors[: len(new)], strict=True
        ):
            row = conn.execute(
                "INSERT INTO chunk (version_id, strategy, ordinal, text, ts_config, kind)"
                " VALUES (%s, 'structure', %s, %s, %s::regconfig, %s) RETURNING id",
                (vid, ordinal, text, config, kind),
            ).fetchone()
            assert row is not None
            conn.execute(insert_vector, (row[0], vector))
        for (cid, text), vector in zip(renamed, vectors[len(new) :], strict=True):
            conn.execute("UPDATE chunk SET text = %s WHERE id = %s", (text, cid))
            conn.execute(insert_vector, (cid, vector))


def build_chunks(conn: psycopg.Connection, strategy: str) -> int:
    """Chunk every version that has no chunks for this strategy yet. Returns chunks created."""
    if strategy not in STRATEGIES:
        raise ValueError(f"unknown chunking strategy: {strategy!r}")
    with conn.transaction():
        rows = conn.execute(
            """
            SELECT v.id, u.heading, v.text, u.language
            FROM unit_version v JOIN unit u ON u.id = v.unit_id
            WHERE NOT EXISTS (
              SELECT 1 FROM chunk c WHERE c.version_id = v.id AND c.strategy = %s
                AND c.kind = 'text')
            ORDER BY v.id
            """,
            (strategy,),
        ).fetchall()
        records = [
            (version_id, strategy, ordinal, text, TS_CONFIG[language])
            for version_id, heading, body, language in rows
            for ordinal, text in enumerate(chunk_text(strategy, heading, body))
        ]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO chunk (version_id, strategy, ordinal, text, ts_config)"
                " VALUES (%s, %s, %s, %s, %s::regconfig)",
                records,
            )
    return len(records)


# Points are made for the strategy production searches, and for law only: a page's numbered
# list is steps to follow, not cases of one rule.
POINT_STRATEGY = "structure"
POINT_SOURCE_TYPES = ("statute", "transitional")
FIRST_POINT_ORDINAL = 2000  # after a wording's text chunks (from 0) and descriptions (1000)


def build_points(conn: psycopg.Connection) -> int:
    """A chunk of kind 'point' for each numbered point of every law wording that has text
    chunks and no points yet (chunking.points). Returns chunks created. A wording without
    points is read again each time, which costs a pass over some 1,500 texts."""
    with conn.transaction():
        rows = conn.execute(
            """
            SELECT v.id, u.heading, v.text, u.language
            FROM unit_version v JOIN unit u ON u.id = v.unit_id
            WHERE u.source_type = ANY(%s)
              AND EXISTS (SELECT 1 FROM chunk c WHERE c.version_id = v.id AND c.strategy = %s
                          AND c.kind = 'text')
              AND NOT EXISTS (SELECT 1 FROM chunk c WHERE c.version_id = v.id
                              AND c.strategy = %s AND c.kind = 'point')
            ORDER BY v.id
            """,
            (list(POINT_SOURCE_TYPES), POINT_STRATEGY, POINT_STRATEGY),
        ).fetchall()
        records = [
            (version_id, POINT_STRATEGY, FIRST_POINT_ORDINAL + ordinal, text, TS_CONFIG[language])
            for version_id, heading, body, language in rows
            for ordinal, text in enumerate(points(heading, body))
        ]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO chunk (version_id, strategy, ordinal, text, ts_config, kind)"
                " VALUES (%s, %s, %s, %s, %s::regconfig, 'point')",
                records,
            )
    return len(records)


def embed_chunks(
    conn: psycopg.Connection,
    embedder: Embedder,
    table: str | None = None,
    batch_size: int = 64,
    on_batch: Callable[[int, int], None] | None = None,
    allow_foreign_model: bool = False,
) -> int:
    """Embed every chunk that has no vector in the model's table yet. Returns chunks embedded.

    Each batch is its own transaction (on an idle connection), so an interrupted run keeps
    what it finished. A table belongs to one model: writing another model's vectors into it
    would make a later real run skip those chunks, so that is refused unless
    `allow_foreign_model` (tests only).
    """
    owner = {t: m for m, t in EMBEDDING_TABLES.items()}
    table = table or EMBEDDING_TABLES.get(embedder.model_id)
    if table is None:
        raise ValueError(f"no embedding table for model {embedder.model_id!r}")
    if owner.get(table, embedder.model_id) != embedder.model_id and not allow_foreign_model:
        raise ValueError(f"{table} holds {owner[table]} vectors, not {embedder.model_id}")
    with conn.transaction():  # end the read, so each batch below is a real transaction
        todo = conn.execute(_without_vector(table)).fetchall()
    insert = sql.SQL("INSERT INTO {table} (chunk_id, embedding) VALUES (%s, %s::vector)").format(
        table=sql.Identifier(table)
    )
    done = 0
    for start in range(0, len(todo), batch_size):
        batch = todo[start : start + batch_size]
        vectors = embedder.embed_documents([text for _, text in batch])
        for (chunk_id, _), vector in zip(batch, vectors, strict=True):
            if len(vector) != embedder.dims:
                raise ValueError(f"{embedder.model_id} returned vectors of the wrong size")
            if not all(math.isfinite(x) for x in vector):  # e.g. fp16 overflow on the GPU
                raise ValueError(f"{embedder.model_id} returned NaN/inf for chunk {chunk_id}")
        with conn.transaction(), conn.cursor() as cur:
            cur.executemany(
                insert,
                [
                    (chunk_id, to_pgvector(v))
                    for (chunk_id, _), v in zip(batch, vectors, strict=True)
                ],
            )
        done += len(batch)
        if on_batch:
            on_batch(done, len(todo))
    return done


def to_pgvector(vector: list[float]) -> str:
    """pgvector's text format, so no extra Python package is needed."""
    return "[" + ",".join(f"{x:.7g}" for x in vector) + "]"
