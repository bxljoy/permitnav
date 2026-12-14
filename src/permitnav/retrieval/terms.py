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
# A citizenship other than the Swedish one the person would get.
_OTHER_SV = re.compile(
    r"\b(nuvarande|gamla|tidigare|ursprungliga|förra|befintliga|första)\s+(\w+\s+)?"
    r"medborgarskap"
    r"|\bmedborgarskap(et)?\s+i\s+(mitt|vårt|sitt|ditt|deras|hans|hennes)\s+"
    r"(hemland|ursprungsland|gamla\s+land)",
    _FLAGS,
)
_OTHER_EN = re.compile(
    r"\b(current|old|previous|former|original|existing|first|present)\s+(\w+\s+)?"
    r"(citizenship|nationality)"
    r"|\b(citizenship|nationality)\s+of\s+(my|our|his|her|their|your)\s+"
    r"(home|native|birth|original)\s+country",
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
