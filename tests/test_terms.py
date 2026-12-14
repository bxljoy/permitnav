"""Terms a question implies, added to the search (retrieval/terms.py)."""

import pytest

from permitnav.retrieval.terms import DUAL_EN, DUAL_SV, with_terms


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
