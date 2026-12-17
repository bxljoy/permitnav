"""A ruling shown with the wording it applied, when that wording is no longer in force: a
citizenship ruling on "12 §" decided under the waiver (12 § until 2026-06-06), not under the
rule on children that 12 § holds today."""

from __future__ import annotations

from datetime import UTC, date, datetime

import psycopg
import pytest

from permitnav.answering.context import build_context
from permitnav.retrieval.retriever import Hit

AS_OF = date(2026, 12, 17)
WAIVER = "Om kraven i 11 § inte är uppfyllda får sökanden ändå naturaliseras om …"
CHILDREN = "Ett utländskt barn kan efter ansökan beviljas svenskt medborgarskap."
PASSAGE = "Migrationsöverdomstolen finner att det finns särskilda skäl enligt 12 § att …"


def _unit(conn, unit_id: str, authority: str, heading: str) -> None:
    conn.execute(
        "INSERT INTO unit (id, source_type, authority, language, document, heading, url)"
        " VALUES (%s, %s, %s, 'sv', %s, %s, 'u')",
        (unit_id, "ruling" if authority == "ruling" else "statute", authority,
         unit_id.split("/")[0], heading),
    )  # fmt: skip


def _version(conn, unit_id: str, text: str, start, end, download: int) -> int:
    row = conn.execute(
        "INSERT INTO unit_version (unit_id, text, text_hash, time_basis, valid_from, valid_to,"
        " observed_from, download_id) VALUES (%s, %s, md5(%s), 'valid', %s, %s, now(), %s)"
        " RETURNING id",
        (unit_id, text, text, start, end, download),
    ).fetchone()
    assert row is not None
    return row[0]


@pytest.fixture
def corpus(conn: psycopg.Connection) -> tuple[psycopg.Connection, dict[str, int]]:
    download = conn.execute(
        "INSERT INTO download (source, url, fetched_at, content_hash, storage_path, http_status)"
        " VALUES ('x', 'u', now(), 'h', 'p', 200) RETURNING id"
    ).fetchone()
    assert download is not None
    _unit(conn, "sfs:2001:82/12§", "law", "12 §")
    _unit(conn, "mig:2015:7", "ruling", "MIG 2015:7")
    waiver = _version(
        conn, "sfs:2001:82/12§", WAIVER, date(2001, 7, 1), date(2026, 6, 6), download[0]
    )
    children = _version(conn, "sfs:2001:82/12§", CHILDREN, date(2026, 6, 6), None, download[0])
    ruling = _version(conn, "mig:2015:7", PASSAGE, date(2015, 3, 4), None, download[0])
    conn.execute(
        "INSERT INTO unit_link (from_unit_id, to_version_id, kind)"
        " VALUES ('mig:2015:7', %s, 'cites')",
        (waiver,),
    )
    return conn, {"waiver": waiver, "children": children, "ruling": ruling}


def hit(version_id: int, text: str = PASSAGE) -> Hit:
    return Hit("mig:2015:7", version_id, 1, text, 0.8, "ruling", "MIG 2015:7", "u",
               date(2015, 3, 4), None, datetime(2026, 12, 1, tzinfo=UTC), "h")  # fmt: skip


@pytest.mark.db
def test_a_ruling_comes_with_the_wording_it_applied_marked_as_no_longer_in_force(corpus) -> None:
    conn, ids = corpus
    context = build_context(conn, [hit(ids["ruling"])], AS_OF, ruling_notes=True)
    roles = [(s.role, s.version_id) for s in context.sources]
    assert roles == [("retrieved", ids["ruling"]), ("applied_wording", ids["waiver"])]
    applied = context.sources[1]
    assert applied.text == WAIVER
    assert "no longer in force" in applied.heading
    assert applied.dates == (
        "the wording MIG 2015:7 applied: in force from 2001-07-01 until 2026-06-06,"
        " not in force on 2026-12-17"
    )
    assert CHILDREN not in context.render()  # today's 12 § is another rule: not brought in


@pytest.mark.db
def test_nothing_is_added_while_the_wording_still_applies_or_the_setting_is_off(corpus) -> None:
    conn, ids = corpus
    before_the_change = build_context(conn, [hit(ids["ruling"])], date(2026, 6, 5), True)
    assert [s.role for s in before_the_change.sources] == ["retrieved"]
    off = build_context(conn, [hit(ids["ruling"])], AS_OF)
    assert [s.role for s in off.sources] == ["retrieved"]


@pytest.mark.db
def test_a_passage_that_does_not_name_the_section_brings_nothing(corpus) -> None:
    conn, ids = corpus
    elsewhere = "Domstolen prövar frågan om identitet."
    conn.execute("UPDATE unit_version SET text = %s WHERE id = %s", (elsewhere, ids["ruling"]))
    other = hit(ids["ruling"], elsewhere)
    context = build_context(conn, [other], AS_OF, ruling_notes=True)
    assert [s.role for s in context.sources] == ["retrieved"]


@pytest.mark.db
def test_sections_named_in_a_list_come_in_the_order_named_and_others_acts_do_not_count(
    corpus,
) -> None:
    conn, ids = corpus
    download = conn.execute("SELECT download_id FROM unit_version LIMIT 1").fetchone()
    assert download is not None
    _unit(conn, "sfs:2001:82/11§", "law", "11 §")
    eleven = _version(conn, "sfs:2001:82/11§", "Krav 2006.", date(2006, 3, 31), date(2026, 6, 6),
                      download[0])  # fmt: skip
    _unit(conn, "sfs:2001:82/13§", "law", "13 §")
    unknown_start = _version(conn, "sfs:2001:82/13§", "Barn.", None, date(2026, 6, 6), download[0])
    for version in (eleven, unknown_start):
        conn.execute(
            "INSERT INTO unit_link (from_unit_id, to_version_id, kind)"
            " VALUES ('mig:2015:7', %s, 'cites')",
            (version,),
        )
    listed = "villkoren i 12 och 11 §§ lagen om svenskt medborgarskap och 13 §"
    conn.execute("UPDATE unit_version SET text = %s WHERE id = %s", (listed, ids["ruling"]))
    context = build_context(conn, [hit(ids["ruling"], listed)], AS_OF, ruling_notes=True)
    applied = [s.version_id for s in context.sources if s.role == "applied_wording"]
    assert applied == [ids["waiver"], eleven]  # as named; 13 §'s start not known: left out
    other_act = "enligt 12 § förvaltningslagen"
    conn.execute("UPDATE unit_version SET text = %s WHERE id = %s", (other_act, ids["ruling"]))
    context = build_context(conn, [hit(ids["ruling"], other_act)], AS_OF, ruling_notes=True)
    assert [s.role for s in context.sources] == ["retrieved"]
