"""The eval corpus: a snapshot of what the retrieval eval searches, for CI (phase 3).

Contents: every stored wording of the kinds of source that are published (`SOURCE_TYPES`,
below), their units, downloads (metadata only, never page
content), citation and transitional links, page translations, and `structure` chunks with
their bge-m3 embeddings: a wording's text and, since `eval-corpus-2026-12-05`, the numbered
points of law sections (cut from the same text). Never a chunk of another kind: a
plain-language description of a section (phase 5) is written by a model, not by a source.
All of those wordings, closed ones too, so the eval in CI sees of them what a local run
sees (a golden item may expect a section a page no longer shows, or a date before the
current wording).
This includes the statute history rebuilt from the amending acts (phase 4), so the CI eval can
test questions whose answer depends on which wording applies. It is published as a public
GitHub release asset, so it holds public source text only: statutes and the wordings rebuilt
from the official SFS acts (no copyright, 9 § upphovsrättslagen), Migrationsverket's text
(free reuse with attribution) and rulings (CC0). Never the change log (the service's own
record of what changed when): it is not exported. Only the kinds of source named in
`SOURCE_TYPES`: Migrationsverket's legal position papers, which the service reads from
Lifos, have not been decided on for publication and are left out, with everything of theirs
(wordings, downloads, chunks), and so is any kind of source added later until it is named.

Publishing the rebuilt history was decided on 2026-11-23, reversing an earlier note that kept it
private: it is derived only from free official sources, and the code that rebuilds it is
public in this repository, so publishing the data gives little away.

Format: gzip text. A header line, a JSON manifest line, then per table a `TABLE name cols`
line, PostgreSQL COPY text rows, and a `\\.` line.
"""

from __future__ import annotations

import gzip
import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from psycopg import sql

from permitnav import db
from permitnav.corpus import reread

HEADER = "PERMITNAV-EVAL-CORPUS 1"
END = "\\."
STRATEGY = "structure"
# The chunk kinds that are a source's own text. A description is a model's.
KINDS = ("text", "point")
# The kinds of source (`unit.source_type`) whose text is published. A list of what is in,
# not of what is out: a new kind of source stays unpublished until somebody adds it here.
SOURCE_TYPES = ("statute", "transitional", "ruling", "web_page")
_CHUNKS = (
    f"strategy = '{STRATEGY}' AND kind IN ({', '.join(repr(k) for k in KINDS)})"
    " AND version_id IN (SELECT id FROM kept_versions)"
)
SEQUENCES = {"download": "id", "unit_version": "id", "chunk": "id"}

# Each table with the rows to keep; `kept_versions` is a temporary table of version ids.
TABLES: list[tuple[str, str]] = [
    (
        "download",
        "id IN (SELECT download_id FROM unit_version WHERE id IN (SELECT id FROM kept_versions))",
    ),
    ("unit", "id IN (SELECT unit_id FROM unit_version WHERE id IN (SELECT id FROM kept_versions))"),
    ("unit_version", "id IN (SELECT id FROM kept_versions)"),
    (
        "unit_link",
        "to_version_id IN (SELECT id FROM kept_versions) AND from_unit_id IN"
        " (SELECT unit_id FROM unit_version WHERE id IN (SELECT id FROM kept_versions))",
    ),
    ("page_translation", "true"),
    ("chunk", _CHUNKS),
    ("chunk_embedding_bge_m3", f"chunk_id IN (SELECT id FROM chunk WHERE {_CHUNKS})"),
]


def latest_migration(conn: psycopg.Connection) -> str:
    row = conn.execute("SELECT max(name) FROM schema_migration").fetchone()
    return row[0] if row and row[0] else ""


def columns(conn: psycopg.Connection, table: str) -> list[str]:
    """The table's columns, without generated ones (COPY cannot write those)."""
    rows = conn.execute(
        """
        SELECT column_name FROM information_schema.columns
        WHERE table_schema = 'public' AND table_name = %s AND is_generated = 'NEVER'
        ORDER BY ordinal_position
        """,
        (table,),
    ).fetchall()
    return [r[0] for r in rows]


def export_snapshot(conn: psycopg.Connection, path: Path, commit: str) -> dict:
    """Write the eval corpus to `path`. Returns the manifest."""
    if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
        raise RuntimeError("export_snapshot needs a connection outside a transaction")
    with conn.transaction():
        # One snapshot of the data for the counts and the rows (an index run may commit).
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        conn.execute(
            "CREATE TEMP TABLE kept_versions ON COMMIT DROP AS SELECT v.id FROM unit_version v"
            " JOIN unit u ON u.id = v.unit_id WHERE u.source_type = ANY(%s)",
            (list(SOURCE_TYPES),),
        )
        counts = {}
        for table, where in TABLES:
            row = conn.execute(
                sql.SQL("SELECT count(*) FROM {} WHERE " + where).format(sql.Identifier(table))  # pyright: ignore[reportArgumentType]
            ).fetchone()
            counts[table] = row[0] if row else 0
        manifest = {
            "schema": latest_migration(conn),
            "commit": commit,
            "created": datetime.now(UTC).isoformat(timespec="seconds"),
            "strategy": STRATEGY,
            "kinds": list(KINDS),
            "source_types": list(SOURCE_TYPES),
            "counts": counts,
            # How its page sections were read (corpus.reread), so that a database loaded
            # from it knows, and does not ask for them to be read again.
            "page_reading": reread.page_reading(conn),
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        with gzip.open(path, "wb") as out:
            out.write(f"{HEADER}\n{json.dumps(manifest)}\n".encode())
            for table, where in TABLES:
                cols = columns(conn, table)
                out.write(f"TABLE {table} {','.join(cols)}\n".encode())
                query = sql.SQL("COPY (SELECT {} FROM {} WHERE " + where + ") TO STDOUT").format(  # pyright: ignore[reportArgumentType]
                    sql.SQL(", ").join(map(sql.Identifier, cols)), sql.Identifier(table)
                )
                with conn.cursor().copy(query) as copy:
                    for data in copy:
                        out.write(bytes(data))
                out.write(f"{END}\n".encode())
    return manifest


def read_manifest(path: Path) -> dict:
    with gzip.open(path, "rt", encoding="utf-8") as f:
        if f.readline().rstrip("\n") != HEADER:
            raise ValueError(f"{path}: not an eval corpus snapshot")
        return json.loads(f.readline())


def import_snapshot(conn: psycopg.Connection, path: Path) -> dict:
    """Load a snapshot into a migrated, empty database. Returns the manifest."""
    manifest = read_manifest(path)
    applied = {r[0] for r in conn.execute("SELECT name FROM schema_migration").fetchall()}
    if manifest["schema"] not in applied:
        raise ValueError(
            f"snapshot made at schema {manifest['schema']!r}, which this database has not"
            f" reached (latest: {latest_migration(conn)!r}): migrate first, or use a matching"
            " snapshot"
        )
    # A snapshot from an older schema imports too: migrations only add tables and columns,
    # and COPY names its columns, so an incompatible change still fails, loudly.
    for table, _ in TABLES:
        row = conn.execute(
            sql.SQL("SELECT EXISTS (SELECT 1 FROM {})").format(sql.Identifier(table))
        ).fetchone()
        if row and row[0]:
            raise ValueError(f"the database already holds {table} rows; import into an empty one")
    with conn.transaction(), gzip.open(path, "rt", encoding="utf-8") as f:
        for _ in range(2):  # the header and the manifest, checked above
            f.readline()
        for table, cols, rows in _tables(f):
            query = sql.SQL("COPY {} ({}) FROM STDIN").format(
                sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, cols))
            )
            with conn.cursor().copy(query) as copy:
                for line in rows:
                    copy.write(line)
        for table, column in SEQUENCES.items():
            conn.execute(
                sql.SQL(
                    "SELECT setval(pg_get_serial_sequence(%s, %s), coalesce(max({}), 1)) FROM {}"
                ).format(sql.Identifier(column), sql.Identifier(table)),
                (table, column),
            )
    with conn.transaction():  # a snapshot from before readings were numbered: the first
        reread.set_page_reading(conn, int(manifest.get("page_reading", reread.FIRST)))
    db.analyze(conn)  # a bulk load: without it the first searches run on guessed statistics
    return manifest


def _tables(lines: Iterator[str]) -> Iterator[tuple[str, list[str], Iterator[str]]]:
    for line in lines:
        kind, table, cols = line.rstrip("\n").split(" ", 2)
        if kind != "TABLE":
            raise ValueError(f"expected a TABLE line, got {line[:40]!r}")
        yield table, cols.split(","), _rows(lines)


def _rows(lines: Iterator[str]) -> Iterator[str]:
    for line in lines:
        if line.rstrip("\n") == END:
            return
        yield line
    raise ValueError("snapshot ends in the middle of a table")
