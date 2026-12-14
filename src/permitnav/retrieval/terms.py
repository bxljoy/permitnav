"""Terms a question implies without using them, added to the search (docs/DESIGN.md, "Dual
citizenship without the word").

One rule so far. A question about keeping or giving up one's current citizenship on becoming
Swedish ("Måste jag avsäga mig mitt nuvarande medborgarskap?", "Can I keep my old
citizenship?") is about dual citizenship, but without that term it matches the pages and
sections on keeping or giving up *Swedish* citizenship (14 §, 15 §) and misses
Migrationsverket's dual-citizenship section, which answers it. With the term, the section
ranks in the first few.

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


def with_terms(query: str) -> str:
    """The question with the terms it implies appended in brackets, or as it is."""
    if _HAS_TERM.search(query) or not _SWEDISH.search(query):
        return query
    if is_swedish(query):
        return f"{query} ({DUAL_SV})" if _OTHER_SV.search(query) else query
    return f"{query} ({DUAL_EN})" if _OTHER_EN.search(query) else query
