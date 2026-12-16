"""Terms a question implies, added to the search (retrieval/terms.py)."""

import pytest

from permitnav.retrieval.terms import DUAL_EN, DUAL_SV, REASONS_EN, REASONS_SV, with_terms


@pytest.mark.parametrize(
    "question",
    [
        "Måste jag avsäga mig mitt nuvarande medborgarskap om jag blir svensk medborgare?",
        "Får jag behålla mitt gamla medborgarskap om jag blir svensk?",
        "Förlorar jag mitt medborgarskap i mitt hemland om jag blir svensk medborgare?",
        "Behåller jag mitt tidigare medborgarskap när jag får svenskt medborgarskap?",
    ],
)
def test_a_swedish_question_about_keeping_ones_citizenship_gets_the_swedish_term(question):
    assert with_terms(question) == f"{question} ({DUAL_SV})"


@pytest.mark.parametrize(
    "question",
    [
        "Do I have to give up my current citizenship if I become a Swedish citizen?",
        "Can I keep my old citizenship if I become Swedish?",
        "Will I lose the citizenship of my home country if I become a Swedish citizen?",
        "Does my previous nationality end when I get Swedish citizenship?",
    ],
)
def test_an_english_question_about_keeping_ones_citizenship_gets_the_english_term(question):
    assert with_terms(question) == f"{question} ({DUAL_EN})"


@pytest.mark.parametrize(
    "question",
    [
        # The term is already there.
        "Tillåter Sverige dubbelt medborgarskap?",
        "Does Sweden allow dual citizenship?",
        "Can I have multiple citizenships in Sweden?",
        # Keeping Swedish citizenship, not one's other one.
        "Can I keep my Swedish citizenship if I move abroad?",
        "Hur behåller jag mitt svenska medborgarskap?",
        # Nothing about another citizenship.
        "How long do I have to live in Sweden to become a citizen?",
        "Vilka krav finns för att bli svensk medborgare?",
        # Another citizenship, but nothing about Sweden.
        "Can I keep my old citizenship?",
        # A previous permit, not a citizenship.
        "Does my previous work permit count towards Swedish citizenship?",
        # Current or previous rules, not one's own citizenship (review of 2026-12-14).
        "What are the current citizenship requirements in Sweden?",
        "Does the previous citizenship law apply to my application in Sweden?",
        "Can I reapply for Swedish citizenship after my previous citizenship application failed?",
        "Do I have to present citizenship documents in Sweden?",
        "Gäller den tidigare medborgarskapslagen för min ansökan om svenskt medborgarskap?",
        "Vilka är de nuvarande medborgarskapskraven i Sverige?",
        # One's own Swedish citizenship, kept or got back.
        "Can I get back my former Swedish citizenship?",
        "Kan jag få tillbaka mitt gamla svenska medborgarskap?",
        "Can I keep my current Swedish citizenship if I move abroad?",
    ],
)
def test_other_questions_are_searched_as_they_are(question):
    assert with_terms(question) == question


@pytest.mark.parametrize(
    ("question", "term"),
    [
        (
            "My Swedish husband died last year. Can I still get a waiver of the residence"
            " requirement for citizenship because I was married to a Swede?",
            REASONS_EN,
        ),
        ("Kan jag få dispens från hemvistkravet för medborgarskap?", REASONS_SV),
        ("Can I be exempted from the language requirement for citizenship?", REASONS_EN),
        ("Finns det undantag från försörjningskravet för medborgarskap?", REASONS_SV),
    ],
)
def test_a_waiver_of_a_citizenship_requirement_adds_special_reasons(
    question: str, term: str
) -> None:
    assert with_terms(question) == f"{question} ({term})"


@pytest.mark.parametrize(
    "question",
    [
        # already says it
        "Kan man bli svensk medborgare trots att kraven inte är uppfyllda, om det finns särskilda"
        " skäl och man vill ha dispens?",
        "Can I get citizenship for special reasons without the waiver?",
        # not about citizenship
        "Can I get a waiver of the maintenance requirement for family reunification?",
        # a release from Swedish citizenship, not a waiver
        "Hur befrias man från svenskt medborgarskap?",
        # a citizen named, but a permit question (review: these got the term)
        "My husband is a Swedish citizen. Are we exempt from the maintenance requirement for"
        " family reunification?",
        "Min make är svensk medborgare, finns det undantag från försörjningskravet för"
        " anhöriginvandring?",
        "Är EU-medborgare undantagna från kravet på arbetstillstånd?",
        "Is an EU citizen exempt from needing a work permit?",
        "My wife has Swedish citizenship. Is there an exemption from the maintenance requirement"
        " for family reunification?",
    ],
)
def test_no_special_reasons_when_said_or_not_a_citizenship_waiver(question: str) -> None:
    assert with_terms(question) == question


def test_both_terms_when_both_apply() -> None:
    question = "Can I keep my current citizenship, and is there a waiver for Swedish citizenship?"
    assert with_terms(question) == f"{question} ({DUAL_EN}; {REASONS_EN})"
