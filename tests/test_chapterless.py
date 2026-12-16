"""Statutes without chapters: the Citizenship Act (2001:82) and its ordinances number their
sections "11 §", "11 a §", so their unit ids have no chapter part ('sfs:2001:82/11a§').

The excerpts are from https://data.riksdagen.se/dokument/sfs-2001-82.text, fetched
2026-12-11 (amended through SFS 2026:1689), shortened.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from permitnav.answering.context import _section_of
from permitnav.cli import _chapterless
from permitnav.parsing.references import (
    STATUTE_NAMES,
    cited_units,
    named_units,
    ordered_section_refs,
    section_refs,
    unit_id,
)
from permitnav.parsing.statute import parse_statute

URL = "https://data.riksdagen.se/dokument/sfs-2001-82.text"
ACT = "sfs:2001:82"

HEADER = (
    "Lag (2001:82) om svenskt medborgarskap\n\nSFS nr:     2001:82\n"
    "Ändrad:     t.o.m. SFS 2026:1689\n\n\n"
)
TEXT = HEADER + (
    "Medborgarskapets betydelse\n\n"
    "1 § Det svenska medborgarskapet är ett rättsligt förhållande\n"
    "mellan medborgaren och staten. Lag (2014:481).\n\n"
    "10 § Om en utlänning blir svensk medborgare enligt 6 eller\n"
    "8 §, förvärvar även hans eller hennes barn svenskt medborgarskap.\n\n"
    "Förvärv av svenskt medborgarskap efter ansökan (naturalisation)\n\n"
    "11 § En utlänning som har fyllt arton år kan efter ansökan\n"
    "beviljas svenskt medborgarskap om han eller hon\n\n"
    "3. har hemvist här i landet sedan åtta år, om inte annat\n"
    "följer av 11 a §,\n\n"
    "6. har tillräckliga kunskaper i svenska och om det svenska\n"
    "samhället. Lag (2026:447).\n\n"
    "13 § /Upphör att gälla U:2027-10-01 eller den tidigare dag som regeringen bestämmer/\n"
    "Tillräckliga kunskaper i svenska visas på de sätt som\n"
    "anges i 13 a §, om inte annat följer av 13 b §.\n"
    "Lag (2026:447).\n\n"
    "13 § /Träder i kraft I:2027-10-01 eller den tidigare dag som regeringen bestämmer/\n"
    "Tillräckliga kunskaper i svenska och om det svenska\n"
    "samhället visas genom godkänt medborgarskapsprov. Lag (2026:448).\n\n"
    "13 § /Träder i kraft I:den dag som regeringen bestämmer/\n"
    "Tillräckliga kunskaper i svenska och om det svenska\n"
    "samhället visas genom godkänt medborgarskapsprov i svenska\n"
    "och samhällskunskap. Lag (2026:449).\n"
)


def sections(statute, unit: str):
    return [u for u in statute.units if u.unit_id == unit]


def test_sections_get_ids_without_a_chapter() -> None:
    statute = parse_statute(TEXT, url=URL)
    assert statute.warnings == []
    ids = [u.unit_id for u in statute.units if u.source_type == "statute"]
    assert ids[:3] == [f"{ACT}/1§", f"{ACT}/10§", f"{ACT}/11§"]


def test_a_heading_ending_in_a_bracketed_term_is_a_heading() -> None:
    statute = parse_statute(TEXT, url=URL)
    (eleven,) = sections(statute, f"{ACT}/11§")
    assert eleven.heading == (
        "Lag (2001:82) om svenskt medborgarskap,"
        " Förvärv av svenskt medborgarskap efter ansökan (naturalisation), 11 §"
    )
    (ten,) = sections(statute, f"{ACT}/10§")
    assert "naturalisation" not in ten.text


def test_a_paragraph_ending_in_a_citation_stays_in_its_section() -> None:
    text = HEADER + ("1 § Första meningen.\n\nSe även lagen (2005:716)\n\n2 § Andra paragrafen.\n")
    statute = parse_statute(text, url=URL)
    (first,) = sections(statute, f"{ACT}/1§")
    assert first.text.endswith("lagen (2005:716)")
    (second,) = sections(statute, f"{ACT}/2§")
    assert second.heading == "Lag (2001:82) om svenskt medborgarskap, 2 §"


def test_a_date_that_may_come_earlier_is_not_a_start_date() -> None:
    """'2027-10-01 or an earlier day the government decides' is only the latest date: the
    wording in force stays in force, the coming ones never apply until a day is set."""
    statute = parse_statute(TEXT, url=URL)
    wordings = sections(statute, f"{ACT}/13§")
    current, *coming = wordings
    assert (current.pending, current.valid_to) == ("ends", None)
    assert current.text.startswith("Tillräckliga kunskaper i svenska visas")
    assert coming and all(w.pending == "starts" and w.valid_from is None for w in coming)


def test_unit_ids_and_references_without_chapters() -> None:
    assert unit_id(ACT, "", "11 a") == f"{ACT}/11a§"
    assert unit_id("sfs:2005:716", "5", "3 a") == "sfs:2005:716/5kap/3a§"
    assert ordered_section_refs("enligt 11 och 11 a §§ samt 13 §", ACT) == [
        ("", "11"),
        ("", "11 a"),
        ("", "13"),
    ]
    # a section of another statute is not this one's
    assert ordered_section_refs("40 § förvaltningslagen (2017:900)", ACT) == []
    assert ordered_section_refs("5 kap. 3 § utlänningslagen", ACT) == []


ALL = tuple(STATUTE_NAMES)  # once the citizenship statutes are in the corpus


def named(text: str) -> list[str]:
    return named_units(text, ALL)


def test_a_question_names_a_citizenship_section_only_with_the_statute() -> None:
    assert named("Vad säger 11 a § medborgarskapslagen?") == [f"{ACT}/11a§"]
    assert named("11 § lagen om svenskt medborgarskap") == [f"{ACT}/11§"]
    assert named("12 § lagen (2001:82)") == [f"{ACT}/12§"]
    assert named("3 § medborgarskapsförordningen") == ["sfs:2001:218/3§"]
    assert named("What does 2 § say?") == []  # any statute's: not guessed
    assert named("6 kap. 2 § utlänningslagen och 11 § medborgarskapslagen") == [
        "sfs:2005:716/6kap/2§",
        f"{ACT}/11§",
    ]


def test_a_name_after_a_list_counts_for_the_whole_list() -> None:
    assert named("Vad säger 11 § och 12 § medborgarskapslagen?") == [f"{ACT}/11§", f"{ACT}/12§"]
    assert named("11 § p. 3 medborgarskapslagen") == [f"{ACT}/11§"]
    assert named("11 § första stycket och 12 § medborgarskapslagen") == [
        f"{ACT}/11§",
        f"{ACT}/12§",
    ]


def test_a_section_of_the_citizenship_act_named_in_english() -> None:
    assert named("What does section 11 of the Citizenship Act say?") == [f"{ACT}/11§"]
    assert named("section 11 a of the Swedish Citizenship Act") == [f"{ACT}/11a§"]
    assert named("chapter 6, section 2 of the Aliens Act") == ["sfs:2005:716/6kap/2§"]


def test_an_sfs_number_is_matched_whole() -> None:
    assert named("11 § lagen (2001:820)") == []
    assert cited_units("enligt 3 § lagen (2001:820)", ACT, "") == []


def test_citizenship_sections_are_looked_up_now_they_are_in_the_corpus() -> None:
    assert named_units("Vad säger 11 § medborgarskapslagen?") == [f"{ACT}/11§"]
    assert named_units("6 kap. 2 § utlänningslagen") == ["sfs:2005:716/6kap/2§"]


def test_cited_sections_inside_and_into_a_chapterless_statute() -> None:
    text = "om inte annat följer av 11 a § eller 5 kap. 3 § utlänningslagen (2005:716)"
    assert cited_units(text, ACT, "") == [f"{ACT}/11a§", "sfs:2005:716/5kap/3§"]
    assert cited_units("enligt 40 § förvaltningslagen", ACT, "") == []
    # from a chaptered statute, a chapterless one is cited by its name
    assert cited_units("enligt 11 § medborgarskapslagen", "sfs:2005:716", "5") == [f"{ACT}/11§"]
    assert cited_units("enligt 2 § andra stycket", "sfs:2005:716", "5") == ["sfs:2005:716/5kap/2§"]


def test_the_answer_context_reads_chapterless_ids() -> None:
    assert _section_of(f"{ACT}/11a§") == (ACT, "", "11 a")
    assert _section_of("sfs:2005:716/6akap/2a§") == ("sfs:2005:716", "6 a", "2 a")


def test_statutes_without_chapters_are_known_by_number() -> None:
    assert _chapterless("2001:82") and _chapterless("2026:451")
    assert not _chapterless("2005:716")


def test_a_section_in_both_aliens_statutes_lists_the_law_first() -> None:
    text = "4 kap. 4 e § utlänningsförordningen, 7 kap. 1 § och 6 kap. 2 och 3 §§"
    assert named_units(text) == [
        "sfs:2006:97/4kap/4e§",
        "sfs:2005:716/7kap/1§",
        "sfs:2006:97/7kap/1§",
        "sfs:2005:716/6kap/2§",
        "sfs:2006:97/6kap/2§",
        "sfs:2005:716/6kap/3§",
        "sfs:2006:97/6kap/3§",
    ]


def test_tied_sections_keep_the_order_the_text_names_them_in() -> None:
    """Each statute's first-named section ties; the order once came from a set, so it changed
    with the process's hash seed."""
    text = "enligt 2 kap. 8 a § utlänningslagen och 4 kap. 6 §"
    assert named_units(text) == [
        "sfs:2005:716/2kap/8a§",
        "sfs:2005:716/4kap/6§",
        "sfs:2006:97/4kap/6§",
    ]


def test_second_review_cases() -> None:
    # a section after a chaptered one with a stycke qualifier is in that chapter
    assert cited_units("enligt 5 kap. 2 § första stycket och 4 §", ACT, "") == []
    assert section_refs("5 kap. 2 § första stycket och 4 §", ACT) == set()
    # "2 § i 5 kap." names a chapter: not this statute's 2 §
    assert ordered_section_refs("2 § i 5 kap. utlänningslagen", ACT) == []
    # several sections named in English
    assert named("sections 11 and 12 of the Citizenship Act") == [f"{ACT}/11§", f"{ACT}/12§"]
    assert named("sections 11, 11 a or 12 of the Citizenship Act") == [
        f"{ACT}/11§",
        f"{ACT}/11a§",
        f"{ACT}/12§",
    ]
    # ties follow the first place the text names a section, in either statute
    assert (
        named_units("4 kap. 6 § utlänningslagen, 2 kap. 1 § utlänningsförordningen, 4 kap. 6 §")[0]
        == "sfs:2005:716/4kap/6§"
    )
    # a chaptered statute's own reference before another statute's name stays its own
    assert cited_units(
        "enligt 2 § andra stycket och 8 § förvaltningslagen", "sfs:2005:716", "5"
    ) == ["sfs:2005:716/5kap/2§"]


def test_a_date_that_may_come_earlier_leaves_the_act_undated_in_the_register() -> None:
    from permitnav.parsing.sfsr import _in_force

    assert _in_force("2027-10-01 eller den tidigare dag som regeringen bestämmer") == (
        __import__("datetime").date(2027, 10, 1),
        True,
    )


def test_another_statutes_chaptered_reference_is_not_this_statutes_section() -> None:
    # "regeringsformen" is no name the finder knows: still not the Citizenship Act's 7 §
    assert cited_units("i enlighet med 2 kap. 7 § regeringsformen", ACT, "") == []
    assert cited_units("2 § i 5 kap. utlänningslagen", ACT, "") == ["sfs:2005:716/5kap/2§"]
    assert cited_units("enligt 5 kap. 2 § och 4 §", ACT, "") == []
    assert section_refs("Äldre bestämmelser gäller för 5 kap. 2 § och 4 §", ACT) == set()


def test_a_chaptered_statute_cites_a_list_of_citizenship_sections_by_name() -> None:
    assert cited_units("enligt 11 § och 12 § medborgarskapslagen", "sfs:2005:716", "5") == [
        f"{ACT}/11§",
        f"{ACT}/12§",
    ]


def test_the_citizenship_act_cites_aliens_act_lists() -> None:
    assert cited_units("enligt 5 kap. 2 § och 4 § utlänningslagen", ACT, "") == [
        "sfs:2005:716/5kap/2§",
        "sfs:2005:716/5kap/4§",
    ]
    # a name closes the reference: the bare section after it is the Act's own again
    assert cited_units("8 kap. 2 § första stycket 1 utlänningslagen och 4 §", ACT, "") == [
        "sfs:2005:716/8kap/2§",
        f"{ACT}/4§",
    ]
    assert cited_units("enligt 5 kap. 3 § utlänningslagen eller 11 §", ACT, "") == [
        "sfs:2005:716/5kap/3§",
        f"{ACT}/11§",
    ]
    assert cited_units("4 § i 5 kap. utlänningslagen och 6 §", ACT, "") == [
        "sfs:2005:716/5kap/4§",
        f"{ACT}/6§",
    ]
    # as 8 § of the Act writes it (fetched 2026-12-11)
    text = (
        "har beviljats ett tidsbegränsat uppehållstillstånd med stöd av 5 kap. 3 eller 3 a § "
        "eller någon av 3 d-3 h §§ eller 6 § eller 12 kap. 18 § utlänningslagen (2005:716)"
    )
    assert cited_units(text, ACT, "") == [
        "sfs:2005:716/5kap/3§",
        "sfs:2005:716/5kap/3a§",
        "sfs:2005:716/5kap/3d§",
        "sfs:2005:716/5kap/3e§",
        "sfs:2005:716/5kap/3f§",
        "sfs:2005:716/5kap/3g§",
        "sfs:2005:716/5kap/3h§",
        "sfs:2005:716/5kap/6§",
        "sfs:2005:716/12kap/18§",
    ]
    # the Act's own sections in the same text stay its own
    assert cited_units("enligt 11 § och 5 kap. 3 § utlänningslagen", ACT, "") == [
        f"{ACT}/11§",
        "sfs:2005:716/5kap/3§",
    ]


def test_another_wording_of_a_date_that_may_come_earlier_is_still_a_marker() -> None:
    text = HEADER + (
        "13 § /Upphör att gälla U:2027-10-01 eller det tidigare datum som regeringen beslutar/\n"
        "Gammal lydelse. Lag (2026:447).\n\n"
        "13 § /Träder i kraft I:2027-10-01 eller det tidigare datum som regeringen beslutar/\n"
        "Ny lydelse. Lag (2026:448).\n"
    )
    old, new = sections(parse_statute(text, url=URL), f"{ACT}/13§")
    assert (old.pending, old.text) == ("ends", "Gammal lydelse. Lag (2026:447).")
    assert (new.pending, new.valid_from) == ("starts", None)


def test_a_paragraph_ending_in_a_bracketed_reference_stays_in_its_section() -> None:
    text = HEADER + "1 § Första.\n\nDetta gäller även barn (jfr 4 §)\n\n2 § Andra.\n"
    statute = parse_statute(text, url=URL)
    (first,) = sections(statute, f"{ACT}/1§")
    assert first.text.endswith("(jfr 4 §)")
    (second,) = sections(statute, f"{ACT}/2§")
    assert second.heading == "Lag (2001:82) om svenskt medborgarskap, 2 §"


def test_the_citizenship_statutes_are_sources() -> None:
    from permitnav.cli import STATUTES, _statute_kind
    from permitnav.parsing import sfsr

    for sfs in ("2001:82", "2001:218", "2026:451"):
        assert sfs in STATUTES and sfs in sfsr.STATUTES
        assert f"sfs:{sfs}" in STATUTE_NAMES
    assert _statute_kind("2001:82") == "Lag"
    assert _statute_kind("2001:218") == _statute_kind("2026:451") == "Förordning"
    assert _statute_kind("2006:97") == "Förordning"


def test_migrationsverkets_citizenship_pages_are_in_scope() -> None:
    from permitnav.sources.migrationsverket import in_scope

    site = "https://www.migrationsverket.se"
    for path in (
        "/du-vill-ansoka/svenskt-medborgarskap.html",
        "/du-vill-ansoka/svenskt-medborgarskap/medborgarskap-for-vuxna/medborgarskap-for-vuxna.html",
        "/du-vill-ansoka/svenskt-medborgarskap/behalla-aterfa-eller-befrias-fran-svenskt-medborgarskap/befrias-fran-svenskt-medborgarskap.html",
        "/du-vantar-pa-beslut/svenskt-medborgarskap/du-vantar-pa-beslut-om-svenskt-medborgarskap.html",
        "/du-har-fatt-beslut/svenskt-medborgarskap/du-har-fatt-nej-pa-din-ansokan.html",
    ):
        assert in_scope(site + path), path
    # statistics and the news archive stay out
    assert not in_scope(site + "/om-migrationsverket/statistik/svenskt-medborgarskap.html")
    news = "/nyhetsarkiv/nyhetsarkiv/2026-11-12-mojligt-att-aterkalla-svenskt-medborgarskap.html"
    assert not in_scope(site + news)


def test_citizenship_rulings_link_the_sections_they_cite() -> None:
    """A ruling's "12 §" is linked by number; the link resolves to the wording on its decision
    date, which the rebuilt history holds (the waiver, before 6 June 2026)."""
    from permitnav.parsing.ruling import parse_rulings

    record = {
        "id": "x",
        "referatNummerLista": ["MIG 2023:8"],
        "avgorandedatum": "2023-06-21",
        "publiceringstid": "2023-06-22",
        "innehall": "<p>Text.</p>",
        "lagrumLista": [
            {
                "sfsNummer": "2001:82",
                "referens": "11 § och 12 § lagen (2001:82) om svenskt medborgarskap",
            },
            {"sfsNummer": "2005:716", "referens": "5 kap. 5 § utlänningslagen (2005:716)"},
        ],
    }
    (unit,) = parse_rulings(json.dumps([record]).encode()).units
    assert unit.unit_id == "mig:2023:8"
    assert unit.links == (
        ("cites", "sfs:2001:82/11§"),
        ("cites", "sfs:2001:82/12§"),
        ("cites", "sfs:2005:716/5kap/5§"),
    )


@pytest.mark.db
def test_a_rulings_citizenship_citations_are_not_followed(conn) -> None:
    """A ruling's "12 §" of the Citizenship Act is the section as numbered when it was decided:
    followed on the question's date it would be today's 12 § (on children), so it is not followed
    (it is linked, on its decision date: test_citizenship_rulings_link_the_sections_they_cite)."""
    from datetime import UTC, datetime

    from permitnav.corpus.store import ingest_rulings
    from permitnav.parsing.ruling import parse_rulings
    from permitnav.retrieval.retriever import RetrievalConfig, Retriever
    from permitnav.sources.raw import RawFetch

    record = {
        "id": "x",
        "referatNummerLista": ["MIG 2023:8"],
        "avgorandedatum": "2023-06-21",
        "publiceringstid": "2023-06-22",
        "innehall": "<p>Text.</p>",
        "lagrumLista": [
            {"sfsNummer": "2001:82", "referens": "12 § lagen (2001:82) om svenskt medborgarskap"},
            {"sfsNummer": "2005:716", "referens": "5 kap. 5 § utlänningslagen (2005:716)"},
        ],
    }
    content = json.dumps([record]).encode()
    raw = RawFetch("domstol", "u", datetime(2026, 12, 1, tzinfo=UTC), content, "h", 200)
    ingest_rulings(conn, raw, parse_rulings(content))
    (version,) = conn.execute("SELECT id FROM unit_version WHERE unit_id = 'mig:2023:8'").fetchone()
    embedder = SimpleNamespace(model_id="BAAI/bge-m3", dims=1024)
    config = RetrievalConfig(translate=False)
    retriever = Retriever(conn, embedder, config, None, None)  # type: ignore[arg-type]
    cited = retriever._cites(version)
    assert cited == {"sfs:2005:716/5kap/5§"}


def test_a_section_without_its_own_heading_carries_the_statutes_name_and_part() -> None:
    """Without chapters a section's text may never name its subject ("11 b §
    Försörjningskravet …"): the statute's name and the last subheading stand in for the
    chapter title that every Aliens Act chunk starts with."""
    statute = parse_statute(TEXT, url=URL)
    (ten,) = sections(statute, f"{ACT}/10§")
    assert ten.heading == "Lag (2001:82) om svenskt medborgarskap, 10 §"
    part = "Förvärv av svenskt medborgarskap efter ansökan (naturalisation)"
    assert {u.heading for u in sections(statute, f"{ACT}/13§")} == {
        f"Lag (2001:82) om svenskt medborgarskap, {part}, 13 §"
    }


def test_chaptered_headings_are_unchanged() -> None:
    from tests.test_ingest import FIXTURE

    statute = parse_statute(FIXTURE, url="u")
    assert all(
        u.heading.split(",")[0].split(" kap.")[0].strip().isalnum()
        for u in statute.units
        if u.source_type == "statute"
    )


class _Embedder:
    model_id = "BAAI/bge-m3"
    dims = 1024

    def __init__(self, fail: bool = False, short: bool = False) -> None:
        self.fail, self.short = fail, short

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        if self.fail:
            raise RuntimeError("out of memory")
        return [[0.0] * 1023 + [1.0] for _ in texts[1:] if self.short] or [
            [0.0] * 1023 + [1.0] for _ in texts
        ]

    def embed_query(self, text: str) -> list[float]:
        return [0.0] * 1023 + [1.0]


@pytest.mark.db
def test_a_changed_heading_rebuilds_the_units_chunks_at_index_time(conn) -> None:
    """Chunks are built once per wording and start with the heading. A heading change on an
    unchanged wording is caught by `index`: the new text and point chunks and the renamed
    descriptions are embedded first and swapped in with their vectors in one transaction;
    other strategies and other units are left alone, and a failed embedding changes nothing."""
    from datetime import UTC, datetime

    from permitnav.corpus.indexing import (
        build_chunks,
        build_points,
        embed_chunks,
        rebuild_stale_headings,
    )
    from permitnav.corpus.store import ingest_statute
    from permitnav.sources.raw import RawFetch

    def ingest(text: str, day: int) -> None:
        raw = RawFetch(
            "riksdagen", URL, datetime(2026, 12, day, tzinfo=UTC), text.encode(), f"h{day}", 200
        )
        ingest_statute(conn, raw, parse_statute(text, url=URL))

    def chunks(unit: str) -> list[tuple[str, str, str, bool]]:
        return conn.execute(
            "SELECT c.strategy, c.kind, c.text, e.chunk_id IS NOT NULL FROM chunk c"
            " JOIN unit_version v ON v.id = c.version_id"
            " LEFT JOIN chunk_embedding_bge_m3 e ON e.chunk_id = c.id"
            " WHERE v.unit_id = %s ORDER BY c.strategy, c.ordinal",
            (unit,),
        ).fetchall()

    part = "Förvärv av svenskt medborgarskap efter ansökan (naturalisation)\n\n"
    ingest(TEXT.replace(part, ""), 1)  # 11 § and 13 § without their part
    build_chunks(conn, "structure")
    build_chunks(conn, "fixed500")
    build_points(conn)
    (version,) = conn.execute(
        "SELECT id FROM unit_version WHERE unit_id = %s", (f"{ACT}/11§",)
    ).fetchone()
    old = "Lag (2001:82) om svenskt medborgarskap, 11 §"
    conn.execute(
        "INSERT INTO chunk (version_id, strategy, ordinal, text, ts_config, kind)"
        " VALUES (%s, 'structure', 1000, %s, 'swedish', 'description')",
        (version, f"{old}\n\nWho can be naturalised.\n\nSecond paragraph."),
    )
    embed_chunks(conn, _Embedder())
    before = chunks(f"{ACT}/11§")
    one_before = chunks(f"{ACT}/1§")

    ingest(TEXT, 2)  # the same wording of 11 §, now under its part
    assert build_chunks(conn, "structure") == 0
    with pytest.raises(RuntimeError):
        rebuild_stale_headings(conn, _Embedder(fail=True))
    assert chunks(f"{ACT}/11§") == before  # still findable: nothing swapped
    with pytest.raises(ValueError, match="vectors for"):
        rebuild_stale_headings(conn, _Embedder(short=True))  # one vector missing
    assert chunks(f"{ACT}/11§") == before
    assert rebuild_stale_headings(conn, _Embedder(), group=1) >= 2  # 11 § and 13 §
    new = f"Lag (2001:82) om svenskt medborgarskap, {part.strip()}, 11 §"
    after = chunks(f"{ACT}/11§")
    structure = [c for c in after if c[0] == "structure"]
    assert [c[1] for c in structure] == ["text", "description", "point", "point"]
    assert all(c[2].startswith(new + "\n\n") and c[3] for c in structure)
    assert structure[1][2] == f"{new}\n\nWho can be naturalised.\n\nSecond paragraph."
    assert [c for c in after if c[0] == "fixed500"] == [c for c in before if c[0] == "fixed500"]
    assert chunks(f"{ACT}/1§") == one_before
    assert rebuild_stale_headings(conn, _Embedder()) == 0  # nothing left stale


def test_the_part_is_the_subheading_in_force_today() -> None:
    """A unit has one heading, so a section's part is the subheading in force today for all
    its wordings, whichever order the wordings come in; a section's own subheading is its
    part."""
    head = (
        "1 § Inledning. Lag (2014:481).\n\n"
        "/Rubriken upphör att gälla U:2027-01-01/\nGammal rubrik\n\n"
        "/Rubriken träder i kraft I:2027-01-01/\nNy rubrik\n\n"
    )
    old2 = "2 § /Upphör att gälla U:2027-01-01/\nGammal lydelse. Lag (2026:1).\n\n"
    new2 = "2 § /Träder i kraft I:2027-01-01/\nNy lydelse. Lag (2026:2).\n\n"
    rest = (
        "3 § Gemensam lydelse. Lag (2026:1).\n\n"
        "4 § /Upphör att gälla U:2027-01-01/\nGammal fjärde. Lag (2026:1).\n\n"
        "4 § /Träder i kraft I:2027-01-01/\nNy fjärde. Lag (2026:2).\n"
    )
    name = "Lag (2001:82) om svenskt medborgarskap"
    for text in (HEADER + head + old2 + new2 + rest, HEADER + head + new2 + old2 + rest):
        statute = parse_statute(text, url=URL)
        assert statute.warnings == []
        two = {u.heading for u in sections(statute, f"{ACT}/2§")}
        assert two == {f"{name}, Gammal rubrik, 2 §", f"{name}, Ny rubrik, 2 §"}
        assert {u.heading for u in sections(statute, f"{ACT}/3§")} == {
            f"{name}, Gammal rubrik, 3 §"
        }
        assert {u.heading for u in sections(statute, f"{ACT}/4§")} == {
            f"{name}, Gammal rubrik, 4 §"
        }
    # a part that only starts later does not replace the one in force
    later = HEADER + (
        "1 § Inledning. Lag (2014:481).\n\n"
        "Gällande del\n\n"
        "2 § Första. Lag (2014:481).\n\n"
        "/Rubriken träder i kraft I:2027-01-01/\nNy del\n\n"
        "5 § Femte. Lag (2014:481).\n\n"
        "6 § /Träder i kraft I:2027-01-01/\nSjätte. Lag (2026:2).\n"
    )
    statute = parse_statute(later, url=URL)
    assert [u.heading for u in sections(statute, f"{ACT}/6§")] == [f"{name}, Gällande del, 6 §"]
