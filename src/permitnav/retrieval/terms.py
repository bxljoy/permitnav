"""Terms a question implies without using them, added to the search (docs/DESIGN.md, "Dual
citizenship without the word").

Two rules. A question about keeping or giving up one's current citizenship on becoming
Swedish ("Måste jag avsäga mig mitt nuvarande medborgarskap?", "Can I keep my old
citizenship?") is about dual citizenship, but without that term it matches the pages and
sections on keeping or giving up *Swedish* citizenship (14 §, 15 §) and misses
Migrationsverket's dual-citizenship section, which answers it. With the term, the section
ranks in the first few.

A question asking for a waiver of a citizenship requirement ("Kan jag få dispens från
hemvistkravet?", "a waiver of the residence requirement") is about naturalisation for
special reasons, 11 c § of the Citizenship Act since 6 June 2026 (the former 12 §, renumbered
by SFS 2026:447). The new section never says "dispens", only "särskilda skäl", so a waiver
question missed it, and the rulings on the former 12 § (MIG 2015:7, MIG 2011:18) came up
alone. With the term, 11 c § ranks in the first few.

Only the search sees the added term: the question the answer model reads is unchanged.
"""

from __future__ import annotations

import re

from permitnav.retrieval.translate import is_swedish

_FLAGS = re.IGNORECASE
# The term itself already there: nothing to add.
_HAS_TERM = re.compile(r"\b(dubbel\w*|dubbla|flerfaldig\w*|dual|multiple)\b", _FLAGS)
# One's own citizenship other than the Swedish one: a possessive, then current, old, previous…,
# never "svensk"/"Swedish" in between, and the word itself, not a compound or a noun it
# describes ("medborgarskapslagen", "my previous citizenship application").
_OWN_SV = r"(mitt|vårt|sitt|ditt|deras|hans|hennes)"
_OTHER_SV = re.compile(
    rf"\b{_OWN_SV}\s+(nuvarande|gamla|tidigare|ursprungliga|förra|befintliga|första)\s+"
    r"((?!svensk)\w+\s+)?medborgarskap(et)?\b"
    rf"|\bmedborgarskap(et)?\s+i\s+{_OWN_SV}\s+(hemland|ursprungsland|gamla\s+land)\b",
    _FLAGS,
)
_OWN_EN = r"(my|our|his|her|their|your)"
_NOT_A_CITIZENSHIP = (
    r"(?!\s+(application|law|act|requirement|rule|document|case|decision|test|ceremony)s?\b)"
)
_OTHER_EN = re.compile(
    rf"\b{_OWN_EN}\s+(current|old|previous|former|original|existing|first|present)\s+"
    rf"((?!swedish\b)\w+\s+)?(citizenship|nationality)\b{_NOT_A_CITIZENSHIP}"
    rf"|\b(citizenship|nationality)\s+of\s+{_OWN_EN}\s+(home|native|birth|original)\s+country",
    _FLAGS,
)
# ... while becoming (or being) Swedish.
_SWEDISH = re.compile(r"\b(svensk\w*|sverige|swedish|sweden)\b", _FLAGS)

DUAL_SV = "dubbelt medborgarskap"
DUAL_EN = "dual citizenship"

# A waiver asked for ("dispens", "waive", "exemption", "undantag"), not a release from Swedish
# citizenship ("befrias från"), ...
_WAIVER = re.compile(r"\b(dispens\w*|undantag\w*|waiv\w*|exempt\w*|exception\w*)\b", _FLAGS)
# ... from a citizenship requirement: citizenship itself, never a person who is a citizen ("my
# husband is a Swedish citizen", "EU citizens"), which a permit question also states ...
_CITIZENSHIP = re.compile(
    r"\b(medborgarskap\w*|naturali[sz]\w*|citizenship|hemvistkrav\w*)\b", _FLAGS
)
# ... and not a permit question that mentions citizenship in passing ("my wife has Swedish
# citizenship: are we exempt from the maintenance requirement for family reunification?").
_PERMIT = re.compile(
    r"\b(anhörig\w*|familjeåterförening\w*|reunification|work[- ]permits?|arbetstillstånd\w*"
    r"|eu[- ]medborgar\w*|eu[- ]citizens?\w*)\b",
    _FLAGS,
)
# ... that does not already say what grants one.
_HAS_REASONS = re.compile(r"\b(särskild\w*\s+skäl|special\s+reasons?)\b", _FLAGS)

# The section's own words, not the bare term: "(särskilda skäl)" moved 11 c § only from 15th to
# 13th for an English waiver question; this, to 5th (1st for a Swedish one).
REASONS_SV = "naturaliseras ändå om det finns särskilda skäl"
REASONS_EN = "naturalisation for special reasons even if the requirements are not met"


def with_terms(query: str) -> str:
    """The question with the terms it implies appended in brackets, or as it is."""
    swedish = is_swedish(query)
    terms = [term for term in (_dual(query, swedish), _reasons(query, swedish)) if term]
    return f"{query} ({'; '.join(terms)})" if terms else query


def _dual(query: str, swedish: bool) -> str | None:
    if _HAS_TERM.search(query) or not _SWEDISH.search(query):
        return None
    if swedish:
        return DUAL_SV if _OTHER_SV.search(query) else None
    return DUAL_EN if _OTHER_EN.search(query) else None


def _reasons(query: str, swedish: bool) -> str | None:
    if _HAS_REASONS.search(query) or not _WAIVER.search(query):
        return None
    if not _CITIZENSHIP.search(query) or _PERMIT.search(query):
        return None
    return REASONS_SV if swedish else REASONS_EN
