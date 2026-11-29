"""Reading stored web pages again after the parser was corrected.

A page section is dated by when it was seen (D5). When only the parser changes, the page did
not: taking the new reading in through an ordinary ingest would end every affected section on
the day of the deploy and log it as changed, and a question dated before that day would still
get the wrong reading. So a correction is applied where the wrong reading stands:

- Each stored reading is read again from the HTML that was downloaded during its own period,
  never from a later page. If the downloads of that period now read differently from one
  another (a change the old parser did not show), the period is divided where they differ.
- The old reading is kept, marked withdrawn (as for a statute read again, corpus.store); the
  new one takes its period. Raw downloads are not touched.
- The "what changed" log gets a row of kind `reread` with the note given (the release), not
  `changed`.
- Run again, it finds nothing to do.

`page_reading` records which reading the stored sections were made with; an ingest refuses
to store pages read differently until the stored ones have been read again (`require`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

import psycopg

from permitnav.corpus.store import _diff, text_hash

KEY = "page_reading"
FIRST = 1  # the reading every page section had before readings were recorded

# One download of a page: its id, when it was fetched, and its sections as read now
# (unit id -> text); None when its HTML is gone or cannot be read.
Reading = tuple[int, datetime, dict[str, str] | None]


class StaleReading(RuntimeError):
    """The stored page sections were made with another reading than the code's."""


@dataclass
class Report:
    pages: int = 0
    looked_at: int = 0  # stored readings
    corrected: int = 0  # withdrawn, with new readings in their place
    written: int = 0  # readings written
    unchanged: int = 0
    no_source: int = 0  # no readable download from its period
    not_found: int = 0  # its section is not in the new reading of its own download
    # Sections the page still shows that were left as they were, and sections only the new
    # reading finds: the next ingest would log either as a change of the page.
    open_left: list[str] = field(default_factory=list)
    unstored: list[str] = field(default_factory=list)
    units: list[str] = field(default_factory=list)


def page_reading(conn: psycopg.Connection) -> int:
    # In a transaction of its own: a bare read would leave one open on the connection, and
    # every later `with conn.transaction()` of the caller would be a savepoint inside it.
    with conn.transaction():
        row = conn.execute("SELECT value FROM corpus_state WHERE key = %s", (KEY,)).fetchone()
    return int(row[0]) if row else FIRST


def set_page_reading(conn: psycopg.Connection, reading: int) -> None:
    conn.execute(
        "INSERT INTO corpus_state (key, value) VALUES (%s, %s) ON CONFLICT (key)"
        " DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
        (KEY, str(reading)),
    )


def require(conn: psycopg.Connection, reading: int) -> None:
    """Called before pages are ingested. A corpus with no page sections takes the code's
    reading; one made with another reading must be read again first."""
    stored = page_reading(conn)
    if stored == reading:
        return
    with conn.transaction():
        any_page = conn.execute(
            "SELECT 1 FROM unit_version v JOIN unit u ON u.id = v.unit_id"
            " WHERE u.source_type = 'web_page' LIMIT 1"
        ).fetchone()
        if any_page is None:
            set_page_reading(conn, reading)
    if any_page is None:
        return
    raise StaleReading(
        f"stored page sections were read with reading {stored}, the code reads with {reading}:"
        " run `permitnav reread-pages` first"
    )


def reread_page(
    conn: psycopg.Connection,
    url: str,
    readings: list[Reading],
    at: datetime,
    note: str,
    report: Report,
) -> None:
    """Correct the stored readings of one page. `readings`: every recorded download of the
    page, oldest first. The caller holds the transaction."""
    report.pages += 1
    stored = conn.execute(
        """
        SELECT v.id, v.unit_id, v.text, v.text_hash, v.observed_from, v.observed_to
        FROM unit_version v JOIN unit u ON u.id = v.unit_id
        WHERE u.document = %s AND u.source_type = 'web_page'
          AND v.time_basis = 'observed' AND NOT v.withdrawn
        ORDER BY v.observed_from, v.id
        """,
        (url,),
    ).fetchall()
    known = {row[1] for row in stored}
    report.unstored += sorted(
        {u for _, _, sections in readings if sections for u in sections} - known
    )
    for version_id, unit_id, text, stored_hash, seen_from, seen_to in stored:
        if seen_to is not None and seen_to <= seen_from:
            continue  # ended the moment it was stored: it never applied on any day
        report.looked_at += 1
        own = [
            (download_id, fetched_at, sections)
            for download_id, fetched_at, sections in readings
            if sections is not None
            and seen_from <= fetched_at
            and (seen_to is None or fetched_at < seen_to)
        ]
        if not own:
            report.no_source += 1
            if seen_to is None:
                report.open_left.append(unit_id)
            continue
        if any(unit_id not in sections for _, _, sections in own):
            report.not_found += 1  # left as it is: an ordinary ingest decides what became of it
            if seen_to is None:
                report.open_left.append(unit_id)
            continue
        runs: list[tuple[int, datetime, str]] = []  # (download, seen from, text)
        for download_id, fetched_at, sections in own:
            if not runs or runs[-1][2] != sections[unit_id]:
                runs.append((download_id, fetched_at, sections[unit_id]))
        if len(runs) == 1 and text_hash(runs[0][2]) == stored_hash:
            report.unchanged += 1
            continue
        conn.execute(
            "UPDATE unit_version SET withdrawn = true, observed_to = COALESCE(observed_to, %s)"
            " WHERE id = %s",
            (at, version_id),
        )
        report.corrected += 1
        report.units.append(unit_id)
        for index, (download_id, fetched_at, new_text) in enumerate(runs):
            row = conn.execute(
                """
                INSERT INTO unit_version (unit_id, text, text_hash, time_basis, observed_from,
                  observed_to, download_id)
                VALUES (%s, %s, %s, 'observed', %s, %s, %s) RETURNING id
                """,
                (
                    unit_id,
                    new_text,
                    text_hash(new_text),
                    seen_from if index == 0 else fetched_at,  # the period stays the period
                    runs[index + 1][1] if index + 1 < len(runs) else seen_to,
                    download_id,
                ),
            ).fetchone()
            assert row is not None
            conn.execute(
                "INSERT INTO change_log (observed_at, download_id, unit_id, kind,"
                " old_version_id, new_version_id, diff) VALUES (%s, %s, %s, 'reread', %s, %s, %s)",
                (at, download_id, unit_id, version_id, row[0], f"{note}\n{_diff(text, new_text)}"),
            )
            report.written += 1
