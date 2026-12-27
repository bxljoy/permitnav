"""Migrationsverket's legal position papers (phase 4, slice 5): the saved Lifos result pages,
the review file, the PDF parser and versioned storage."""

from __future__ import annotations

from datetime import UTC, date, datetime

import psycopg
import pytest

from permitnav.parsing.lifos import LifosHit, classify, curate, merge_review, parse_results
from permitnav.parsing.position_paper import parse_paper, section_start, units

# --- saved search results ---------------------------------------------------------------


def hit_html(doc_id: int, title: str, day: str) -> str:
    return (
        '<span class="hitsResults hitsResultHeader" id="h"><a \n\t\t   title="'
        + title
        + f'" href="https://lifos.migrationsverket.se/dokument?documentSummaryId={doc_id}"'
        ' tabindex="1">x</a></span><div id="hitsMetaData"><span>K&auml;lla: Migrationsverket'
        f"</span><span>Upphovsdatum: {day}</span><span>Dokumentnr: {doc_id}</span></div>"
    )


RESULTS = "".join(
    [
        hit_html(50159, "Rättsligt ställningstagande. Särskilda krav för att beviljas permanent"
                 " uppehållstillstånd - RS/084/2021 (version 8.0)", "2026-07-12"),
        hit_html(47120, "Rättsligt ställningstagande. Särskilda krav för att beviljas permanent"
                 " uppehållstillstånd - RS/084/2021 (Version 6.0)", "2023-12-22"),
        hit_html(45348, "Rättsligt ställningstagande. Brottsutvisade bevispersoner m.m."
                 " - RS/025/2021", "2021-03-12"),
        hit_html(50346, "Rättsligt ställningstagande. Sökningar i misstanke- och"
                 " belastningsregister (version 3.0)", "2026-10-01"),
    ]
)  # fmt: skip


def test_saved_result_pages_give_each_documents_rs_number_version_and_date() -> None:
    hits = parse_results(RESULTS)
    assert [(h.document_id, h.rs, h.version, h.date) for h in hits] == [
        (50159, "RS/084/2021", "8.0", date(2026, 7, 12)),
        (47120, "RS/084/2021", "6.0", date(2023, 12, 22)),
        (45348, "RS/025/2021", None, date(2021, 3, 12)),  # the first version has no suffix
        (50346, None, "3.0", date(2026, 10, 1)),  # no RS number in the title
    ]
    assert hits[0].url.endswith("documentSummaryId=50159")


def test_papers_are_deduplicated_by_rs_number_keeping_the_latest_version() -> None:
    papers = {p.key: p for p in curate(parse_results(RESULTS))}
    paper = papers["RS/084/2021"]
    assert paper.latest.version == "8.0"
    assert [h.version for h in paper.superseded] == ["6.0"]
    assert paper.suggestion == "include" and "permanent residence" in paper.topics
    assert papers["RS/025/2021"].suggestion == "exclude"  # expelled for crime
    # no RS number in the title: keyed by the title without its version
    assert "Rättsligt ställningstagande. Sökningar i misstanke- och belastningsregister" in papers


def test_relevance_sends_unclear_titles_to_a_person() -> None:
    assert classify("Förlängning av uppehållstillstånd på grund av anknytning")[1] == "include"
    assert classify("Dublinförordningens återtagandeförfarande")[1] == "exclude"
    assert classify("Uppehållstillstånd för besök")[1] == "review"  # neither list
    # both lists: a person decides
    assert classify("Permanent uppehållstillstånd enligt gymnasielagen")[1] == "review"


def test_the_review_file_keeps_decisions_and_follows_new_versions() -> None:
    papers = curate(parse_results(RESULTS))
    first = merge_review(papers, [])
    row = next(r for r in first if r["key"] == "RS/084/2021")
    assert row["decision"] == "include" and row["superseded"] == "47120"
    row["decision"] = "exclude"  # a person changed their mind
    newer = LifosHit(51000, row["title"].replace("8.0", "9.0"), "RS/084/2021", "9.0",
                     date(2026, 12, 1), "Migrationsverket")  # fmt: skip
    again = merge_review(curate([newer]), first)
    row = next(r for r in again if r["key"] == "RS/084/2021")
    assert (row["decision"], row["version"], row["document_id"]) == ("exclude", "9.0", "51000")
    assert row["superseded"] == "50159;47120"  # incremental upgrade preserves prior history
    assert any(r["key"] == "RS/025/2021" for r in again)  # papers not in new results stay


def test_a_revision_that_adds_a_missing_rs_number_matches_its_title_row() -> None:
    """RS/003/2025 v3.0 (doc 50346) omitted the RS number from its title; v4.0 added it."""
    papers = curate(parse_results(RESULTS))
    first = merge_review(papers, [])
    old = next(r for r in first if r["document_id"] == "50346")
    assert old["rs"] == "" and old["decision"] == "exclude"
    v4 = LifosHit(
        50461,
        "Rättsligt ställningstagande. Sökningar i misstanke- och belastningsregister"
        " (version 4.0) - RS/003/2025",
        "RS/003/2025",
        "4.0",
        date(2026, 12, 14),
        "Migrationsverket",
    )
    merged = merge_review(curate([v4]), first)
    assert len(merged) == len(first)  # upgraded in place, not duplicated
    updated = next(r for r in merged if r["key"] == "RS/003/2025")
    assert (updated["decision"], updated["rs"], updated["version"], updated["document_id"]) == (
        "exclude",
        "RS/003/2025",
        "4.0",
        "50461",
    )
    assert updated["superseded"] == "50346"

    # Re-importing saved search results that still hold the older title-only v3.0 hit (50346)
    # matches the upgraded RS/003/2025 row instead of recreating a duplicate title-only row.
    reimported = merge_review(curate(parse_results(RESULTS)), merged)
    assert len(reimported) == len(merged)
    assert not [r for r in reimported if r["document_id"] == "50346"]
    still_v4 = next(r for r in reimported if r["key"] == "RS/003/2025")
    assert (still_v4["document_id"], still_v4["superseded"]) == ("50461", "50346")

    # Importing both v4 (with RS) and v3 (without RS) in a single batch also merges them.
    single_batch = {r["key"]: r for r in merge_review(curate([*parse_results(RESULTS), v4]), [])}
    assert "RS/003/2025" in single_batch
    assert "Rättsligt ställningstagande. Sökningar i misstanke- och belastningsregister" not in (
        single_batch
    )
    assert single_batch["RS/003/2025"]["superseded"] == "50346"


def test_an_older_hit_with_an_rs_number_backfills_rs_on_a_newer_title_only_row(tmp_path) -> None:
    """When a newer title-only row (even one decided `include`) meets an older version that
    carries the RS number, the newer document stays current while `rs` and `key` are updated so
    `in_scope()` includes it in the corpus."""
    import csv

    from permitnav.parsing.lifos import COLUMNS
    from permitnav.sources.lifos import in_scope

    initial = merge_review(curate(parse_results(RESULTS)), [])
    for r in initial:
        if r["document_id"] == "50346":
            r["decision"] = "include"  # newer v3.0 (50346), title omitted RS number
    older_v2 = LifosHit(
        49000,
        "Rättsligt ställningstagande. Sökningar i misstanke- och belastningsregister"
        " (version 2.0) - RS/003/2025",
        "RS/003/2025",
        "2.0",
        date(2025, 3, 1),
        "Migrationsverket",
    )
    merged = merge_review(curate([older_v2]), initial)
    row = next(r for r in merged if r["document_id"] == "50346")
    assert (row["key"], row["rs"], row["version"], row["superseded"]) == (
        "RS/003/2025",
        "RS/003/2025",
        "3.0",
        "49000",
    )
    csv_path = tmp_path / "papers.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(merged)
    scope = in_scope(csv_path)
    assert scope["RS/003/2025"].document_id == 50346 and scope["RS/003/2025"].version == "3.0"


def test_ambiguous_titles_never_steal_an_exact_rs_match_or_override_an_exclusion(tmp_path) -> None:
    """When two RS numbers and a newer title-only hit share a normalized title, the title-only
    hit must not claim an existing excluded RS row ahead of its incoming exact RS match."""
    import csv

    from permitnav.parsing.lifos import COLUMNS
    from permitnav.sources.lifos import in_scope

    shared = "Rättsligt ställningstagande. Förlängning av uppehållstillstånd på grund av anknytning"
    existing = merge_review(
        curate([LifosHit(40001, f"{shared} - RS/010/2025 (version 1.0)", "RS/010/2025", "1.0",
                         date(2025, 1, 10), "Migrationsverket")]),
        [],
    )  # fmt: skip
    existing[0]["decision"] = (
        "exclude"  # manual exclusion of an otherwise `include`-suggested title
    )

    incoming = curate([
        LifosHit(50003, f"{shared} (version 3.0)", None, "3.0",
                 date(2026, 12, 15), "Migrationsverket"),
        LifosHit(50002, f"{shared} - RS/020/2026 (version 1.0)", "RS/020/2026", "1.0",
                 date(2026, 12, 1), "Migrationsverket"),
        LifosHit(50001, f"{shared} - RS/010/2025 (version 2.0)", "RS/010/2025", "2.0",
                 date(2026, 11, 1), "Migrationsverket"),
    ])  # fmt: skip
    merged = merge_review(incoming, existing)
    rs_010 = [r for r in merged if r["rs"] == "RS/010/2025"]
    assert len(rs_010) == 1  # never duplicated
    assert (rs_010[0]["decision"], rs_010[0]["version"], rs_010[0]["document_id"]) == (
        "exclude",
        "2.0",
        "50001",
    )
    csv_path = tmp_path / "papers.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(merged)
    assert "RS/010/2025" not in in_scope(csv_path)


def test_curate_does_not_assign_unnumbered_hit_to_new_rs_when_existing_has_competing_rs(
    tmp_path,
) -> None:
    """With an excluded RS/010/2025 already in `existing`, importing RS/020/2026 alongside a
    newer unnumbered revision of RS/010/2025 with the same title must not attach the unnumbered
    document (50003) to RS/020/2026."""
    import csv

    from permitnav.parsing.lifos import COLUMNS
    from permitnav.sources.lifos import in_scope

    shared = "Rättsligt ställningstagande. Förlängning av uppehållstillstånd på grund av anknytning"
    existing = merge_review(
        curate([LifosHit(40001, f"{shared} - RS/010/2025 (version 1.0)", "RS/010/2025", "1.0",
                         date(2025, 1, 10), "Migrationsverket")]),
        [],
    )  # fmt: skip
    existing[0]["decision"] = "exclude"

    incoming = curate([
        LifosHit(50003, f"{shared} (version 3.0)", None, "3.0",
                 date(2026, 12, 15), "Migrationsverket"),
        LifosHit(50002, f"{shared} - RS/020/2026 (version 1.0)", "RS/020/2026", "1.0",
                 date(2026, 12, 1), "Migrationsverket"),
    ])  # fmt: skip
    merged = merge_review(incoming, existing)
    by_key = {r["key"]: r for r in merged}
    assert by_key["RS/010/2025"]["decision"] == "exclude"
    assert by_key["RS/020/2026"]["document_id"] == "50002"  # never hijacked by 50003
    assert by_key[shared]["document_id"] == "50003" and by_key[shared]["rs"] == ""

    csv_path = tmp_path / "papers.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(merged)
    scope = in_scope(csv_path)
    assert all(k.document_id != 50003 for k in scope.values())


def test_ambiguous_title_only_exclusion_does_not_suppress_new_paper_notice(
    tmp_path, monkeypatch
) -> None:
    """When a legacy title-only exclusion and an existing RS-numbered paper share a title, a
    newly announced paper with another RS number and the same title must still emit
    NEW POSITION PAPER."""
    import csv

    from permitnav.cli import _fetch_lifos
    from permitnav.parsing.lifos import COLUMNS
    from permitnav.sources import lifos as lifos_source
    from permitnav.sources.lifos import FEED

    shared = "Rättsligt ställningstagande. Kontroller i ärendeprocesser"
    rows = [
        *merge_review(
            curate([
                LifosHit(50159, "Rättsligt ställningstagande. Särskilda krav för att beviljas"
                         " permanent uppehållstillstånd - RS/084/2021 (version 8.0)",
                         "RS/084/2021", "8.0", date(2026, 7, 12), "Migrationsverket"),
                LifosHit(40001, f"{shared} (version 1.0)", None, "1.0",
                         date(2024, 1, 10), "Migrationsverket"),
            ]),
            [],
        ),
        *merge_review(
            curate([
                LifosHit(40002, f"{shared} - RS/010/2025 (version 1.0)", "RS/010/2025", "1.0",
                         date(2025, 5, 1), "Migrationsverket"),
            ]),
            [],
        ),
    ]  # fmt: skip
    for r in rows:
        if r["key"] != "RS/084/2021":
            r["decision"] = "exclude"

    csv_path = tmp_path / "position_papers.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)

    news = "https://lifos.migrationsverket.se/rattsavd-nyhetsarkiv/rs-020-2026.html"
    rss = (
        '<?xml version="1.0" encoding="UTF-8"?><rss><channel>'
        f"<item><title>{shared} - RS/020/2026 (version 1.0)</title><link>{news}</link></item>"
        "</channel></rss>"
    ).encode()
    http = FakeHttp({
        FEED: rss,
        DOC.format(50159): b"documentAttachmentId=8000 Huvuddokument: documentAttachmentId=8000",
        "https://lifos.migrationsverket.se/dokument?documentAttachmentId=8000": b"%PDF-1.4",
    })  # fmt: skip
    monkeypatch.setattr(lifos_source, "REVIEW_FILE", csv_path)
    monkeypatch.setenv("RAW_DIR", str(tmp_path / "raw"))
    printed: list[str] = []
    monkeypatch.setattr("builtins.print", lambda *a, **_: printed.append(" ".join(map(str, a))))
    assert _fetch_lifos(http) == []
    assert any("NEW POSITION PAPER" in line and "RS/020/2026" in line for line in printed)


def test_failed_feed_item_still_counts_toward_title_ambiguity_during_feed_import(tmp_path) -> None:
    """If two feed items share a title with a legacy title-only exclusion and one lookup fails
    (e.g. HTTP 503), `import-lifos-feed` must not transfer the legacy exclusion onto the item
    that succeeded."""
    import argparse
    import csv

    from permitnav.cli import cmd_import_lifos_feed
    from permitnav.parsing.lifos import COLUMNS
    from permitnav.sources.lifos import FEED

    shared = "Rättsligt ställningstagande. Kontroller i ärendeprocesser"
    initial = merge_review(
        curate([LifosHit(40001, f"{shared} (version 1.0)", None, "1.0",
                         date(2024, 1, 10), "Migrationsverket")]),
        [],
    )  # fmt: skip
    initial[0]["decision"] = "exclude"
    csv_path = tmp_path / "position_papers.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(initial)

    news_503 = "https://lifos.migrationsverket.se/rattsavd-nyhetsarkiv/rs-010-2025.html"
    news_ok = "https://lifos.migrationsverket.se/rattsavd-nyhetsarkiv/rs-020-2026.html"
    rss = (
        '<?xml version="1.0" encoding="UTF-8"?><rss><channel>'
        f"<item><title>{shared} - RS/010/2025 (version 1.0)</title><link>{news_503}</link></item>"
        f"<item><title>{shared} - RS/020/2026 (version 1.0)</title><link>{news_ok}</link></item>"
        "</channel></rss>"
    ).encode()
    # news_503 is missing from FakeHttp -> returns 404/failure; news_ok resolves to 50020.
    http = FakeHttp({
        FEED: rss,
        news_ok: b'<a href="/dokument?documentSummaryId=50020">doc</a>',
        DOC.format(50020): (
            f"<b>{shared} - RS/020/2026 (version 1.0)</b>"
            "<div>Upphovsdat: </div><div>2026-12-18</div>"
        ).encode(),
    })  # fmt: skip
    rc = cmd_import_lifos_feed(argparse.Namespace(out=str(csv_path), http=http))
    assert rc == 1
    with csv_path.open(encoding="utf-8", newline="") as f:
        by_key = {r["key"]: r for r in csv.DictReader(f)}
    # Legacy exclusion stayed on its title-only row; RS/020/2026 stayed undecided for review.
    assert by_key[shared]["decision"] == "exclude"
    assert by_key["RS/020/2026"]["decision"] == ""


def test_same_version_title_only_hit_never_replaces_a_numbered_document() -> None:
    """A title-only v1.0 hit (50003) matching an existing numbered v1.0 row (40001) must keep
    numbered document 40001 as current and record 50003 in `superseded`."""
    shared = "Rättsligt ställningstagande. Kontroller i ärendeprocesser"
    existing = merge_review(
        curate([LifosHit(40001, f"{shared} - RS/010/2025 (version 1.0)", "RS/010/2025", "1.0",
                         date(2025, 1, 10), "Migrationsverket")]),
        [],
    )  # fmt: skip
    existing[0]["decision"] = "include"

    title_only_same_ver = curate([
        LifosHit(50003, f"{shared} (version 1.0)", None, "1.0",
                 date(2026, 12, 15), "Migrationsverket"),
    ])  # fmt: skip
    merged = merge_review(title_only_same_ver, existing)
    assert len(merged) == 1
    assert (merged[0]["key"], merged[0]["document_id"], merged[0]["superseded"]) == (
        "RS/010/2025",
        "40001",
        "50003",
    )

    # Same guarantee when both arrive together in one batch.
    both = merge_review(
        curate([
            LifosHit(50003, f"{shared} (version 1.0)", None, "1.0",
                     date(2026, 12, 15), "Migrationsverket"),
            LifosHit(40001, f"{shared} - RS/010/2025 (version 1.0)", "RS/010/2025", "1.0",
                     date(2025, 1, 10), "Migrationsverket"),
        ]),
        [],
    )  # fmt: skip
    assert len(both) == 1
    assert (both[0]["key"], both[0]["document_id"], both[0]["superseded"]) == (
        "RS/010/2025",
        "40001",
        "50003",
    )


def test_failed_feed_lookup_blocks_aliasing_even_when_rss_and_document_titles_differ(
    tmp_path, monkeypatch
) -> None:
    """Two RSS announcements share extra wording (`Skriv rubriken här.`), RS/010/2025 fails
    with HTTP 503, and RS/020/2026's resolved document page omits that extra wording (matching
    a legacy title-only exclusion): RS/020/2026 must still be treated as ambiguous and stay
    undecided so the next refresh announces it."""
    import argparse
    import csv

    from permitnav.cli import _fetch_lifos, cmd_import_lifos_feed
    from permitnav.parsing.lifos import COLUMNS
    from permitnav.sources import lifos as lifos_source
    from permitnav.sources.lifos import FEED

    doc_title = "Rättsligt ställningstagande. Kontroller i ärendeprocesser"
    rss_suffix = "Skriv rubriken här."
    initial = merge_review(
        curate([
            LifosHit(50159, "Rättsligt ställningstagande. Särskilda krav för att beviljas"
                     " permanent uppehållstillstånd - RS/084/2021 (version 8.0)",
                     "RS/084/2021", "8.0", date(2026, 7, 12), "Migrationsverket"),
            LifosHit(40001, f"{doc_title} (version 1.0)", None, "1.0",
                     date(2024, 1, 10), "Migrationsverket"),
        ]),
        [],
    )  # fmt: skip
    for r in initial:
        if r["key"] != "RS/084/2021":
            r["decision"] = "exclude"
    csv_path = tmp_path / "position_papers.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(initial)

    news_503 = "https://lifos.migrationsverket.se/rattsavd-nyhetsarkiv/rs-010-2025.html"
    news_ok = "https://lifos.migrationsverket.se/rattsavd-nyhetsarkiv/rs-020-2026.html"
    rss = (
        '<?xml version="1.0" encoding="UTF-8"?><rss><channel>'
        f"<item><title>{doc_title} - RS/010/2025 (version 1.0){rss_suffix}</title>"
        f"<link>{news_503}</link></item>"
        f"<item><title>{doc_title} - RS/020/2026 (version 1.0){rss_suffix}</title>"
        f"<link>{news_ok}</link></item>"
        "</channel></rss>"
    ).encode()
    http = FakeHttp({
        FEED: rss,
        news_ok: b'<a href="/dokument?documentSummaryId=50020">doc</a>',
        DOC.format(50020): (
            f"<b>{doc_title} - RS/020/2026 (version 1.0)</b>"
            "<div>Upphovsdat: </div><div>2026-12-18</div>"
        ).encode(),
        DOC.format(50159): b"documentAttachmentId=8000 Huvuddokument: documentAttachmentId=8000",
        "https://lifos.migrationsverket.se/dokument?documentAttachmentId=8000": b"%PDF-1.4",
    })  # fmt: skip

    rc = cmd_import_lifos_feed(argparse.Namespace(out=str(csv_path), http=http))
    assert rc == 1
    with csv_path.open(encoding="utf-8", newline="") as f:
        by_key = {r["key"]: r for r in csv.DictReader(f)}
    assert by_key[doc_title]["decision"] == "exclude"
    assert by_key["RS/020/2026"]["decision"] == ""

    monkeypatch.setattr(lifos_source, "REVIEW_FILE", csv_path)
    monkeypatch.setenv("RAW_DIR", str(tmp_path / "raw"))
    printed: list[str] = []
    monkeypatch.setattr("builtins.print", lambda *a, **_: printed.append(" ".join(map(str, a))))
    assert _fetch_lifos(http) == []
    assert any("NEW POSITION PAPER" in line and "RS/020/2026" in line for line in printed)


def test_historical_superseded_titles_participate_in_ambiguity_checks() -> None:
    """When RS/010/2025 used a legacy title in v1 (`paper.superseded`) and changed its title in
    v2 (`paper.latest`), while RS/020/2026 also uses the legacy title, the legacy exclusion
    must not be assigned to RS/020/2026."""
    legacy_title = "Rättsligt ställningstagande. Kontroller i ärendeprocesser"
    renamed_title = "Rättsligt ställningstagande. Kontroller och uppföljning i ärenden"
    existing = merge_review(
        curate([LifosHit(40000, f"{legacy_title} (version 1.0)", None, "1.0",
                         date(2023, 5, 1), "Migrationsverket")]),
        [],
    )  # fmt: skip
    existing[0]["decision"] = "exclude"

    saved_results = curate([
        LifosHit(40001, f"{legacy_title} - RS/010/2025 (version 1.0)", "RS/010/2025", "1.0",
                 date(2024, 1, 10), "Migrationsverket"),
        LifosHit(40002, f"{renamed_title} - RS/010/2025 (version 2.0)", "RS/010/2025", "2.0",
                 date(2026, 6, 1), "Migrationsverket"),
        LifosHit(50020, f"{legacy_title} - RS/020/2026 (version 1.0)", "RS/020/2026", "1.0",
                 date(2026, 12, 1), "Migrationsverket"),
    ])  # fmt: skip
    merged = merge_review(saved_results, existing)
    by_key = {r["key"]: r for r in merged}
    assert by_key[legacy_title]["decision"] == "exclude"
    assert by_key["RS/020/2026"]["decision"] == ""  # review suggestion -> left undecided
    assert by_key["RS/010/2025"]["decision"] == ""


def test_historical_titles_persist_across_separate_imports_and_block_later_exclusion_transfer() -> (
    None
):
    """Import 1 brings RS/010/2025 v1 under `legacy_title`; Import 2 renames RS/010/2025 to
    `renamed_title` in v2; Import 2.5 imports a distinct unnumbered paper titled `legacy_title`
    (which must stay a separate row rather than merging into RS/010/2025 via its former title,
    even at a higher version); after the curator excludes that unnumbered row, Import 3
    introduces RS/020/2026 with `legacy_title`, which must not inherit the exclusion either."""
    legacy_title = "Rättsligt ställningstagande. Kontroller i ärendeprocesser"
    renamed_title = "Rättsligt ställningstagande. Kontroller och uppföljning i ärenden"

    step1 = merge_review(
        curate([LifosHit(40001, f"{legacy_title} - RS/010/2025 (version 1.0)", "RS/010/2025",
                         "1.0", date(2024, 1, 10), "Migrationsverket")]),
        [],
    )  # fmt: skip
    step1[0]["decision"] = "include"
    step2 = merge_review(
        curate([LifosHit(40002, f"{renamed_title} - RS/010/2025 (version 2.0)", "RS/010/2025",
                         "2.0", date(2025, 6, 1), "Migrationsverket")]),
        step1,
    )  # fmt: skip
    assert step2[0]["former_titles"] == legacy_title

    # Importing a distinct unnumbered v3.0 paper with the old title creates its own row
    # instead of merging into RS/010/2025 or replacing RS/010/2025's numbered document.
    with_unnumbered = merge_review(
        curate([LifosHit(40003, f"{legacy_title} (version 3.0)", None, "3.0",
                         date(2026, 2, 1), "Migrationsverket")]),
        step2,
    )  # fmt: skip
    assert len(with_unnumbered) == 2
    by_key_mid = {r["key"]: r for r in with_unnumbered}
    assert by_key_mid["RS/010/2025"]["document_id"] == "40002"
    assert by_key_mid[legacy_title]["document_id"] == "40003"
    by_key_mid[legacy_title]["decision"] = "exclude"

    step3 = merge_review(
        curate([LifosHit(50020, f"{legacy_title} - RS/020/2026 (version 1.0)", "RS/020/2026",
                         "1.0", date(2026, 12, 1), "Migrationsverket")]),
        with_unnumbered,
    )  # fmt: skip
    by_key = {r["key"]: r for r in step3}
    assert by_key[legacy_title]["decision"] == "exclude"
    assert by_key["RS/020/2026"]["decision"] == ""


def test_explicitly_undecided_rs_row_keeps_emitting_new_paper_notice_even_if_rss_title_matches(
    tmp_path, monkeypatch
) -> None:
    """Before AND after import: a brand-new RS/020/2026 with RSS title matching a legacy
    title-only exclusion `rss_only_title` and document title colliding with RS/010/2025
    (`doc_shared_title`) must emit NEW POSITION PAPER before any manual import (prompting the
    first import), leave RS/020/2026 undecided on import, and keep emitting NEW POSITION PAPER
    afterward."""
    import argparse
    import csv

    from permitnav.cli import _fetch_lifos, cmd_import_lifos_feed
    from permitnav.parsing.lifos import COLUMNS
    from permitnav.sources import lifos as lifos_source
    from permitnav.sources.lifos import FEED

    rss_only_title = "Rättsligt ställningstagande. Kontroller i ärendeprocesser extra"
    doc_shared_title = "Rättsligt ställningstagande. Kontroller i ärendeprocesser"
    initial = [
        *merge_review(
            curate([
                LifosHit(50159, "Rättsligt ställningstagande. Särskilda krav för att beviljas"
                         " permanent uppehållstillstånd - RS/084/2021 (version 8.0)",
                         "RS/084/2021", "8.0", date(2026, 7, 12), "Migrationsverket"),
                LifosHit(40000, f"{rss_only_title} (version 1.0)", None, "1.0",
                         date(2023, 5, 1), "Migrationsverket"),
                LifosHit(40001, f"{doc_shared_title} - RS/010/2025 (version 1.0)",
                         "RS/010/2025", "1.0", date(2025, 1, 10), "Migrationsverket"),
            ]),
            [],
        ),
    ]  # fmt: skip
    for r in initial:
        if r["key"] != "RS/084/2021":
            r["decision"] = "exclude"

    csv_path = tmp_path / "position_papers.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(initial)

    news_ok = "https://lifos.migrationsverket.se/rattsavd-nyhetsarkiv/rs-020-2026.html"
    rss = (
        '<?xml version="1.0" encoding="UTF-8"?><rss><channel>'
        f"<item><title>{rss_only_title} - RS/020/2026 (version 1.0)</title>"
        f"<link>{news_ok}</link></item>"
        "</channel></rss>"
    ).encode()
    http = FakeHttp({
        FEED: rss,
        news_ok: b'<a href="/dokument?documentSummaryId=50020">doc</a>',
        DOC.format(50020): (
            f"<b>{doc_shared_title} - RS/020/2026 (version 1.0)</b>"
            "<div>Upphovsdat: </div><div>2026-12-18</div>"
        ).encode(),
        DOC.format(50159): b"documentAttachmentId=8000 Huvuddokument: documentAttachmentId=8000",
        "https://lifos.migrationsverket.se/dokument?documentAttachmentId=8000": b"%PDF-1.4",
    })  # fmt: skip

    monkeypatch.setattr(lifos_source, "REVIEW_FILE", csv_path)
    monkeypatch.setenv("RAW_DIR", str(tmp_path / "raw"))
    printed: list[str] = []
    monkeypatch.setattr("builtins.print", lambda *a, **_: printed.append(" ".join(map(str, a))))

    # Before any manual import: `_fetch_lifos` checks the document page title, sees it differs
    # from `rss_only_title` (and collides with RS/010/2025), and emits NEW POSITION PAPER.
    assert _fetch_lifos(http) == []
    assert any("NEW POSITION PAPER" in line and "RS/020/2026" in line for line in printed)

    # Feed import sees RS/020/2026's document title collides with RS/010/2025 -> leaves undecided.
    assert cmd_import_lifos_feed(argparse.Namespace(out=str(csv_path), http=http)) == 0
    with csv_path.open(encoding="utf-8", newline="") as f:
        by_key = {r["key"]: r for r in csv.DictReader(f)}
    assert by_key["RS/020/2026"]["decision"] == ""

    # Next refresh sees RS/020/2026 is an explicitly undecided row in CSV and still announces it.
    printed.clear()
    assert _fetch_lifos(http) == []
    assert any("NEW POSITION PAPER" in line and "RS/020/2026" in line for line in printed)


def test_newer_version_of_existing_paper_participates_in_refresh_notice_ambiguity_check(
    tmp_path, monkeypatch
) -> None:
    """RS/010/2025 v1 is already in CSV under `old_title`; the feed announces RS/010/2025 v2
    (whose document page renamed to `shared_title`, matching a legacy title-only exclusion) AND
    a brand-new RS/020/2026 v1 (also titled `shared_title`): `_fetch_lifos` must resolve
    RS/010/2025 v2 as well, see the collision, and emit NEW POSITION PAPER for RS/020/2026."""
    import argparse
    import csv

    from permitnav.cli import _fetch_lifos, cmd_import_lifos_feed
    from permitnav.parsing.lifos import COLUMNS
    from permitnav.sources import lifos as lifos_source
    from permitnav.sources.lifos import FEED

    old_title = "Rättsligt ställningstagande. Äldre rubrik om ärenden"
    shared_title = "Rättsligt ställningstagande. Kontroller i ärendeprocesser"
    initial = merge_review(
        curate([
            LifosHit(50159, "Rättsligt ställningstagande. Särskilda krav för att beviljas"
                     " permanent uppehållstillstånd - RS/084/2021 (version 8.0)",
                     "RS/084/2021", "8.0", date(2026, 7, 12), "Migrationsverket"),
            LifosHit(40000, f"{shared_title} (version 1.0)", None, "1.0",
                     date(2023, 5, 1), "Migrationsverket"),
            LifosHit(40001, f"{old_title} - RS/010/2025 (version 1.0)", "RS/010/2025", "1.0",
                     date(2025, 1, 10), "Migrationsverket"),
        ]),
        [],
    )  # fmt: skip
    for r in initial:
        if r["key"] != "RS/084/2021":
            r["decision"] = "exclude"

    csv_path = tmp_path / "position_papers.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(initial)

    news_010_v2 = "https://lifos.migrationsverket.se/rattsavd-nyhetsarkiv/rs-010-2025-v2.html"
    news_020_v1 = "https://lifos.migrationsverket.se/rattsavd-nyhetsarkiv/rs-020-2026-v1.html"
    rss = (
        '<?xml version="1.0" encoding="UTF-8"?><rss><channel>'
        f"<item><title>{old_title} - RS/010/2025 (version 2.0)</title>"
        f"<link>{news_010_v2}</link></item>"
        f"<item><title>{shared_title} - RS/020/2026 (version 1.0)</title>"
        f"<link>{news_020_v1}</link></item>"
        "</channel></rss>"
    ).encode()
    http = FakeHttp({
        FEED: rss,
        news_010_v2: b'<a href="/dokument?documentSummaryId=50010">doc</a>',
        DOC.format(50010): (
            f"<b>{shared_title} - RS/010/2025 (version 2.0)</b>"
            "<div>Upphovsdat: </div><div>2026-12-10</div>"
        ).encode(),
        news_020_v1: b'<a href="/dokument?documentSummaryId=50020">doc</a>',
        DOC.format(50020): (
            f"<b>{shared_title} - RS/020/2026 (version 1.0)</b>"
            "<div>Upphovsdat: </div><div>2026-12-18</div>"
        ).encode(),
        DOC.format(50159): b"documentAttachmentId=8000 Huvuddokument: documentAttachmentId=8000",
        "https://lifos.migrationsverket.se/dokument?documentAttachmentId=8000": b"%PDF-1.4",
    })  # fmt: skip

    monkeypatch.setattr(lifos_source, "REVIEW_FILE", csv_path)
    monkeypatch.setenv("RAW_DIR", str(tmp_path / "raw"))
    printed: list[str] = []
    monkeypatch.setattr("builtins.print", lambda *a, **_: printed.append(" ".join(map(str, a))))
    assert _fetch_lifos(http) == []
    assert any("NEW POSITION PAPER" in line and "RS/020/2026" in line for line in printed)

    assert cmd_import_lifos_feed(argparse.Namespace(out=str(csv_path), http=http)) == 0
    with csv_path.open(encoding="utf-8", newline="") as f:
        by_key = {r["key"]: r for r in csv.DictReader(f)}
    assert by_key["RS/020/2026"]["decision"] == ""


def test_reimporting_known_superseded_document_id_after_rename_does_not_create_duplicate_row() -> (
    None
):
    """Unnumbered doc 40000 (v1, `old_title`) is upgraded to RS/010/2025 v2 (`old_title`) and
    then renamed in v3 (`new_title`, keeping 40000 in `superseded`): re-importing saved results
    with unnumbered doc 40000 must match RS/010/2025 by `document_id` rather than creating a
    duplicate row."""
    old_title = "Rättsligt ställningstagande. Kontroller i ärendeprocesser"
    new_title = "Rättsligt ställningstagande. Kontroller och uppföljning i ärenden"

    v1_unnum = LifosHit(40000, f"{old_title} (version 1.0)", None, "1.0",
                        date(2023, 5, 1), "Migrationsverket")  # fmt: skip
    v2_rs = LifosHit(40001, f"{old_title} - RS/010/2025 (version 2.0)", "RS/010/2025", "2.0",
                     date(2024, 6, 1), "Migrationsverket")  # fmt: skip
    v3_renamed = LifosHit(40002, f"{new_title} - RS/010/2025 (version 3.0)", "RS/010/2025", "3.0",
                          date(2025, 9, 1), "Migrationsverket")  # fmt: skip

    rows = merge_review(curate([v1_unnum]), [])
    rows[0]["decision"] = "exclude"
    rows = merge_review(curate([v2_rs]), rows)
    rows = merge_review(curate([v3_renamed]), rows)
    assert len(rows) == 1 and rows[0]["superseded"] == "40001;40000"

    reimported = merge_review(curate([v1_unnum]), rows)
    assert len(reimported) == 1
    assert (reimported[0]["key"], reimported[0]["document_id"], reimported[0]["superseded"]) == (
        "RS/010/2025",
        "40002",
        "40001;40000",
    )


# --- the paper's PDF ----------------------------------------------------------------------

COVER = """ \nStyrD5 2020-06-02 \nFastställelsebeslut: RA/187/2021 Version 1.0
Gäller från och med: 2021-07-20
Datum för
revidering Version Avsnitt som reviderats Beslutsbeteckning
2026-07-12 8.0 2, 2.1 och 3 RA096/2026
2023-02-03 5.0 1 RA/006/2023
Fakta om rättsliga ställningstaganden
RS/084/2021
RÄTTSLIGT STÄLLNINGSTAGANDE"""
CONTENTS = """2
R Ä T T S L I G T  S T Ä L L N I N G S T A G A N D E  Migrationsverket
Innehållsförteckning
Fakta om rättsliga ställningstaganden ..................... 1
1. Bakgrund och syfte ......................................... 3
2. Allmänna förutsättningar för att beviljas permanent uppehållstillstånd .. 3
2.1 Försörjning ................................................ 4
3. Överklagan ................................................. 5"""
BODY = """3
R Ä T T S L I G T  S T Ä L L N I N G S T A G A N D E
I N S T R U K T I O N
Migrationsverket
1. Bakgrund och syfte
Uppehållstillstånd är ett tillstånd att vistas i Sverige.1 Syftet är att ge vägledning.
2. Allmänna förutsättningar för att
beviljas permanent uppehållstillstånd
Huvudregeln gäller enligt MIG 2018:5 alla utlänningar.2
2.1 Försörjning
Inkomsten ska vara beskattad, se (1999:1229).3
1 Prop. 2020/21:191 s. 62.
2 Se avsnitt 3.
3 5 kap. 3 g § utlänningslagen."""
BODY_2 = """4
Migrationsverket
3. Överklagan
Beslutet kan överklagas:4
4 14 kap. 3 § utlänningslagen."""


def paper_from(*pages: str):
    return parse_paper(list(pages), "RS/084/2021", "Särskilda krav", "8.0")


def test_a_papers_sections_come_without_furniture_contents_or_footnotes() -> None:
    paper = paper_from(COVER, CONTENTS, BODY, BODY_2)
    assert paper.warnings == []
    sections = {number: text for number, _, text in paper.sections}
    assert list(sections) == ["1", "2", "2.1", "3"]
    assert (
        sections["1"]
        == "Uppehållstillstånd är ett tillstånd att vistas i Sverige. Syftet är att ge vägledning."
    )
    assert sections["2"] == "Huvudregeln gäller enligt MIG 2018:5 alla utlänningar."  # 2018:5 kept
    assert sections["2.1"] == "Inkomsten ska vara beskattad, se (1999:1229)."  # mark after ")."
    assert sections["3"] == "Beslutet kan överklagas:"  # "4 14 kap. 3 § …" is a footnote
    assert not any("Prop." in t or "R Ä T T" in t for t in sections.values())


def test_each_section_starts_at_the_last_revision_of_it_or_a_section_above() -> None:
    paper = paper_from(COVER, CONTENTS, BODY, BODY_2)
    assert paper.in_force == date(2021, 7, 20)
    assert section_start(paper, "1") == date(2023, 2, 3)
    assert section_start(paper, "2.1") == date(2026, 7, 12)
    assert section_start(paper, "2.1.4") == date(2026, 7, 12)  # "2" revised: conservative
    assert section_start(paper, "4") == date(2021, 7, 20)  # never revised
    unit = units(paper, "https://lifos/x")[0]
    assert (unit.unit_id, unit.authority) == ("rs:RS/084/2021/1", "position_paper")


def test_a_stale_contents_list_loses_to_the_bodys_own_numbers() -> None:
    contents = CONTENTS.replace("2.1 Försörjning", "2.4 Försörjning")  # not updated
    paper = paper_from(COVER, contents, BODY, BODY_2)
    assert [n for n, _, _ in paper.sections] == ["1", "2", "2.1", "3"]


def test_unnumbered_contents_are_numbered_in_order() -> None:
    contents = "Innehållsförteckning\nSammanfattning ........ 3\nGällande rätt ....... 4"
    body = "3\nSammanfattning\nEn familjemedlem kan få tillstånd.\nGällande rätt\nSe bilaga."
    paper = paper_from(COVER, contents, body)
    assert [(n, t) for n, t, _ in paper.sections] == [
        ("1", "Sammanfattning"),
        ("2", "Gällande rätt"),
    ]


# --- stored, versioned ------------------------------------------------------------------


@pytest.mark.db
def test_a_new_version_replaces_only_the_sections_it_revised(conn: psycopg.Connection) -> None:
    from permitnav.corpus.store import ingest_position_paper
    from permitnav.sources.raw import RawFetch

    def raw(doc: int, day: int) -> RawFetch:
        return RawFetch("lifos", f"https://lifos/dokument?documentAttachmentId={doc}",
                        datetime(2026, 11, day, tzinfo=UTC), b"%PDF", f"h{doc}", 200)  # fmt: skip

    old = paper_from(COVER, CONTENTS, BODY, BODY_2)
    ingest_position_paper(conn, raw(1, 20), units(old, "u1"), "rs:RS/084/2021")
    revised_body = BODY_2.replace("Beslutet kan överklagas:4", "Beslutet kan inte överklagas.4")
    revised_cover = COVER.replace(
        "2026-07-12 8.0 2, 2.1 och 3", "2026-12-01 9.0 3 RA/1/2026\n2026-07-12 8.0 2, 2.1 och 3"
    )
    new = parse_paper(
        [revised_cover, CONTENTS, BODY, revised_body], "RS/084/2021", "Särskilda krav", "9.0"
    )
    report = ingest_position_paper(conn, raw(2, 25), units(new, "u2"), "rs:RS/084/2021")
    assert report.new_versions == 1 and report.unchanged_versions == 3
    rows = conn.execute(
        "SELECT valid_from, valid_to, text FROM unit_version WHERE unit_id = 'rs:RS/084/2021/3'"
        " AND NOT withdrawn ORDER BY valid_from"
    ).fetchall()
    assert rows == [
        (date(2026, 7, 12), date(2026, 12, 1), "Beslutet kan överklagas:"),
        (date(2026, 12, 1), None, "Beslutet kan inte överklagas."),
    ]


# --- review fixes ------------------------------------------------------------------------


def test_the_refresh_fetches_every_source_the_ingest_reads() -> None:
    from permitnav.cli import SOURCES, refresh_steps

    fetched = {args.source for name, _, args in refresh_steps() if name.startswith("fetch")}
    assert fetched == set(SOURCES) and "lifos" in fetched


def test_older_saved_results_never_move_a_row_back_to_an_older_version() -> None:
    papers = curate(parse_results(RESULTS))
    rows = merge_review(papers, [])
    row = next(r for r in rows if r["key"] == "RS/084/2021")
    row.update(version="10.0", document_id="50400")  # the file already names a newer version
    again = next(r for r in merge_review(papers, rows) if r["key"] == "RS/084/2021")
    assert (again["version"], again["document_id"]) == ("10.0", "50400")
    assert "50159" in again["superseded"]


class FakeHttp:
    def __init__(self, pages: dict[str, bytes]) -> None:
        self.pages = pages

    def get(self, url: str):
        from permitnav.sources.http import HttpResponse

        return HttpResponse(200, self.pages[url]) if url in self.pages else HttpResponse(404, b"")


DOC = "https://lifos.migrationsverket.se/dokument?documentSummaryId={}"


def doc_page(title: str, attachment: str = "") -> bytes:
    return f"<h1>Rättsligt ställningstagande. {title}</h1> Huvuddokument: {attachment}".encode()


def test_a_feed_announcement_leads_to_the_document_that_names_its_version() -> None:
    from permitnav.sources.lifos import document_id_of

    news = "https://lifos.migrationsverket.se/rattsavd-nyhetsarkiv/x.html"
    http = FakeHttp({
        news: b'<a href="/dokument?documentSummaryId=111">other</a>'
              b'<a href="/dokument?documentSummaryId=222">this</a>',
        DOC.format(111): doc_page("Något annat - RS/001/2020 (version 2.0)"),
        DOC.format(222): doc_page("Särskilda krav - RS/084/2021 (version 9.0)"),
    })  # fmt: skip
    assert document_id_of(http, news, "RS/084/2021", "9.0") == 222
    with pytest.raises(RuntimeError, match="no linked document"):
        document_id_of(http, news, "RS/084/2021", "10.0")


def test_first_version_titles_without_a_version_suffix_resolve_as_1_0_only() -> None:
    from permitnav.sources.lifos import FeedItem, document_id_of, feed_hit

    news = "https://lifos.migrationsverket.se/rattsavd-nyhetsarkiv/rs-008-2023.html"
    http = FakeHttp({
        news: b'<a href="/dokument?documentSummaryId=48001">v1</a>',
        DOC.format(48001): (
            b"<b>R\xc3\xa4ttsligt st\xc3\xa4llningstagande. Karenstid i \xc3\xa4renden om svenskt"
            b" medborgarskap - RS/008/2023</b>"
            b"<div>Upphovsdat: </div><div>2023-06-15</div>"
        ),
    })  # fmt: skip
    item = FeedItem(
        "RS/008/2023",
        "1.0",
        "Rättsligt ställningstagande. Karenstid i ärenden om svenskt medborgarskap - RS/008/2023",
        news,
    )
    hit = feed_hit(http, item)
    assert (hit.document_id, hit.rs, hit.version, hit.date) == (
        48001,
        "RS/008/2023",
        "1.0",
        date(2023, 6, 15),
    )
    # An unversioned 1.0 document is never mistaken for version 2.0.
    with pytest.raises(RuntimeError, match="no linked document"):
        document_id_of(http, news, "RS/008/2023", "2.0")


def test_import_lifos_feed_merges_allowed_feed_items_and_matches_missing_rs_rows(
    tmp_path, monkeypatch
) -> None:
    import argparse
    import csv

    from permitnav.cli import _fetch_lifos, cmd_import_lifos_feed
    from permitnav.parsing.lifos import COLUMNS
    from permitnav.sources import lifos as lifos_source
    from permitnav.sources.lifos import FEED

    csv_path = tmp_path / "position_papers.csv"
    initial = merge_review(curate(parse_results(RESULTS)), [])
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(initial)

    news_v4 = "https://lifos.migrationsverket.se/rattsavd-nyhetsarkiv/rs-003-2025.html"
    news_new = "https://lifos.migrationsverket.se/rattsavd-nyhetsarkiv/rs-015-2026.html"
    news_cur = "https://lifos.migrationsverket.se/rattsavd-nyhetsarkiv/rs-084-2021.html"
    rss = (
        '<?xml version="1.0" encoding="UTF-8"?><rss><channel>'
        "<item><title>Rättsligt ställningstagande. Kontroller i ärendeprocesser"
        f" - RS/015/2026 (version 1.0)</title><link>{news_new}</link></item>"
        "<item><title>Rättsligt ställningstagande. Sökningar i misstanke- och"
        f" belastningsregister (version 4.0) - RS/003/2025</title><link>{news_v4}</link></item>"
        "<item><title>Rättsligt ställningstagande. Särskilda krav för att beviljas permanent"
        f" uppehållstillstånd - RS/084/2021 (version 8.0)</title><link>{news_cur}</link></item>"
        "</channel></rss>"
    ).encode()

    http = FakeHttp({
        FEED: rss,
        news_new: b'<a href="/dokument?documentSummaryId=50489">doc</a>',
        DOC.format(50489): (
            b'<b>R\xc3\xa4ttsligt st\xc3\xa4llningstagande. Kontroller i  \xc3\xa4rendeprocesser'
            b' - RS/015/2026 (version 1.0),</b>'
            b'<div>Upphovsdat: </div><div>2026-12-18</div>'
            b'Huvuddokument: documentAttachmentId=9001'
        ),
        news_v4: b'<a href="/dokument?documentSummaryId=50461">doc</a>',
        DOC.format(50461): (
            b'<b>R\xc3\xa4ttsligt st\xc3\xa4llningstagande. S\xc3\xb6kningar i misstanke- och'
            b' belastningsregister (version 4.0) - RS/003/2025,</b>'
            b'<meta name="creationDate" content="2026-12-14"/>'
            b'Huvuddokument: documentAttachmentId=9002'
        ),
        DOC.format(50159): b"documentAttachmentId=8000 Huvuddokument: documentAttachmentId=8000",
        "https://lifos.migrationsverket.se/dokument?documentAttachmentId=8000": b"%PDF-1.4",
    })  # fmt: skip

    # Before importing: RS/003/2025 v4.0 matches the excluded v3.0 title row (not reported),
    # while RS/015/2026 is reported as a new unreviewed paper.
    monkeypatch.setattr(lifos_source, "REVIEW_FILE", csv_path)
    monkeypatch.setenv("RAW_DIR", str(tmp_path / "raw"))
    capsys_out: list[str] = []
    monkeypatch.setattr("builtins.print", lambda *a, **_: capsys_out.append(" ".join(map(str, a))))
    assert _fetch_lifos(http) == []
    printed = "\n".join(capsys_out)
    assert "RS/015/2026" in printed
    assert "RS/003/2025" not in printed

    # Importing the feed resolves RS/015/2026 and RS/003/2025, and skips RS/084/2021 v8.0
    # (news_cur is not even in FakeHttp, proving it was skipped as already current).
    rc = cmd_import_lifos_feed(argparse.Namespace(out=str(csv_path), http=http))
    assert rc == 0
    with csv_path.open(encoding="utf-8", newline="") as f:
        rows = {r["key"]: r for r in csv.DictReader(f)}
    assert rows["RS/003/2025"]["decision"] == "exclude"
    assert rows["RS/003/2025"]["date"] == "2026-12-14"
    assert rows["RS/003/2025"]["superseded"] == "50346"
    assert rows["RS/015/2026"]["decision"] == ""  # suggestion is review -> person decides
    assert rows["RS/015/2026"]["date"] == "2026-12-18"
    assert "  " not in rows["RS/015/2026"]["title"] and not rows["RS/015/2026"]["title"].endswith(
        ","
    )

    # Undecided rows still prompt NEW POSITION PAPER until a decision is filled in.
    capsys_out.clear()
    _fetch_lifos(http)
    assert "RS/015/2026" in "\n".join(capsys_out)


def test_feed_text_is_unescaped_and_a_page_without_its_pdf_is_an_error(tmp_path) -> None:
    from permitnav.sources.lifos import _xml_text, fetch_paper

    assert _xml_text("https://x/y?a=1&amp;b=2") == "https://x/y?a=1&b=2"
    assert _xml_text("<![CDATA[Titel & mer]]>") == "Titel & mer"
    http = FakeHttp({DOC.format(5): b"documentAttachmentId is not here as a link"})
    with pytest.raises(RuntimeError, match="not a Lifos document page|no main document"):
        fetch_paper(http, tmp_path, 5)


def test_answers_citing_a_paper_credit_migrationsverket() -> None:
    from permitnav.api import CREDITS

    assert CREDITS["position_paper"] == "Källa: Migrationsverket"


def _raw(doc: int, day: int):
    from permitnav.sources.raw import RawFetch

    return RawFetch("lifos", f"https://lifos/dokument?documentAttachmentId={doc}",
                    datetime(2026, 11, day, tzinfo=UTC), b"%PDF", f"h{doc}", 200)  # fmt: skip


def _section(conn: psycopg.Connection, number: str) -> list[tuple]:
    return conn.execute(
        "SELECT valid_from, valid_to, text FROM unit_version WHERE unit_id = %s"
        " AND NOT withdrawn ORDER BY valid_from",
        (f"rs:RS/084/2021/{number}",),
    ).fetchall()


@pytest.mark.db
def test_a_new_version_keeps_unchanged_sections_history_and_dates_its_changes(
    conn: psycopg.Connection,
) -> None:
    """v9 revises "2" (so 2.1 is dated 2026-12-01 by the table, unchanged though), changes
    section 1 without naming it, and drops section 3."""
    from permitnav.corpus.store import ingest_position_paper

    old = paper_from(COVER, CONTENTS, BODY, BODY_2)
    ingest_position_paper(conn, _raw(1, 20), units(old, "u1"), "rs:RS/084/2021", date(2026, 7, 12))
    cover = COVER.replace("2026-07-12 8.0", "2026-12-01 9.0 2 RA/1/2026\n2026-07-12 8.0")
    body = BODY.replace("Syftet är att ge vägledning.", "Syftet är att ge ny vägledning.")
    contents = CONTENTS.replace("3. Överklagan ......", "x")
    new = parse_paper([cover, contents, body], "RS/084/2021", "Särskilda krav", "9.0")
    ingest_position_paper(conn, _raw(2, 25), units(new, "u2"), "rs:RS/084/2021", date(2026, 12, 1))
    assert [r[:2] for r in _section(conn, "2.1")] == [(date(2026, 7, 12), None)]  # history kept
    assert [r[:2] for r in _section(conn, "1")] == [
        (date(2023, 2, 3), date(2026, 12, 1)),  # the old wording ends when v9 starts
        (date(2026, 12, 1), None),  # the changed one starts then, not backdated to 2023
    ]
    assert [r[:2] for r in _section(conn, "3")] == [(date(2026, 7, 12), date(2026, 12, 1))]


@pytest.mark.db
def test_papers_taken_out_of_scope_leave_the_corpus(conn: psycopg.Connection) -> None:
    from permitnav.corpus.store import ingest_position_paper, withdraw_papers_out_of_scope

    paper = paper_from(COVER, CONTENTS, BODY, BODY_2)
    ingest_position_paper(conn, _raw(1, 20), units(paper, "u1"), "rs:RS/084/2021")
    assert withdraw_papers_out_of_scope(conn, {"rs:RS/084/2021"}, datetime.now(UTC)) == 0
    assert withdraw_papers_out_of_scope(conn, set(), datetime.now(UTC)) == 4
    assert _section(conn, "1") == []
