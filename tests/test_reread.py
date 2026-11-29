"""Stored web pages read again after a parser correction (permitnav.corpus.reread): the
correction takes the old reading's place for its own period, from its own downloads, and is
never recorded as a change of the page."""

from __future__ import annotations

from datetime import UTC, date, datetime

import psycopg
import pytest

from permitnav.corpus import reread
from permitnav.corpus.indexing import build_chunks, embed_chunks
from permitnav.corpus.store import ingest_page, versions_on
from permitnav.parsing.types import ParsedUnit
from permitnav.parsing.webpage import Page
from permitnav.retrieval.retriever import Retriever
from tests.test_retriever import FAKE
from tests.test_webpage import SV, raw_page

pytestmark = pytest.mark.db

UNIT = "web:sv/du-vill-ansoka/arbeta/anstalld-eller-egen-foretagare/anstalld#vantetid"
OTHER = "web:sv/du-vill-ansoka/arbeta/anstalld-eller-egen-foretagare/anstalld#avgift"
AT = datetime(2026, 11, 29, 12, tzinfo=UTC)
NOTE = "parser correction: page reading 2, release test"
# What the old parser made of the page, and what the page says.
OLD = "Kompletta ansökningar\nväntetid 2 månader\nIcke kompletta ansökningar"
NEW = "Kompletta ansökningar\nväntetid 1 månader\nIcke kompletta ansökningar\nväntetid 2 månader"
OLD_LATER = OLD.replace("2 månader", "3 månader")  # the page itself changed
NEW_LATER = NEW.replace("väntetid 2 månader", "väntetid 3 månader")
FEE = "Avgiften är 2 200 kronor."


def page(**sections: str) -> Page:
    units = [
        ParsedUnit(
            unit_id=unit_id,
            source_type="web_page",
            authority="web_page",
            language="sv",
            document=SV,
            heading="Sida",
            url=SV,
            text=text,
            time_basis="observed",
        )
        for unit_id, text in sections.items()
    ]
    return Page(url=SV, language="sv", title="Sida", units=units)


def fetched(conn: psycopg.Connection, day: int, waiting: str) -> tuple[int, datetime]:
    """One download of the page as the OLD parser read it. Each day's HTML differs (as the
    real page's does: it carries a nonce), so no two downloads share a content hash."""
    raw = raw_page(f"<html>{day}</html>", day)
    report = ingest_page(conn, raw, page(**{UNIT: waiting, OTHER: FEE}))
    return report.download_id, raw.fetched_at


def run(conn: psycopg.Connection, readings: list[reread.Reading]) -> reread.Report:
    report = reread.Report()
    with conn.transaction():
        reread.reread_page(conn, SV, readings, AT, NOTE, report)
    return report


def stored(conn: psycopg.Connection, unit: str = UNIT) -> list[tuple]:
    return conn.execute(
        "SELECT text, (observed_from AT TIME ZONE 'UTC')::date, (observed_to AT TIME ZONE"
        " 'UTC')::date, withdrawn FROM unit_version WHERE unit_id = %s ORDER BY id",
        (unit,),
    ).fetchall()


def log(conn: psycopg.Connection) -> list[tuple]:
    return conn.execute("SELECT kind, count(*) FROM change_log GROUP BY kind ORDER BY 1").fetchall()


def as_read_now(*downloads: tuple[tuple[int, datetime], str | None]) -> list[reread.Reading]:
    return [
        (download_id, at, None if waiting is None else {UNIT: waiting, OTHER: FEE})
        for (download_id, at), waiting in downloads
    ]


def test_a_correction_takes_the_old_readings_period_and_a_real_change_stays_a_change(
    conn: psycopg.Connection,
) -> None:
    d20, d22 = fetched(conn, 20, OLD), fetched(conn, 22, OLD)
    d25 = fetched(conn, 25, OLD_LATER)  # the page changed on the 25th
    assert log(conn) == [("added", 2), ("changed", 1)]

    report = run(conn, as_read_now((d20, NEW), (d22, NEW), (d25, NEW_LATER)))

    assert (report.corrected, report.written, report.unchanged) == (2, 2, 1)  # the fee: as it was
    assert stored(conn) == [
        (OLD, date(2026, 11, 20), date(2026, 11, 25), True),  # kept as evidence, withdrawn
        (OLD_LATER, date(2026, 11, 25), date(2026, 11, 29), True),
        (NEW, date(2026, 11, 20), date(2026, 11, 25), False),  # the same period, read right
        (NEW_LATER, date(2026, 11, 25), None, False),
    ]
    # The page's own change is still the only "changed"; the corrections are their own kind.
    assert log(conn) == [("added", 2), ("changed", 1), ("reread", 2)]
    ((note, at),) = conn.execute(
        "SELECT diff, observed_at FROM change_log WHERE kind = 'reread' ORDER BY id LIMIT 1"
    ).fetchall()
    assert note.startswith(NOTE) and "+väntetid 1 månader" in note and at == AT
    # A question dated in either period gets that period's page, read correctly.
    assert [v["text"] for v in versions_on(conn, UNIT, date(2026, 11, 21))] == [NEW]
    assert [v["text"] for v in versions_on(conn, UNIT, date(2026, 11, 26))] == [NEW_LATER]
    assert versions_on(conn, UNIT, date(2026, 11, 19)) == []
    assert [v["text"] for v in versions_on(conn, OTHER, date(2026, 11, 21))] == [FEE]


def test_a_change_the_old_parser_hid_divides_the_period_where_the_downloads_differ(
    conn: psycopg.Connection,
) -> None:
    # The old parser dropped the last figure, so a page whose last figure changed on the
    # 22nd looked the same on both days. Each day keeps what was on the page that day.
    d20, d22 = fetched(conn, 20, OLD), fetched(conn, 22, OLD)
    report = run(conn, as_read_now((d20, NEW), (d22, NEW_LATER)))
    assert (report.corrected, report.written) == (1, 2)
    assert stored(conn)[1:] == [
        (NEW, date(2026, 11, 20), date(2026, 11, 22), False),
        (NEW_LATER, date(2026, 11, 22), None, False),
    ]
    assert [v["text"] for v in versions_on(conn, UNIT, date(2026, 11, 21))] == [NEW]
    assert [v["text"] for v in versions_on(conn, UNIT, date(2026, 11, 23))] == [NEW_LATER]


def test_run_again_it_changes_nothing(conn: psycopg.Connection) -> None:
    d20, d22 = fetched(conn, 20, OLD), fetched(conn, 22, OLD)
    readings = as_read_now((d20, NEW), (d22, NEW))
    run(conn, readings)
    versions, entries = stored(conn), log(conn)
    again = run(conn, readings)
    assert (again.corrected, again.written, again.unchanged) == (0, 0, 2)
    assert stored(conn) == versions and log(conn) == entries


def test_the_next_ordinary_ingest_sees_no_change(conn: psycopg.Connection) -> None:
    d20 = fetched(conn, 20, OLD)
    run(conn, as_read_now((d20, NEW)))
    report = ingest_page(conn, raw_page("<html>30</html>", 30), page(**{UNIT: NEW, OTHER: FEE}))
    assert (report.new_versions, report.closed_versions, report.unchanged_versions) == (0, 0, 2)
    assert ("changed", 1) not in log(conn) and len(stored(conn)) == 2


def test_a_reading_without_its_own_html_is_left_or_read_from_its_own_period(
    conn: psycopg.Connection,
) -> None:
    d20, d22 = fetched(conn, 20, OLD), fetched(conn, 22, OLD)
    d25 = fetched(conn, 25, OLD_LATER)
    # Nothing readable from the first reading's period: it stays, and is never given the
    # text of the later page.
    report = run(conn, as_read_now((d20, None), (d22, None), (d25, NEW_LATER)))
    assert (report.no_source, report.corrected) == (1, 1)
    assert [v["text"] for v in versions_on(conn, UNIT, date(2026, 11, 21))] == [OLD]
    assert [v["text"] for v in versions_on(conn, UNIT, date(2026, 11, 26))] == [NEW_LATER]
    # The first download's file is gone, a later one of the same period is there: the
    # period is read from that one.
    report = run(conn, as_read_now((d20, None), (d22, NEW), (d25, NEW_LATER)))
    assert (report.no_source, report.corrected) == (0, 1)
    assert [v["text"] for v in versions_on(conn, UNIT, date(2026, 11, 21))] == [NEW]


def test_a_section_the_new_reading_does_not_find_is_left_alone(conn: psycopg.Connection) -> None:
    d20 = fetched(conn, 20, OLD)
    report = run(conn, [(d20[0], d20[1], {OTHER: FEE})])
    assert (report.not_found, report.corrected) == (1, 0)
    assert stored(conn) == [(OLD, date(2026, 11, 20), None, False)]


def test_a_failed_run_leaves_everything_as_it_was_and_can_be_run_again(
    conn: psycopg.Connection,
) -> None:
    d20 = fetched(conn, 20, OLD)
    build_chunks(conn, "structure")
    embed_chunks(conn, FAKE)
    before = (stored(conn), log(conn), reread.page_reading(conn), chunk_texts(conn))

    class Broken(Exception):
        pass

    def all_of_it(fail: bool) -> None:  # as the command does it: one transaction
        with conn.transaction():
            reread.reread_page(conn, SV, as_read_now((d20, NEW)), AT, NOTE, reread.Report())
            build_chunks(conn, "structure")
            if fail:
                raise Broken  # the embedder dies after the new chunks were written
            embed_chunks(conn, FAKE)
            reread.set_page_reading(conn, 2)

    with pytest.raises(Broken):
        all_of_it(fail=True)
    assert (stored(conn), log(conn), reread.page_reading(conn), chunk_texts(conn)) == before
    hits = Retriever(conn, FAKE).search("väntetid månader", as_of=date(2026, 11, 21))
    assert [h.text.splitlines()[-1] for h in hits if h.unit_id == UNIT] == [OLD.splitlines()[-1]]

    all_of_it(fail=False)
    assert reread.page_reading(conn) == 2
    assert [v["text"] for v in versions_on(conn, UNIT, date(2026, 11, 21))] == [NEW]


def chunk_texts(conn: psycopg.Connection) -> list[tuple]:
    return conn.execute(
        "SELECT c.text, (SELECT count(*) FROM chunk_embedding_bge_m3 e WHERE e.chunk_id = c.id)"
        " FROM chunk c ORDER BY c.id"
    ).fetchall()


def test_search_finds_the_corrected_reading_once_and_never_the_withdrawn_one(
    conn: psycopg.Connection,
) -> None:
    d20, d22 = fetched(conn, 20, OLD), fetched(conn, 22, OLD)
    d25 = fetched(conn, 25, OLD_LATER)
    build_chunks(conn, "structure")
    embed_chunks(conn, FAKE)
    with conn.transaction():
        readings = as_read_now((d20, NEW), (d22, NEW), (d25, NEW_LATER))
        reread.reread_page(conn, SV, readings, AT, NOTE, reread.Report())
        build_chunks(conn, "structure")
        embed_chunks(conn, FAKE)
    retriever = Retriever(conn, FAKE)
    for day, text in ((21, NEW), (26, NEW_LATER), (30, NEW_LATER)):
        hits = retriever.search("väntetid månader kompletta", as_of=date(2026, 11, day))
        found = [h for h in hits if h.unit_id == UNIT]
        assert len(found) == 1 and found[0].text.endswith(text), day
    # Nothing left without a vector, and the withdrawn readings still have theirs (evidence).
    assert all(vectors == 1 for _, vectors in chunk_texts(conn))


def test_pages_are_not_ingested_over_sections_read_another_way(conn: psycopg.Connection) -> None:
    reread.require(conn, 2)  # no page stored yet: the corpus takes the code's reading
    assert reread.page_reading(conn) == 2
    fetched(conn, 20, OLD)
    reread.require(conn, 2)
    with pytest.raises(reread.StaleReading, match="reread-pages"):
        reread.require(conn, 3)
    assert reread.page_reading(conn) == 2


def test_a_download_is_found_where_it_was_stored_or_under_the_raw_folder(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from permitnav.cli import _stored_file

    file = tmp_path / "raw" / "migrationsverket" / "sida" / "20261120T080000Z.html"
    file.parent.mkdir(parents=True)
    file.write_text("<html></html>")
    monkeypatch.setenv("RAW_DIR", str(tmp_path / "raw"))
    assert _stored_file(str(file)) == file
    # The path of the machine that fetched it, on another machine.
    assert _stored_file("/app/data/raw/migrationsverket/sida/20261120T080000Z.html") == file
    assert _stored_file("/app/data/raw/migrationsverket/sida/gone.html") is None
    assert _stored_file("") is None


def test_what_could_not_be_read_again_is_named(conn: psycopg.Connection) -> None:
    d20 = fetched(conn, 20, OLD)
    report = run(conn, as_read_now((d20, None)))  # its HTML is gone
    assert sorted(report.open_left) == sorted([UNIT, OTHER]) and report.corrected == 0
    new_only = "web:sv/du-vill-ansoka/arbeta/anstalld-eller-egen-foretagare/anstalld#ny"
    report = run(conn, [(d20[0], d20[1], {UNIT: NEW, OTHER: FEE, new_only: "x"})])
    assert report.unstored == [new_only] and report.open_left == []


def test_reading_the_number_leaves_no_transaction_open(fresh_database_url: str) -> None:
    # A read left open would turn every later transaction of an ingest into a savepoint,
    # and one late failure would undo the whole night.
    idle = psycopg.pq.TransactionStatus.IDLE
    with psycopg.connect(fresh_database_url) as own:
        reread.require(own, 2)  # no pages: takes the reading
        assert own.info.transaction_status == idle
        fetched(own, 20, OLD)
        assert reread.page_reading(own) == 2 and own.info.transaction_status == idle
        with pytest.raises(reread.StaleReading):
            reread.require(own, 99)
        assert own.info.transaction_status == idle
    with psycopg.connect(fresh_database_url) as other:  # and what it stored was committed
        assert reread.page_reading(other) == 2
        assert stored(other) == [(OLD, date(2026, 11, 20), None, False)]


def test_a_golden_item_on_a_corrected_page_section_is_flagged(conn: psycopg.Connection) -> None:
    from permitnav.corpus.drift import golden_drift
    from permitnav.evals.golden import GoldenItem

    d20 = fetched(conn, 20, OLD)
    item = GoldenItem(
        id="x-1-sv", question="?", original_language="sv", translation_of=None, type="lookup",
        as_of=date(2026, 11, 21), expected=((UNIT,),), review="checked", authority="agency",
    )  # fmt: skip
    assert golden_drift(conn, [item], date(2026, 11, 30)) == []
    run(conn, as_read_now((d20, NEW)))
    (found,) = golden_drift(conn, [item], date(2026, 11, 30))
    assert (found.unit, found.kind) == (UNIT, "corrected")
