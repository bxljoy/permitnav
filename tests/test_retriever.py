"""Retriever.search and the retrieval eval, against a real Postgres with the fake embedder."""

from __future__ import annotations

import dataclasses
from datetime import UTC, date, datetime

import psycopg
import pytest

from permitnav.corpus.indexing import build_chunks, embed_chunks
from permitnav.embedding.fake import FakeEmbedder
from permitnav.evals.golden import GoldenItem
from permitnav.evals.run import run_retrieval, slices
from permitnav.retrieval.retriever import Hit, RetrievalConfig, Retriever, units_applying_on
from tests.test_ingest import FIXTURE, S4, ingest

pytestmark = pytest.mark.db

# The fake stands in for bge-m3 here, so the retriever reads the bge-m3 table.
FAKE = FakeEmbedder(dims=1024, model_id="BAAI/bge-m3")


@pytest.fixture
def retriever(conn: psycopg.Connection) -> Retriever:
    ingest(conn, FIXTURE, 20)
    build_chunks(conn, "structure")
    embed_chunks(conn, FAKE)
    return Retriever(conn, FAKE)


def test_search_returns_the_matching_section_first(retriever: Retriever) -> None:
    hits = retriever.search("lönen medianlönen procent lönekravet", as_of=date(2026, 11, 20))
    assert hits[0].unit_id == "sfs:2005:716/6kap/2§"
    assert hits[0].heading == "6 kap. Arbetstillstånd, 2 §"
    assert hits[0].valid_from == date(2026, 6, 1)


def test_search_returns_each_unit_once(retriever: Retriever) -> None:
    hits = retriever.search("arbetstillstånd", as_of=date(2026, 11, 20), k=20)
    ids = [h.unit_id for h in hits]
    assert len(ids) == len(set(ids))


def test_search_only_returns_the_wording_that_applies_on_the_date(retriever: Retriever) -> None:
    query = "utlänning ansökt beviljats tillstånd före inresan"
    today = {h.unit_id: h for h in retriever.search(query, as_of=date(2026, 11, 20), k=50)}
    later = {h.unit_id: h for h in retriever.search(query, as_of=date(2028, 2, 1), k=50)}
    assert today[S4].valid_to == date(2028, 1, 1)
    assert later[S4].valid_from == date(2028, 1, 1)


def test_pending_and_withdrawn_wordings_are_never_returned(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    conn.execute("UPDATE unit_version SET withdrawn = true WHERE unit_id = 'sfs:2005:716/6kap/2§'")
    hits = retriever.search("lönen medianlönen procent lönekravet", as_of=date(2026, 11, 20), k=50)
    assert "sfs:2005:716/6kap/2§" not in {h.unit_id for h in hits}


def test_unknown_modes_are_rejected(conn: psycopg.Connection) -> None:
    with pytest.raises(ValueError, match="retrieval mode"):
        Retriever(conn, FAKE, RetrievalConfig(mode="hybrid_rerank"))


@pytest.mark.parametrize(
    "config",
    [
        RetrievalConfig(mode="vector"),
        RetrievalConfig(mode="keyword"),
        RetrievalConfig(mode="hybrid", keyword_weight=0.0),
        RetrievalConfig(mode="hybrid", keyword_weight=1.0),
    ],
)
def test_every_mode_finds_the_section_respects_dates_and_returns_units_once(
    conn: psycopg.Connection, retriever: Retriever, config: RetrievalConfig
) -> None:
    searcher = Retriever(conn, FAKE, config)
    hits = searcher.search("lönen medianlönen procent lönekravet", as_of=date(2026, 11, 20))
    assert hits[0].unit_id == "sfs:2005:716/6kap/2§"
    query = "utlänning ansökt beviljats tillstånd före inresan"
    today = {h.unit_id: h for h in searcher.search(query, as_of=date(2026, 11, 20), k=50)}
    later = {h.unit_id: h for h in searcher.search(query, as_of=date(2028, 2, 1), k=50)}
    assert today[S4].valid_to == date(2028, 1, 1)
    assert later[S4].valid_from == date(2028, 1, 1)
    ids = [h.unit_id for h in searcher.search("arbetstillstånd", as_of=date(2026, 11, 20), k=20)]
    assert len(ids) == len(set(ids))


def test_keyword_search_ranks_rare_words_above_common_ones(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    """BM25: "medianlönen" appears in one section, "arbetstillstånd" in many."""
    searcher = Retriever(conn, FAKE, RetrievalConfig(mode="keyword"))
    hits = searcher.search("arbetstillstånd medianlönen", as_of=date(2026, 11, 20), k=5)
    assert hits[0].unit_id == "sfs:2005:716/6kap/2§"
    assert searcher.search("xyzzy", as_of=date(2026, 11, 20)) == []
    assert searcher.search("", as_of=date(2026, 11, 20)) == []


def test_a_section_the_question_names_comes_first(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    searcher = Retriever(conn, FAKE, RetrievalConfig(mode="hybrid"))
    for question in (
        "Vad säger 6 kap. 3 § utlänningslagen?",
        "What does 6 kap. 3 § say about family members?",
    ):
        hits = searcher.search(question, as_of=date(2026, 11, 20))
        assert hits[0].unit_id == "sfs:2005:716/6kap/3§"
    assert searcher.search("Vad säger 99 kap. 1 §?", as_of=date(2026, 11, 20))  # unknown: ignored


def test_fusion_adds_weighted_reciprocal_ranks_and_merges_identical_texts() -> None:
    from datetime import UTC, datetime

    from permitnav.retrieval.retriever import Hit, fuse

    def hit(unit: str, text_hash: str) -> Hit:
        now = datetime(2026, 11, 20, tzinfo=UTC)
        return Hit(unit, 1, 1, "t", 0.5, "law", "h", "u", None, None, now, text_hash)

    a, b, c, a_copy = hit("A", "ha"), hit("B", "hb"), hit("C", "hc"), hit("A2", "ha")
    # b is 2nd in both rankings; a is 1st in one only: 2/62 > 1/61.
    assert [h.unit_id for h in fuse([[a, b], [c, b]])] == ["B", "A", "C"]
    # Equal ranks tie (broken by unit id); the weights decide which ranking's top wins.
    assert [h.unit_id for h in fuse([[c], [a]])] == ["A", "C"]
    assert [h.unit_id for h in fuse([[c], [a]], [1.0, 0.5])] == ["C", "A"]
    # An identical copy found by the second ranking is the same item, shown as the first's.
    assert [h.unit_id for h in fuse([[a], [a_copy]])] == ["A"]


def test_named_units_follow_the_statute_the_question_names() -> None:
    from permitnav.parsing.references import named_units

    assert named_units("Vad säger 6 a kap. 1 § utlänningslagen?") == ["sfs:2005:716/6akap/1§"]
    assert named_units("enligt 4 kap. 4 e § utlänningsförordningen") == ["sfs:2006:97/4kap/4e§"]
    assert named_units("What does 6 kap. 2 a § say?") == [
        "sfs:2005:716/6kap/2a§",
        "sfs:2006:97/6kap/2a§",
    ]
    assert named_units("What salary do I need?") == []
    # Joining words and English names still say which statute (review finding 1).
    for question in (
        "Vad säger 4 kap. 4 e § i utlänningsförordningen?",
        "What does 4 kap. 4 e § of the Aliens Ordinance say?",
        "enligt 4 kap. 4 e § förordningen (2006:97)",
    ):
        assert named_units(question) == ["sfs:2006:97/4kap/4e§"], question
    assert named_units("6 kap. 2 § i lagen (2005:716)") == ["sfs:2005:716/6kap/2§"]
    # The question's order, not string order (finding 2).
    assert named_units("6 kap. 10 och 2 §§ utlänningslagen") == [
        "sfs:2005:716/6kap/10§",
        "sfs:2005:716/6kap/2§",
    ]
    # Ways people write it (finding 7).
    for question in (
        "Vad säger 6 kap 2 § utlänningslagen?",
        "6 Kap. 2 § utlänningslagen",
        "chapter 6, section 2 of the Aliens Act",
        "Chapter 6 section 2 Aliens Act",
    ):
        assert named_units(question) == ["sfs:2005:716/6kap/2§"], question
    assert named_units("chapter 6 section 2 a of the Aliens Act") == ["sfs:2005:716/6kap/2a§"]


def test_transitional_wording_that_names_no_statute_still_counts_for_this_one() -> None:
    from permitnav.parsing.references import section_refs

    law = "sfs:2005:716"
    assert section_refs("6 kap. 2 § i den äldre lydelsen gäller", law) == {("6", "2")}
    assert section_refs("6 kap. 2 § i utlänningsförordningen", law) == set()


def test_all_named_sections_come_first_and_ranges_cannot_fill_the_results(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    from permitnav.retrieval.retriever import MAX_NAMED

    hits = retriever.search("Vad säger 6 kap. 3 och 1 §§ utlänningslagen?", date(2026, 11, 20))
    assert [h.unit_id for h in hits[:2]] == ["sfs:2005:716/6kap/3§", "sfs:2005:716/6kap/1§"]
    hits = retriever.search("6 kap. 1–9 §§ utlänningslagen", date(2026, 11, 20), k=5)
    assert len({h.unit_id for h in hits}) == 5
    assert MAX_NAMED == 3
    assert [h.unit_id for h in hits[:3]] == [
        "sfs:2005:716/6kap/1§",
        "sfs:2005:716/6kap/2§",
        "sfs:2005:716/6kap/3§",
    ]


def test_negative_keyword_weights_are_rejected(conn: psycopg.Connection) -> None:
    with pytest.raises(ValueError, match="keyword_weight"):
        Retriever(conn, FAKE, RetrievalConfig(mode="hybrid", keyword_weight=-0.5))


def test_keyword_search_skips_wordings_that_do_not_apply(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    """A withdrawn wording is not matched and the others keep their order. (The statistics
    use the same date filter; scores aren't exposed, so that part is checked by reading.)"""
    searcher = Retriever(conn, FAKE, RetrievalConfig(mode="keyword"))
    query = "arbetstillstånd medianlönen"
    before = [(h.unit_id) for h in searcher.search(query, as_of=date(2026, 11, 20), k=10)]
    conn.execute("UPDATE unit_version SET withdrawn = true WHERE unit_id = 'sfs:2005:716/6kap/2§'")
    after = [h.unit_id for h in searcher.search(query, as_of=date(2026, 11, 20), k=10)]
    assert "sfs:2005:716/6kap/2§" in before and "sfs:2005:716/6kap/2§" not in after
    assert [u for u in before if u != "sfs:2005:716/6kap/2§"] == after[: len(before) - 1]


def item(
    item_id: str, question: str, expected, language: str = "en", expected_kind: str = "answered"
) -> GoldenItem:
    return GoldenItem(
        id=item_id,
        question=question,
        original_language=language,
        translation_of=None,
        type="lookup",
        as_of=date(2026, 11, 20),
        expected=tuple(tuple(g) for g in expected),
        review="draft",
        authority="law",
        expected_kind=expected_kind,
    )


def test_run_scores_indexed_items_and_explains_the_rest(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    existing = dict(conn.execute("SELECT id, document FROM unit").fetchall())
    items = [
        item("salary", "lönen medianlönen procent lönekravet", [["sfs:2005:716/6kap/2§"]]),
        item("oos", "asyl", []),
        item("web", "facket", [["web:tbd/union-statement"]]),
        item("put", "permanent", [["sfs:2005:716/5kap/5§"]]),  # not in the fixture excerpt
        item("typo", "x", [["sfs:2005:716/6kap/99§"]]),  # indexed law, no such section
    ]
    run = run_retrieval(items, retriever, existing, lambda d: units_applying_on(conn, d))
    assert [r.item.id for r in run.results] == ["salary"]
    assert run.results[0].ranks == (1,)
    assert set(run.skipped) == {
        "out of scope (no sources to retrieve)",
        "cites a Migrationsverket page not indexed yet",
    }
    assert run.unknown_units == {
        "put": ["sfs:2005:716/5kap/5§"],
        "typo": ["sfs:2005:716/6kap/99§"],
    }
    (all_items,) = [s for s in slices(run) if s.name == "all"]
    assert (all_items.n, all_items.recall_1) == (1, 1.0)


# --- regressions from the slice 4 code review (2026-11-22) -------------------------------------


def test_search_returns_k_units_even_when_many_chunks_belong_to_few_units(
    conn: psycopg.Connection,
) -> None:
    ingest(conn, FIXTURE, 20)
    build_chunks(conn, "fixed500")
    embed_chunks(conn, FAKE)
    retriever = Retriever(conn, FAKE, RetrievalConfig(strategy="fixed500"))
    applying = units_applying_on(conn, date(2026, 11, 20))
    hits = retriever.search("arbetstillstånd", as_of=date(2026, 11, 20), k=60)
    assert len(hits) == min(60, len(applying))


def test_pending_starts_are_hidden_and_pending_ends_still_apply(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    query = "lönen medianlönen procent lönekravet"
    s2 = "sfs:2005:716/6kap/2§"
    conn.execute("UPDATE unit_version SET pending = 'ends' WHERE unit_id = %s", (s2,))
    assert s2 in {h.unit_id for h in retriever.search(query, as_of=date(2026, 11, 20), k=50)}
    conn.execute("UPDATE unit_version SET pending = 'starts' WHERE unit_id = %s", (s2,))
    assert s2 not in {h.unit_id for h in retriever.search(query, as_of=date(2026, 11, 20), k=50)}


def test_a_placeholder_alternative_does_not_block_scoring(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    existing = dict(conn.execute("SELECT id, document FROM unit").fetchall())
    items = [
        item(
            "alt",
            "lönen medianlönen procent lönekravet",
            [["sfs:2005:716/6kap/2§", "web:tbd/salary"]],
        ),
        item("typo-with-page", "x", [["sfs:2005:716/6kap/99§"], ["web:tbd/x"]]),
    ]
    run = run_retrieval(items, retriever, existing, lambda d: units_applying_on(conn, d))
    assert [r.item.id for r in run.results] == ["alt"]
    assert run.unknown_units == {"typo-with-page": ["sfs:2005:716/6kap/99§"]}


def test_an_item_whose_wording_does_not_apply_on_its_date_is_skipped_not_missed(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    existing = dict(conn.execute("SELECT id, document FROM unit").fetchall())
    old = item("old", "lönen", [["sfs:2005:716/6kap/2§"]])
    old = GoldenItem(**{**old.__dict__, "as_of": date(2024, 1, 1)})  # before 2026-06-01
    run = run_retrieval([old], retriever, existing, lambda d: units_applying_on(conn, d))
    assert run.results == []
    assert list(run.skipped) == [
        "an expected wording does not apply on the item's as_of (history not rebuilt)"
    ]


def test_web_and_position_paper_ids_are_not_mistaken_for_golden_set_errors(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    existing = dict(conn.execute("SELECT id, document FROM unit").fetchall())
    existing["web:sv/arbeta-i-sverige#krav"] = "https://www.migrationsverket.se/arbeta"
    page = item("page", "x", [["web:sv/annan-sida#lon"]])
    run = run_retrieval([page], retriever, existing, lambda d: units_applying_on(conn, d))
    assert run.unknown_units == {}
    assert list(run.skipped) == ["cites a source type not indexed yet"]


def test_results_are_sliced_by_authority(conn: psycopg.Connection, retriever: Retriever) -> None:
    existing = dict(conn.execute("SELECT id, document FROM unit").fetchall())
    run = run_retrieval(
        [item("salary", "lönen medianlönen", [["sfs:2005:716/6kap/2§"]])],
        retriever,
        existing,
        lambda d: units_applying_on(conn, d),
    )
    assert "authority: law" in {s.name for s in slices(run)}


def test_interleaving_keeps_law_in_the_results_when_pages_match_better(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    from permitnav.corpus.store import ingest_page
    from permitnav.parsing.webpage import parse_page
    from tests.test_webpage import FIXTURE as PAGE
    from tests.test_webpage import SV, raw_page

    ingest_page(conn, raw_page(PAGE, 20), parse_page(PAGE, SV))
    build_chunks(conn, "structure")
    embed_chunks(conn, FAKE)
    query = "arbetstillstånd lönekravet månadslön kronor försäkringar"
    mixed = retriever.search(query, as_of=date(2026, 11, 21), k=4)
    kinds = [h.authority for h in mixed]
    assert "web_page" in kinds and "law" in kinds
    assert kinds[0] != kinds[1]  # alternating
    flat = Retriever(conn, FAKE, RetrievalConfig(mix="none")).search(
        query, as_of=date(2026, 11, 21), k=4
    )
    assert len(flat) == 4


def test_identical_sections_appear_once_and_count_for_each_other(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    from permitnav.corpus.store import ingest_page
    from permitnav.parsing.webpage import parse_page
    from permitnav.retrieval.retriever import units_with_same_text
    from tests.test_webpage import FIXTURE as PAGE
    from tests.test_webpage import SV, raw_page

    copy_url = SV.replace("/anstalld.html", "/artist.html")
    ingest_page(conn, raw_page(PAGE, 20), parse_page(PAGE, SV))
    ingest_page(conn, raw_page(PAGE, 20, url=copy_url), parse_page(PAGE, copy_url))
    build_chunks(conn, "structure")
    embed_chunks(conn, FAKE)
    hits = retriever.search(
        "fackförbund erbjudandet anställning yttra", as_of=date(2026, 11, 21), k=10
    )
    anchor = "#fackforbundetfarmojlighetattyttrasig"
    assert len([h for h in hits if h.unit_id.endswith(anchor)]) == 1  # the copy takes no slot
    original = "web:sv/du-vill-ansoka/arbeta/anstalld-eller-egen-foretagare/anstalld" + anchor
    copy = original.replace("/anstalld#", "/artist#")
    assert units_with_same_text(conn, original, date(2026, 11, 21)) == {copy}


def test_source_types_outside_the_named_groups_can_still_be_found(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    conn.execute("UPDATE unit SET source_type = 'ruling' WHERE id = 'sfs:2005:716/6kap/2§'")
    hits = retriever.search("lönen medianlönen procent lönekravet", as_of=date(2026, 11, 20), k=5)
    assert "sfs:2005:716/6kap/2§" in {h.unit_id for h in hits}


def test_a_mistyped_page_section_is_a_golden_set_error(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    from permitnav.corpus.store import ingest_page
    from permitnav.parsing.webpage import parse_page
    from tests.test_webpage import BASE, SV, raw_page
    from tests.test_webpage import FIXTURE as PAGE

    ingest_page(conn, raw_page(PAGE, 20), parse_page(PAGE, SV))
    existing = dict(conn.execute("SELECT id, document FROM unit").fetchall())
    typo = item("typo", "x", [[f"{BASE}#lonekrav"]])
    run = run_retrieval([typo], retriever, existing, lambda d: units_applying_on(conn, d))
    assert run.unknown_units == {"typo": [f"{BASE}#lonekrav"]}


def test_near_duplicate_page_variants_take_one_slot(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    from permitnav.corpus.store import ingest_page
    from permitnav.parsing.webpage import parse_page
    from tests.test_webpage import FIXTURE as PAGE
    from tests.test_webpage import SV, raw_page

    # The artist page: the same sections with a word changed, so not identical text.
    artist_url = SV.replace("/anstalld.html", "/artist.html")
    artist = PAGE.replace("fackförbund", "fackförbund för artister")
    ingest_page(conn, raw_page(PAGE, 20), parse_page(PAGE, SV))
    ingest_page(conn, raw_page(artist, 20, url=artist_url), parse_page(artist, artist_url))
    build_chunks(conn, "structure")
    embed_chunks(conn, FAKE)
    query = "fackförbund erbjudandet anställning yttra"
    anchor = "#fackforbundetfarmojlighetattyttrasig"

    def pages(config: RetrievalConfig, question: str = query) -> list[str]:
        hits = Retriever(conn, FAKE, config).search(question, as_of=date(2026, 11, 21), k=10)
        return [h.unit_id.split("/")[-1] for h in hits if h.unit_id.endswith(anchor)]

    assert sorted(pages(RetrievalConfig(collapse_variants=False))) == [
        "anstalld" + anchor,
        "artist" + anchor,
    ]
    assert pages(RetrievalConfig()) == ["anstalld" + anchor]  # the general page
    assert pages(RetrievalConfig(), "Jag är artist. " + query) == ["artist" + anchor]


def test_the_general_page_is_shown_even_when_only_siblings_were_among_the_candidates(
    conn: psycopg.Connection,
) -> None:
    """Variants of a section score almost alike, so which one makes the candidates is chance:
    a question about an ordinary permit was shown the researchers' page's family section."""
    from permitnav.corpus.store import ingest_page
    from permitnav.parsing.webpage import parse_page
    from tests.test_webpage import FIXTURE as PAGE
    from tests.test_webpage import SV, raw_page

    ingest_page(conn, raw_page(PAGE, 20), parse_page(PAGE, SV))
    # Three sibling pages whose union section is a word shorter, so it scores a little higher.
    wording = "till det fackförbund som är aktuellt"
    shorter = {
        "sjoman": "till det fackförbund som är",
        "forskare": "till fackförbund som är aktuellt",
        "ict-tillstand": "till det fackförbund som aktuellt",
    }
    assert wording in PAGE
    for slug, text in shorter.items():
        url = SV.replace("/anstalld.html", f"/{slug}.html")
        page = PAGE.replace(wording, text)
        ingest_page(conn, raw_page(page, 20, url=url), parse_page(page, url))
    build_chunks(conn, "structure")
    embed_chunks(conn, FAKE)
    anchor = "#fackforbundetfarmojlighetattyttrasig"
    question = "arbetsgivaren skickar erbjudandet fackförbund"

    def top(config: RetrievalConfig) -> tuple[str, float]:
        (hit,) = Retriever(conn, FAKE, config).search(question, as_of=date(2026, 11, 21), k=1)
        return hit.unit_id.split("/")[-1], hit.score

    # The three siblings are the only candidates (k=1 looks at three), each a little better
    # than the general page's section, which is looked up and shown at what was found.
    found, best = top(RetrievalConfig(collapse_variants=False))
    assert found != "anstalld" + anchor
    shown, score = top(RetrievalConfig())
    assert shown == "anstalld" + anchor
    assert score == best  # the slot keeps the score of what the search found


def test_rulings_complement_the_results_in_one_last_slot(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    conn.execute("UPDATE unit SET source_type = 'ruling' WHERE id = 'sfs:2005:716/6kap/2§'")
    query = "lönen medianlönen procent lönekravet"
    hits = retriever.search(query, as_of=date(2026, 11, 20), k=4)
    assert [h.unit_id for h in hits][-1] == "sfs:2005:716/6kap/2§"  # best match, placed last
    assert len(hits) == 4
    deeper = retriever.search(query, as_of=date(2026, 11, 20), k=10)
    assert [h.unit_id for h in deeper].index("sfs:2005:716/6kap/2§") == 7  # same rank 8 at k=10
    shared = Retriever(conn, FAKE, RetrievalConfig(other_slots=None))
    first = shared.search(query, as_of=date(2026, 11, 20), k=4)[0]
    assert first.unit_id == "sfs:2005:716/6kap/2§"  # an equal share puts it first


def test_a_ruling_never_takes_the_place_of_a_section_the_question_names(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    conn.execute("UPDATE unit SET source_type = 'ruling' WHERE id = 'sfs:2005:716/6kap/2§'")
    hits = retriever.search(
        "6 kap. 1, 3 och 4 §§ utlänningslagen lönen medianlönen", date(2026, 11, 20), k=3
    )
    assert [h.unit_id for h in hits] == [
        "sfs:2005:716/6kap/1§",
        "sfs:2005:716/6kap/3§",
        "sfs:2005:716/6kap/4§",
    ]


@pytest.mark.db
def test_another_kind_of_source_does_not_shift_how_the_law_is_ranked(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    """Each group's BM25 uses its own collection's statistics (slice 5): position papers full
    of "arbetstillstånd" made it rarer in the law's eyes and reordered law sections."""
    from permitnav.corpus.store import ingest_position_paper
    from permitnav.parsing.types import ParsedUnit
    from permitnav.sources.raw import RawFetch

    searcher = Retriever(conn, FAKE, RetrievalConfig(mode="keyword"))

    def ranking() -> list[str]:  # the law sections, in the order the search ranks them
        hits = searcher.search(
            "arbetstillstånd medianlönen anställningsavtal", as_of=date(2026, 11, 20), k=10
        )
        return [h.unit_id for h in hits if h.unit_id.startswith("sfs:")]

    before = ranking()
    papers = [
        ParsedUnit(
            unit_id=f"rs:RS/900/2026/{i}",
            source_type="position_paper",
            authority="position_paper",
            language="sv",
            document="rs:RS/900/2026",
            heading=f"RS/900/2026 {i}",
            url="https://lifos/x",
            text="Arbetstillstånd och anställningsavtal. " * 40,
            valid_from=date(2026, 1, 1),
        )  # fmt: skip
        for i in range(30)
    ]
    raw = RawFetch("lifos", "https://lifos/pdf", datetime(2026, 11, 20, tzinfo=UTC), b"%PDF",
                   "h", 200)  # fmt: skip
    ingest_position_paper(conn, raw, papers, "rs:RS/900/2026")
    build_chunks(conn, "structure")
    embed_chunks(conn, FAKE)
    after = ranking()  # a paper may now take the "other" slot, so one law section can drop off
    assert len(after) >= len(before) - 1 and after == before[: len(after)]


def _papers(conn: psycopg.Connection, texts: dict[str, str]) -> None:
    from permitnav.corpus.store import ingest_position_paper
    from permitnav.parsing.types import ParsedUnit
    from permitnav.sources.raw import RawFetch

    units = [
        ParsedUnit(
            unit_id=f"rs:RS/900/2026/{n}",
            source_type="position_paper",
            authority="position_paper",
            language="sv",
            document="rs:RS/900/2026",
            heading=f"RS/900/2026 {n}",
            url="https://lifos/x",
            text=text,
            valid_from=date(2026, 1, 1),
        )  # fmt: skip
        for n, text in texts.items()
    ]
    raw = RawFetch("lifos", "https://lifos/pdf", datetime(2026, 11, 20, tzinfo=UTC), b"%PDF",
                   "h", 200)  # fmt: skip
    ingest_position_paper(conn, raw, units, "rs:RS/900/2026")
    build_chunks(conn, "structure")
    embed_chunks(conn, FAKE)


QUERY = "lönen medianlönen procent lönekravet"


@pytest.mark.db
def test_position_papers_can_have_a_slot_of_their_own(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    _papers(conn, {"1": "Lönen och lönekravet: medianlönen i procent."})
    shared = Retriever(conn, FAKE, RetrievalConfig(mode="keyword"))
    own = Retriever(conn, FAKE, RetrievalConfig(mode="keyword", paper_slots=1, paper_rank=2))
    as_of = date(2026, 11, 20)
    assert [h.unit_id for h in own.search(QUERY, as_of=as_of, k=5)][1] == "rs:RS/900/2026/1"
    # without its own slot, a paper only gets the "other" slot, after the law found
    found = [h.unit_id for h in shared.search(QUERY, as_of=as_of, k=5)]
    assert found[:2] == ["sfs:2005:716/6kap/2§", "sfs:2005:716/6kap/9§"]


@pytest.mark.db
def test_following_the_law_prefers_the_paper_that_cites_it(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    _papers(conn, {
        "1": "Lönen, medianlönen, procent och lönekravet. " * 5,  # closer, cites nothing
        "2": "Lönen bedöms enligt 6 kap. 2 § utlänningslagen.",  # cites the top law hit
    })  # fmt: skip
    as_of = date(2026, 11, 20)
    plain = Retriever(conn, FAKE, RetrievalConfig(mode="keyword", paper_slots=1, paper_rank=2))
    follow = Retriever(
        conn,
        FAKE,
        RetrievalConfig(mode="keyword", paper_slots=1, paper_rank=2, paper_follow_law=3),
    )
    assert plain.search(QUERY, as_of=as_of, k=5)[1].unit_id == "rs:RS/900/2026/1"
    assert follow.search(QUERY, as_of=as_of, k=5)[1].unit_id == "rs:RS/900/2026/2"


# --- a law section found through one of its numbered points ------------------------------

SALARY = "sfs:2005:716/6kap/2§"
DAY = date(2026, 11, 20)


def _a_point(conn: psycopg.Connection) -> str:
    """The body of the last point of the salary section's wording in force."""
    from permitnav.corpus.indexing import build_points

    assert build_points(conn) > 0
    embed_chunks(conn, FAKE)
    row = conn.execute(
        "SELECT c.text FROM chunk c JOIN unit_version v ON v.id = c.version_id"
        " WHERE c.kind = 'point' AND v.unit_id = %s AND v.valid_from <= %s"
        " AND (v.valid_to IS NULL OR v.valid_to > %s) ORDER BY c.ordinal DESC LIMIT 1",
        (SALARY, DAY, DAY),
    ).fetchone()
    assert row is not None
    return row[0].split("\n\n", 1)[1]


@pytest.mark.parametrize("mode", ["vector", "keyword", "hybrid"])
def test_a_section_is_found_through_its_point_and_given_as_the_section(
    conn: psycopg.Connection, retriever: Retriever, mode: str
) -> None:
    point = _a_point(conn)
    weight = 0.5 if mode == "hybrid" else 0.0

    def search(points: bool) -> dict[str, Hit]:
        config = RetrievalConfig(mode=mode, points=points, keyword_weight=weight)
        hits = Retriever(conn, FAKE, config).search(point, as_of=DAY, k=50)
        assert len({h.unit_id for h in hits}) == len(hits)  # each section once, as before
        return {h.unit_id: h for h in hits}

    without, found = search(False), search(True)
    # The point's own words match the point better than the whole section.
    assert found[SALARY].score > without[SALARY].score
    # What is given on is the section: its unit, its wording, its own text, never the point.
    assert found[SALARY].text == without[SALARY].text != f"{found[SALARY].heading}\n\n{point}"
    assert found[SALARY].version_id == without[SALARY].version_id
    assert not found[SALARY].via_description
    assert found[SALARY].via_point and not without[SALARY].via_point
    if mode == "vector":  # by meaning nothing is found worse for it (by words, the chunk
        # that matches the words best speaks for its section, whatever its score by meaning)
        assert all(found[unit].score >= hit.score - 1e-9 for unit, hit in without.items())


def test_a_translation_is_scored_against_a_sections_points_too(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    """As the question's own score is, or the relevance floor compares unlike things
    (XIA-139)."""
    from tests.test_translate import Dictionary

    point = _a_point(conn)

    def scored(points: bool) -> Hit:
        config = RetrievalConfig(
            mode="hybrid", points=points, translate=True, keyword_weight=0.5,
            translated_page_weight=1.0,
        )  # fmt: skip
        searcher = Retriever(conn, FAKE, config, Dictionary({"wage?": point}))
        return {h.unit_id: h for h in searcher.search("wage?", as_of=DAY, k=50)}[SALARY]

    config = RetrievalConfig(mode="vector", points=True)
    own = Retriever(conn, FAKE, config).search(point, as_of=DAY, k=50)
    expected = next(h.score for h in own if h.unit_id == SALARY)
    assert scored(True).translated_score == pytest.approx(expected)
    assert (scored(False).translated_score or 0.0) < expected


def test_points_are_ignored_unless_asked_for_and_by_a_lookup_of_named_sections(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    before = retriever.search("heltäckande sjukförsäkring", as_of=DAY, k=50)
    point = _a_point(conn)
    after = retriever.search("heltäckande sjukförsäkring", as_of=DAY, k=50)
    assert [(h.unit_id, h.chunk_id, h.score) for h in after] == [
        (h.unit_id, h.chunk_id, h.score) for h in before
    ]
    # A section the question names is looked up whole: its score is the section's.
    searcher = Retriever(conn, FAKE, RetrievalConfig(mode="hybrid", points=True))
    named = searcher.search(f"6 kap. 2 § utlänningslagen {point}", as_of=DAY)[0]
    whole = Retriever(conn, FAKE, RetrievalConfig(mode="hybrid")).search(
        f"6 kap. 2 § utlänningslagen {point}", as_of=DAY
    )[0]
    assert named.unit_id == whole.unit_id == SALARY and named.chunk_id == whole.chunk_id


def test_a_point_of_a_long_section_gives_the_piece_that_holds_it(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    point = _a_point(conn)
    version, heading, config = conn.execute(
        "SELECT v.id, u.heading, c.ts_config::text FROM unit_version v JOIN unit u"
        " ON u.id = v.unit_id JOIN chunk c ON c.version_id = v.id AND c.kind = 'text'"
        " AND c.strategy = 'structure' WHERE v.unit_id = %s AND v.valid_from <= %s"
        " AND (v.valid_to IS NULL OR v.valid_to > %s)",
        (SALARY, DAY, DAY),
    ).fetchone()  # type: ignore[misc]
    # The section as two pieces, as a long one is stored; the point is in the second.
    conn.execute(
        "DELETE FROM chunk_embedding_bge_m3 WHERE chunk_id IN (SELECT id FROM chunk"
        " WHERE version_id = %s AND kind = 'text' AND strategy = 'structure')",
        (version,),
    )
    conn.execute(
        "DELETE FROM chunk WHERE version_id = %s AND kind = 'text' AND strategy = 'structure'",
        (version,),
    )
    pieces = [
        f"{heading}\n\nEtt första stycke om något annat.",
        f"{heading}\n\nEtt andra stycke.\n\n{point}",
        f"{heading}\n\na) en underpunkt som hamnade i nästa del.",
    ]
    # The point runs over two pieces (its sub-point is in the third), and the unit's heading
    # was renamed after the chunks were made: the piece is still found, by the point's first
    # paragraph under the chunk's own heading line.
    conn.execute(
        "UPDATE chunk SET text = text || %s WHERE kind = 'point' AND version_id = %s AND text = %s",
        ("\n\na) en underpunkt som hamnade i nästa del.", version, f"{heading}\n\n{point}"),
    )
    conn.execute("UPDATE unit SET heading = 'Ett nytt kapitelnamn, 2 §' WHERE id = %s", (SALARY,))
    for ordinal, piece in enumerate(pieces):
        conn.execute(
            "INSERT INTO chunk (version_id, strategy, ordinal, text, ts_config)"
            " VALUES (%s, 'structure', %s, %s, %s::regconfig)",
            (version, ordinal, piece, config),
        )
    embed_chunks(conn, FAKE)
    searcher = Retriever(conn, FAKE, RetrievalConfig(mode="vector", points=True))
    hit = next(h for h in searcher.search(point, as_of=DAY, k=50) if h.unit_id == SALARY)
    kind = conn.execute("SELECT kind FROM chunk WHERE id = %s", (hit.chunk_id,)).fetchone()
    assert kind == ("point",)  # found through the point …
    assert hit.text == pieces[1]  # … and given as the piece of the section that holds it


def test_a_clear_lead_by_meaning_is_kept_within_the_first_two() -> None:
    from permitnav.retrieval.retriever import keep_clear_lead

    def hit(unit: str, score: float) -> Hit:
        now = datetime(2026, 11, 20, tzinfo=UTC)
        return Hit(unit, 1, 1, "t", score, "law", "h", "u", None, None, now, f"hash-{unit}")

    a, b, c, d = hit("A", 0.60), hit("B", 0.57), hit("C", 0.50), hit("D", 0.40)
    ids = lambda hits: [h.unit_id for h in hits]  # noqa: E731
    # Fourth after fusion with a clear lead: moved to second, the others in their order.
    assert ids(keep_clear_lead([a, b, c, d], [c, d, b, a], 0.02)) == ["C", "A", "D", "B"]
    # Missed by the fusion altogether (the word ranking's candidates filled it): the same.
    assert ids(keep_clear_lead([a, b], [c, d], 0.02)) == ["C", "A", "D"]
    assert ids(keep_clear_lead([a, b], [], 0.02)) == ["A"]
    # Already among the first two, a lead that is not clear, or nothing to lead: untouched.
    for by_meaning, fused in (([a, b, c], [c, a, b]), ([a, b, c], [a, c, b])):
        assert keep_clear_lead(by_meaning, fused, 0.02) == fused
    assert keep_clear_lead([a, b, c, d], [c, d, b, a], 0.04) == [c, d, b, a]
    assert keep_clear_lead([a], [c, d], 0.02) == [c, d]
    # A copy with the same text counts as the section itself.
    twin = dataclasses.replace(a, unit_id="A2")
    assert keep_clear_lead([a, b], [twin, c], 0.02) == [twin, c]


def test_the_lead_rule_is_the_laws_only_and_off_unless_set(
    conn: psycopg.Connection, retriever: Retriever
) -> None:
    question = "lönen medianlönen procent lönekravet"

    def units(lead: float) -> list[str]:
        config = RetrievalConfig(mode="hybrid", keyword_weight=0.5, meaning_lead=lead)
        return [h.unit_id for h in Retriever(conn, FAKE, config).search(question, as_of=DAY, k=8)]

    assert units(0.0) == units(5.0)  # a lead nothing has: as without the rule
    by_meaning = Retriever(conn, FAKE, RetrievalConfig(mode="vector", mix="none")).search(
        question, as_of=DAY, k=1
    )[0]
    law = [u for u in units(1e-9) if u.startswith("sfs:")]
    assert by_meaning.unit_id in law[:2]
    with pytest.raises(ValueError, match="meaning_lead"):
        Retriever(conn, FAKE, RetrievalConfig(meaning_lead=-0.1))


def test_the_lead_rule_is_for_the_first_search_and_the_questions_own_ranking(
    conn: psycopg.Connection, retriever: Retriever, monkeypatch: pytest.MonkeyPatch
) -> None:
    from permitnav.retrieval import retriever as module

    calls: list[int] = []
    real = module.keep_clear_lead

    def counted(by_meaning: list[Hit], fused: list[Hit], lead: float) -> list[Hit]:
        calls.append(len(fused))
        return real(by_meaning, fused, lead)

    monkeypatch.setattr(module, "keep_clear_lead", counted)
    question = "lönen medianlönen procent lönekravet"
    config = RetrievalConfig(mode="hybrid", keyword_weight=0.5, meaning_lead=0.02)
    searcher = Retriever(conn, FAKE, config)
    searcher.search(question, as_of=DAY, k=8)
    assert len(calls) == 1  # once: for the law, not for the pages or the other sources
    # A tool's search with a query a model wrote ranks as it did before the rule.
    searcher.search_types(question, DAY, 3, ("statute", "transitional"))
    assert len(calls) == 1
    # A law ranking ordered by another vector (the translated question's) has no lead that
    # the hits' scores could measure: the rule stays out of it.
    vector = searcher._embed(question)
    law = ("statute", "transitional")
    searcher._ranking((question, question), vector, DAY, 8, law, False, vector, keep_lead=True)
    assert len(calls) == 1
    searcher._ranking((question, question), vector, DAY, 8, law, False, None, keep_lead=True)
    assert len(calls) == 2


def test_the_trace_says_what_points_and_the_lead_rule_did_to_a_search(
    conn: psycopg.Connection, retriever: Retriever, spans
) -> None:
    point = _a_point(conn)
    config = RetrievalConfig(mode="hybrid", keyword_weight=0.5, points=True, meaning_lead=0.02)
    hits = Retriever(conn, FAKE, config).search(point, as_of=DAY, k=8)
    (span,) = [s for s in spans.get_finished_spans() if s.name == "retrieve"]
    attributes = dict(span.attributes or {})
    assert attributes["permitnav.points"] is True
    assert attributes["permitnav.meaning_lead"] == 0.02
    assert attributes["permitnav.point_hits"] == sum(1 for h in hits if h.via_point) >= 1
    assert attributes["permitnav.lead_kept"] in (True, False)
    assert point not in str(attributes)  # counts and ids, never text


def test_a_negative_lead_is_refused_before_any_model_is_loaded() -> None:
    from permitnav import cli

    with pytest.raises(SystemExit, match="--meaning-lead must be at least 0"):
        cli.main(["eval", "--meaning-lead", "-0.02"])
    with pytest.raises(SystemExit, match="--meaning-lead must be at least 0"):
        cli.main(["eval", "--mode", "vector", "--meaning-lead", "-1"])


class _Seen(FakeEmbedder):
    """The fake embedder, keeping the texts it was asked to embed as questions."""

    def __init__(self) -> None:
        super().__init__(dims=1024, model_id="BAAI/bge-m3")
        self.queries: list[str] = []

    def embed_query(self, text: str) -> list[float]:
        self.queries.append(text)
        return super().embed_query(text)


def test_search_adds_the_term_a_question_implies_but_a_tools_search_does_not(
    conn: psycopg.Connection,
) -> None:
    ingest(conn, FIXTURE, 20)
    build_chunks(conn, "structure")
    embed_chunks(conn, FAKE)
    seen = _Seen()
    retriever = Retriever(conn, seen)
    question = "Får jag behålla mitt gamla medborgarskap om jag blir svensk?"
    retriever.search(question, as_of=date(2026, 11, 20))
    assert seen.queries == [f"{question} (dubbelt medborgarskap)"]
    retriever.search_types(question, date(2026, 11, 20), 5, ("statute",))
    assert seen.queries[-1] == question
