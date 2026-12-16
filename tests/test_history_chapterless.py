"""Older wordings of a statute without chapters (the Citizenship Act, 2001:82): its acts
print no chapter headings, and SFS 2026:447 renumbered 12 § as 11 c § with no footnote
saying so, only the register ("nuvarande 12 § betecknas 11 c §")."""

from __future__ import annotations

from datetime import UTC, date, datetime

import psycopg
import pytest

from permitnav.corpus.history import Statute, needed_acts, rebuild_history
from permitnav.parsing.sfs_act import ActSection, ParsedAct, parse_act
from permitnav.parsing.sfsr import amended_points, parse_scope, renumbered

# Laid out like SFS 2026:447: the enacting clause, sections without chapter headings, a
# renumbered section printed without a footnote, and (as SFS 2024:423 does) one of the
# statute's transitional points amended after the last section, with no heading.
AMENDING = """Lag
om ändring i lagen (2001:82) om svenskt medborgarskap
Enligt riksdagens beslut1 föreskrivs i fråga om lagen (2001:82)
dels att 13 § ska upphöra att gälla,
dels att nuvarande 12 § ska betecknas 11 c §,
dels att 11 och den nya 11 c §§ ska ha följande lydelse,
dels att det ska införas en ny paragraf, 12 §, av följande lydelse.
11 §2    En utlänning som har fyllt arton år kan efter ansökan beviljas svenskt
medborgarskap om han eller hon har
1. styrkt sin identitet, och
2. hemvist här i landet sedan åtta år.
11 c §    Om kraven i 11 § inte är uppfyllda får sökanden ändå naturaliseras om
det finns särskilda skäl.
12 §    Ett utländskt barn kan efter ansökan beviljas svenskt medborgarskap.
4.3    Den som har förlorat sitt svenska medborgarskap återfår detta efter
anmälan.
Denna lag träder i kraft den 6 juni 2026.
1 Prop. 2025/26:175, bet. 2025/26:SfU28, rskr. 2025/26:237.
2 Senaste lydelse 2005:722.
3 Senaste lydelse 2024:423."""

# The printed SFS of 2001: each section number on a line of its own, an ordinance whose
# first section opens "Denna förordning …", numbered items that start with a capital, and
# (as SFS 2014:532 prints its fee table) text after the signature.
PRINTED = """Medborgarskapsförordning;
utfärdad den 10 maj 2001.
Regeringen föreskriver följande.
1 §
Denna förordning innehåller bestämmelser om tillämpning av lagen
(2001:82) om svenskt medborgarskap.
2 §
Migrationsverket ska underrätta
1. Skatteverket, och
2. Länsstyrelsen i Stockholms län.
3 §
Avgift tas ut enligt följande:
Avgift ska inte tas ut av den som är statslös.
Denna förordning träder i kraft den 1 juli 2001.
På regeringens vägnar
ULF ANDERSSON
(Justitiedepartementet)
Ärendeslag Avgift
Ansökan om naturalisation 1 500 kronor"""


def test_an_act_without_chapters_gives_its_sections_with_chapter_empty() -> None:
    act = parse_act([AMENDING], "2026:447", chapterless=True, points=frozenset({4}))
    sections = {s.section: s for s in act.sections}
    assert list(sections) == ["11", "11 c", "12"]
    assert all(s.chapter == "" for s in act.sections)
    assert sections["11"].previous == "2005:722"
    assert sections["11"].unit_suffix() == "11§"
    assert sections["11 c"].unit_suffix() == "11c§"
    assert sections["11 c"].footnote == "" and sections["11 c"].previous is None
    # the amended transitional point is not part of 12 §
    assert (
        sections["12"].text
        == "Ett utländskt barn kan efter ansökan beviljas svenskt medborgarskap."
    )
    assert not act.displaced
    assert act.warnings == ["body ended at transitional point 4"]


def test_only_a_point_the_register_names_ends_the_body() -> None:
    page = (
        "dels att 5 § ska ha följande lydelse.\n"
        "5 §    Migrationsverket ska underrätta\n"
        "1. Skatteverket, och\n"
        "2. Länsstyrelsen i Stockholms län.\n"
        "1.2    Den som har anmält före ikraftträdandet prövas enligt äldre föreskrifter.\n"
        "Denna förordning träder i kraft den 1 juli 2026."
    )
    (named,) = parse_act([page], "2026:1", chapterless=True, points=frozenset({1})).sections
    assert named.text.endswith("2. Länsstyrelsen i Stockholms län.")  # point 1 cut off
    (unnamed,) = parse_act([page], "2026:1", chapterless=True).sections
    assert "Länsstyrelsen" in unnamed.text  # a capitalised "2." is an item, never guessed


def test_the_printed_sfs_puts_each_section_number_on_a_line_of_its_own() -> None:
    act = parse_act([PRINTED], "2001:218", chapterless=True)
    sections = {s.section: s for s in act.sections}
    assert list(sections) == ["1", "2", "3"]
    assert sections["1"].text.startswith("Denna förordning innehåller")  # not the end
    assert sections["2"].text.split("\n\n")[1:] == [
        "1. Skatteverket, och",
        "2. Länsstyrelsen i Stockholms län.",
    ]  # a capitalised "2." continues the list: not a transitional point
    assert act.displaced  # the fee table printed after the signature


def test_the_register_gives_scope_and_renumberings_without_chapters() -> None:
    scope = (
        "upph. 7, 9, 13 §§, p 4 ikrafttr.- och övergångsbest.; nuvarande 12 § betecknas 11 c §;"
        " ändr. 11, den nya 11 c §§; nya 12, 12 a §§"
    )
    items = parse_scope(scope, chapterless=True)
    assert [(i.op, i.chapter, i.first) for i in items] == [
        ("upph", "", "7"), ("upph", "", "9"), ("upph", "", "13"),
        ("ändr", "", "11"), ("ändr", "", "11 c"),
        ("ny", "", "12"), ("ny", "", "12 a"),
    ]  # fmt: skip
    assert parse_scope(scope) == []  # read as chaptered, no chapter is named: nothing
    assert amended_points(scope) == {4}
    assert renumbered(scope) == {"11 c": "12"}
    assert renumbered("nuvarande 1, 2, 3 §§ betecknas 2, 3, 4 §§") == {
        "2": "1", "3": "2", "4": "3",
    }  # fmt: skip
    assert renumbered("nuvarande 1, 2 §§ betecknas 3 §") == {}  # not guessed
    # SFS 2014:481: a heading moved before the new 2 and 4 §§ changes neither section
    moved = "ändr. 6 §, p 4 övergångsbest., sätts närmast före nya 2 resp. nya 4 §; nya 1 §"
    assert [(i.op, i.first) for i in parse_scope(moved, chapterless=True)] == [
        ("ändr", "6"), ("ny", "1"),
    ]  # fmt: skip


# --- the walk back ----------------------------------------------------------------------

STATUTE = Statute("2001:82", date(2001, 7, 1), "Lag", chapterless=True)
SEEN = datetime(2026, 12, 16, tzinfo=UTC)
SCOPE_447 = (
    "upph. 13 §; nuvarande 12 § betecknas 11 c §; ändr. 11, den nya 11 c, 20 §§; nya 12, 13 §§"
)


def section(number: str, text: str, previous: str | None = None) -> ActSection:
    footnote = f"Senaste lydelse {previous}." if previous else ""
    return ActSection("", number, text, footnote=footnote, previous=previous)


def acts(fee_table_apart: bool = False) -> dict[str, ParsedAct]:
    enacted = ParsedAct(
        "2001:82",
        [
            section("11", "Krav 2001."),
            section("12", "Gift eller sambo med en svensk medborgare 2001."),
            section("13", "Barnen i beslutet 2001."),
            section("20", "Avgift tas ut enligt följande:\n\nAvgift ska inte tas ut av vissa."),
        ],
        displaced=fee_table_apart,
    )
    return {
        "2001:82": enacted,
        "2026:447": ParsedAct(
            "2026:447",
            [
                section("11", "Krav 2026."),
                section("11 c", "Särskilda skäl 2026."),
                section("12", "Barn 2026."),
                section("13", "Språk 2026."),
                section("20", "Avgift 2026."),
            ],
        ),
    }


@pytest.fixture
def corpus(conn: psycopg.Connection) -> psycopg.Connection:
    """Today's wordings as the consolidated text gives them, all from 2026:447."""
    download = _download(conn, "riksdagen", "https://data.riksdagen.se/x")
    for number in ("11", "11c", "12", "13", "20"):
        unit_id = f"sfs:2001:82/{number}§"
        conn.execute(
            "INSERT INTO unit (id, source_type, authority, language, document, heading, url)"
            " VALUES (%s, 'statute', 'law', 'sv', 'sfs:2001:82', %s, 'u')",
            (unit_id, f"{number} §"),
        )
        conn.execute(
            "INSERT INTO unit_version (unit_id, text, text_hash, time_basis, valid_from,"
            " amended_by, observed_from, download_id)"
            " VALUES (%s, 'idag', 'h', 'valid', '2026-06-06', '2026:447', %s, %s)",
            (unit_id, SEEN, download),
        )
    return conn


def _download(conn: psycopg.Connection, source: str, url: str) -> int:
    row = conn.execute(
        "INSERT INTO download (source, url, fetched_at, content_hash, storage_path, http_status)"
        " VALUES (%s, %s, now(), 'h', 'p', 200) RETURNING id",
        (source, url),
    ).fetchone()
    assert row is not None
    return row[0]


def rebuild(conn: psycopg.Connection, parsed: dict[str, ParsedAct]):
    downloads = {sfs: _download(conn, "sfs-act", f"https://sfs/{sfs}") for sfs in parsed}
    return rebuild_history(
        conn,
        STATUTE,
        parsed,
        {"2026:447": date(2026, 6, 6)},
        {"2026:447": "Lag"},
        downloads,
        SEEN,
        {"2026:447": parse_scope(SCOPE_447, chapterless=True)},
        renumbered={"2026:447": renumbered(SCOPE_447)},
    )


def wordings(conn: psycopg.Connection, number: str) -> list[tuple]:
    return conn.execute(
        "SELECT valid_from, valid_to, amended_by, text FROM unit_version"
        " WHERE unit_id = %s AND text <> 'idag' AND NOT withdrawn ORDER BY valid_from",
        (f"sfs:2001:82/{number}§",),
    ).fetchall()


@pytest.mark.db
def test_the_waiver_before_6_june_2026_is_kept_under_its_number_then(corpus) -> None:
    """11 c § was 12 § until 2026:447: its wording before is the 2001 waiver, stored under
    12 §, which until 6 June 2026 is what "12 §" meant. Today's 12 § (on children) is new
    in 2026:447 at a number that existed, so the register gives it the same wording before."""
    report = rebuild(corpus, acts())
    before = (date(2001, 7, 1), date(2026, 6, 6), None,
              "Gift eller sambo med en svensk medborgare 2001.")  # fmt: skip
    assert wordings(corpus, "12") == [before]
    assert wordings(corpus, "11c") == []
    assert wordings(corpus, "13") == [
        (date(2001, 7, 1), date(2026, 6, 6), None, "Barnen i beslutet 2001."),
    ]
    assert wordings(corpus, "11") == [(date(2001, 7, 1), date(2026, 6, 6), None, "Krav 2001.")]
    assert report.units_created == 0  # 12 § is a unit already
    assert report.unchanged == 1  # the two walks into 12 § agree


@pytest.mark.db
def test_a_wording_whose_table_was_printed_apart_is_not_stored(corpus) -> None:
    report = rebuild(corpus, acts(fee_table_apart=True))
    assert wordings(corpus, "20") == []
    assert report.stops["a table printed apart from its section"] == 1
    assert wordings(corpus, "11") != []  # the act's other sections are still read


def test_the_acts_planned_follow_a_renumbering_the_register_gives() -> None:
    later = {"2026:447": ParsedAct("2026:447", [section("11 c", "Särskilda skäl 2026.")])}
    scopes = {
        "2026:447": parse_scope(SCOPE_447, chapterless=True),
        "2014:481": parse_scope("ändr. 12 §", chapterless=True),
    }
    in_force = {"2026:447": date(2026, 6, 6), "2014:481": date(2015, 4, 1)}
    missing = needed_acts(
        "2001:82", later, in_force, scopes, renumbered={"2026:447": renumbered(SCOPE_447)}
    )
    assert "2014:481" in missing  # the act that last changed 12 §, the wording before 11 c
