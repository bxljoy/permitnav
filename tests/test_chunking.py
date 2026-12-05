"""Chunking strategies (corpus.chunking) and the fake embedder."""

from __future__ import annotations

import math

import pytest

from permitnav.corpus.chunking import chunk_text, estimate_tokens, points
from permitnav.embedding.fake import FakeEmbedder

HEADING = "6 kap. Arbetstillstånd, 2 §"


def test_structure_puts_a_short_section_in_one_chunk_with_its_heading() -> None:
    (chunk,) = chunk_text("structure", HEADING, "Arbetstillstånd får ges.")
    assert chunk == f"{HEADING}\n\nArbetstillstånd får ges."


def test_structure_splits_a_long_section_at_paragraphs_with_the_heading_on_each() -> None:
    paragraphs = [f"Stycke {i}. " + "ord " * 300 for i in range(4)]
    chunks = chunk_text("structure", HEADING, "\n\n".join(paragraphs), max_tokens=800)
    assert len(chunks) >= 2
    assert all(c.startswith(HEADING + "\n\n") for c in chunks)
    assert all(estimate_tokens(c) <= 800 for c in chunks)
    joined = " ".join(chunks)
    assert all(f"Stycke {i}." in joined for i in range(4))


def test_structure_windows_a_single_paragraph_that_is_too_long() -> None:
    chunks = chunk_text("structure", HEADING, "ord " * 2000, max_tokens=800)
    assert len(chunks) > 1
    assert all(c.startswith(HEADING) and estimate_tokens(c) <= 800 for c in chunks)


def test_fixed_windows_overlap_and_carry_no_heading() -> None:
    words = [f"w{i}" for i in range(1500)]
    chunks = chunk_text("fixed500", HEADING, " ".join(words))
    assert len(chunks) >= 3
    assert not any(c.startswith(HEADING) for c in chunks)
    assert all(estimate_tokens(c) <= 500 for c in chunks)
    first, second = set(chunks[0].split()), set(chunks[1].split())
    assert first & second  # consecutive windows share text
    assert set(" ".join(chunks).split()) == set(words)  # nothing is lost


def test_fixed_keeps_a_short_text_whole() -> None:
    assert chunk_text("fixed500", HEADING, "Kort text.") == ["Kort text."]


def test_unknown_strategy_is_an_error() -> None:
    with pytest.raises(ValueError):
        chunk_text("semantic", HEADING, "x")


def test_fake_embedder_is_deterministic_normalised_and_word_sensitive() -> None:
    fake = FakeEmbedder(dims=64)
    a, b, c = fake.embed_documents(["arbetstillstånd lön", "lön arbetstillstånd", "medborgarskap"])
    assert a == b and len(a) == 64
    assert math.isclose(sum(x * x for x in a), 1.0)
    assert sum(x * y for x, y in zip(a, c, strict=True)) < sum(
        x * y for x, y in zip(a, b, strict=True)
    )


# --- regressions from the slice 3 code review (2026-11-22) -------------------------------------


def test_a_heading_too_long_for_the_limit_is_an_error_not_a_hang() -> None:
    with pytest.raises(ValueError, match="heading too long"):
        chunk_text("structure", "H" * 40, "ord " * 100, max_tokens=10)


def test_structure_chunks_never_exceed_the_limit_including_the_heading() -> None:
    chunks = chunk_text("structure", "abcdefg", "x" * 3195 + "\n\n" + "y" * 3195, max_tokens=800)
    assert all(estimate_tokens(c) <= 800 for c in chunks)


REVOCATION = "7 kap. Återkallelse av tillstånd, 3 §"
SECTION = "\n\n".join(
    [
        "Uppehållstillstånd får återkallas för en utlänning som har rest in i landet, om",
        "1. utlänningen utan arbetstillstånd bedriver verksamhet som kräver ett sådant tillstånd,",
        "2. utlänningen har beviljats arbetstillstånd och anställningen upphört, om inte"
        " utlänningen inom tre månader har fått en ny anställning, eller",
        "3. det kan antas att utlänningen",
        "a) kommer att bedriva sabotage, spioneri eller olovlig underrättelseverksamhet, eller",
        "b) kommer att bedriva verksamhet med koppling till terrorism.",
        "Ett tidsbegränsat uppehållstillstånd får återkallas om förhållandet upphör.",
    ]
)


def test_each_numbered_point_of_a_section_is_a_chunk_under_the_heading() -> None:
    one, two, three = points(REVOCATION, SECTION)
    assert one.startswith(f"{REVOCATION}\n\n1. utlänningen utan arbetstillstånd")
    assert two.startswith(f"{REVOCATION}\n\n2. ") and two.endswith("ny anställning, eller")
    # Lettered sub-points stay with their point.
    assert three.count("\n\n") == 3 and three.endswith("koppling till terrorism.")
    # Neither the sentence that leads into the points nor a paragraph after them is in any.
    for chunk in (one, two, three):
        assert "får återkallas" not in chunk and "förhållandet upphör" not in chunk


def test_a_section_without_two_points_has_none() -> None:
    assert points(HEADING, "Arbetstillstånd får ges.\n\nDet gäller även förlängning.") == []
    assert (
        points(HEADING, "Tillstånd får ges om\n\n1. lönen når upp till lönekravet enligt lag.")
        == []
    )


def test_letters_straight_under_a_paragraph_are_points_and_a_paragraph_ends_a_point() -> None:
    text = "\n\n".join(
        [
            "Med familjemedlem avses i denna paragraf en person som är",
            "a) make eller sambo till den som har beviljats tillståndet, eller",
            "b) barn under 18 år till den som har beviljats tillståndet.",
            "Första stycket gäller inte den som",
            "1. har ett tillstånd som gäller för kortare tid än sex månader,",
            "2. är medborgare i en annan stat inom Europeiska unionen.",
            "a) Detta är inte en underpunkt till punkt 2: ett stycke står emellan.",
        ]
    )
    text = text.replace(
        "Europeiska unionen.\n\na)", "Europeiska unionen.\n\nUndantag kan medges.\n\na)"
    )
    bodies = [chunk.split("\n\n", 1)[1] for chunk in points(HEADING, text)]
    assert [body[:2] for body in bodies] == ["a)", "b)", "1.", "2.", "a)"]
    assert "\n\n" not in bodies[3]


def test_a_point_too_short_to_be_found_by_or_too_long_to_embed_makes_no_chunk() -> None:
    text = "Tillstånd får ges om utlänningen\n\n1. är under 18 år,\n\n2. " + "ord " * 30
    (only,) = points(HEADING, text)
    assert only.startswith(f"{HEADING}\n\n2. ord")
    long = "Tillstånd får ges om\n\n1. " + "ord " * 2000 + "\n\n2. " + "ord " * 30
    assert len(points(HEADING, long)) == 1
    assert all(estimate_tokens(chunk) <= 800 for chunk in points(HEADING, long))


def test_sub_points_set_off_with_a_dash_stay_with_their_point() -> None:
    text = "\n\n".join(
        [
            "Uppehållstillstånd ska ges till",
            "1. ett barn som är ogift och har en förälder som är bosatt i Sverige,",
            "2. ett barn som har adopterats av någon som är bosatt i Sverige, om adoptionsbeslutet",
            "– har meddelats av svensk domstol,",
            "– gäller i Sverige enligt lagen om internationella rättsförhållanden, eller",
            "a) har meddelats i en annan stat och barnet inte omfattas av första punkten.",
            "– Ett streck utan punkt före sig hör inte till någon punkt och blir ingen del.",
        ]
    )
    text = text.replace("första punkten.\n\n–", "första punkten.\n\nEtt stycke emellan.\n\n–")
    one, two = points(HEADING, text)
    assert two.endswith("omfattas av första punkten.") and two.count("\n\n") == 4
    assert "svensk domstol" in two and "svensk domstol" not in one
    assert "Ett streck utan punkt" not in one + two
