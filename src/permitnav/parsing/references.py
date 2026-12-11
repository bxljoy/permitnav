"""References to statute sections in free text: "6 kap. 2 §", "6 kap. 2 och 3 §§",
"6 a kap. 1 §", "10 kap. 1–17 §§", "chapter 6, section 2 a", and chapterless ones inside a
statute ("2 § andra stycket", meaning the same chapter). Statutes without chapters (the
Citizenship Act and its ordinances) are cited by section alone: "11 § medborgarskapslagen";
their unit ids have no chapter part ('sfs:2001:82/11a§').

Used for transitional provisions (which sections a point names), questions (which sections a
user names) and statute text (which sections a section refers to). Pure functions, no I/O.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_SECTION = r"\d+(?: [a-z])?"
_SEPARATOR = r"\s*(?:,|och|eller|–|-)\s*"
_LIST = rf"((?:{_SECTION})(?:{_SEPARATOR}{_SECTION})*)\s*(§§?)"
# "6 kap. 2 §", "6 kap 2 §", "6 kap. 2 och 3 §§", "6 kap. 2, 2 a och 3 §§", "10 kap. 1–17 §§"
SECTION_LIST = re.compile(rf"\b({_SECTION}) kap\.? {_LIST}", re.IGNORECASE)
# "2 § andra stycket", "3 eller 3 a §", "9-11 §§": in a statute, the citing section's chapter
BARE_LIST = re.compile(rf"\b{_LIST}", re.IGNORECASE)
# "chapter 6, section 2 a", "chapter 6 section 2"
ENGLISH_SECTION = re.compile(
    rf"\bchapter ({_SECTION}),? sections? ({_SECTION})(?![a-z])", re.IGNORECASE
)
# "2 § i 5 kap.": a chapterless reference that names its chapter after it
CHAPTER_AFTER = re.compile(
    rf"\s*(?:första|andra|tredje|fjärde|femte|stycket|punkt|\d|,|\s)*\bi ({_SECTION}) kap\.?",
    re.IGNORECASE,
)
# "6 kap. 2 § och 3 §": a chapterless list right after a chaptered one shares its chapter
JOINED = re.compile(r"\s*(?:,|och|eller|samt)\s*$", re.IGNORECASE)
# Between two references of one list: "11 § och 12 §", "11 §, 12 §", "11 § första stycket och"
JOINED_BETWEEN = re.compile(
    r"\s*(?:(?:första|andra|tredje|fjärde|femte|stycket|punkt|p\.|\d)\s*)*(?:,|och|eller|samt)\s*$",
    re.IGNORECASE,
)
# Between references of one list in a statute without chapters, which cites the Aliens Act in
# long lists: "5 kap. 3 eller 3 a § eller någon av 3 d-3 h §§ eller 6 § ... utlänningslagen"
CHAIN = re.compile(
    r"\s*(?:(?:första|andra|tredje|fjärde|femte|stycket|punkt|p\.|\d)\s*)*"
    r"(?:,|och|eller|samt)(?:\s+någon av)?\s*$",
    re.IGNORECASE,
)
# "section 11 a of the Citizenship Act": a statute without chapters, named in English
ENGLISH_BARE = re.compile(
    rf"\bsections? ({_SECTION}(?:\s*(?:,|and|or)\s*{_SECTION})*)(?![a-z])", re.IGNORECASE
)
# Common words that end like statute names ("i förslagen", "enligt underlagen").
NOT_STATUTES = frozenset(
    {"förslagen", "underlagen", "anslagen", "beslagen", "avslagen", "utslagen", "inslagen"}
)
LIST_ITEM = re.compile(r"(\d+)(?: ([a-z])(?![a-zåäö]))?", re.IGNORECASE)  # "2 a", not "2 och"
# A reference followed by a statute's name is to that statute. Names include the SFS number
# and the English names Migrationsverket uses.
STATUTE_NAMES = {
    "sfs:2005:716": ("utlänningslagen", "2005:716", "aliens act"),
    "sfs:2006:97": ("utlänningsförordningen", "2006:97", "aliens ordinance"),
    "sfs:2001:82": (
        "medborgarskapslagen",
        "om svenskt medborgarskap",
        "2001:82",
        "citizenship act",
    ),
    "sfs:2001:218": ("medborgarskapsförordningen", "2001:218", "citizenship ordinance"),
    "sfs:2026:451": ("om medborgarskapsprov", "2026:451", "citizenship test"),
}
# Statutes whose sections are numbered without chapters.
CHAPTERLESS = frozenset({"sfs:2001:82", "sfs:2001:218", "sfs:2026:451"})
OTHER_STATUTE = re.compile(
    r"\s*(?:första|andra|tredje|fjärde|femte|stycket|punkt|p\.|i|enligt|av|in|of|the|under|\d|,|\s)*"
    r"((?:lagen om svenskt medborgarskap|förordningen om medborgarskapsprov"
    r"|lagen|förordningen|[a-zåäö]+lagen|[a-zåäö]+förordningen|[a-zåäö]+balken)"
    r"(?: \(\d{4}:\d+\))?"
    r"|\(\d{4}:\d+\)|aliens (?:act|ordinance)"
    r"|(?:swedish )?citizenship (?:act|ordinance|test ordinance))",
    re.IGNORECASE,
)


def _statute_after(text: str, end: int) -> str | None:
    """The statute named right after a reference ending at `end`: a document id from
    STATUTE_NAMES, "" for any other statute, None when none is named."""
    return _statute_and_end(text, end)[0]


def _statute_and_end(text: str, end: int) -> tuple[str | None, int]:
    """`_statute_after`, and where the statute's name ends (`end` when none is named)."""
    after = OTHER_STATUTE.match(text, end)
    if not after or after.group(1).lower() in NOT_STATUTES:
        return None, end
    name = after.group(1).lower()
    statute = next(
        (doc for doc, names in STATUTE_NAMES.items() if any(_names(n, name) for n in names)),
        "",
    )
    return statute, after.end()


def _names(known: str, name: str) -> bool:
    """Does `name` contain the known name as a whole: "2001:82" is in "lagen (2001:82)" but
    not in "lagen (2001:820)"."""
    return re.search(rf"(?<![\w:]){re.escape(known)}(?![\w:])", name) is not None


def _bare_statutes(text: str) -> list[tuple[re.Match[str], str | None]]:
    """Each chapterless reference ("11 §") with the statute named after it. The name of a
    statute without chapters after a joined list counts for every reference in it: in
    "11 § och 12 § medborgarskapslagen" both sections are the Citizenship Act's."""
    matches = list(BARE_LIST.finditer(text))
    statutes = [_statute_after(text, m.end()) for m in matches]
    for i in range(len(matches) - 2, -1, -1):
        # only a chapterless statute's name: a chaptered one's sections need their chapter, so
        # "2 § andra stycket och 8 § förvaltningslagen" keeps 2 § the citing chapter's
        if (
            statutes[i] is None
            and statutes[i + 1] in CHAPTERLESS
            and JOINED_BETWEEN.match(text[matches[i].end() : matches[i + 1].start()])
        ):
            statutes[i] = statutes[i + 1]
    return list(zip(matches, statutes, strict=True))


def _sections(listed: str) -> list[str]:
    """ "2, 2 a och 3" -> ["2", "2 a", "3"]; "1–3" -> ["1", "2", "3"]."""
    items = LIST_ITEM.findall(listed)
    separators = re.findall(r"(,|och|eller|–|-)", listed)
    sections: list[str] = []
    for i, (number, letter) in enumerate(items):
        if i > 0 and separators[i - 1] in ("–", "-") and not letter and items[i - 1][1] == "":
            start = int(items[i - 1][0])
            sections += [str(n) for n in range(start + 1, int(number) + 1)]
        elif (
            i > 0
            and separators[i - 1] in ("–", "-")
            and letter
            and items[i - 1][0] == number
            and items[i - 1][1]
        ):  # "1 a–1 c": the letters in between
            first, last = items[i - 1][1].lower(), letter.lower()
            sections += [f"{number} {chr(c)}" for c in range(ord(first) + 1, ord(last) + 1)]
        else:
            sections.append(f"{number} {letter.lower()}" if letter else number)
    return sections


def ordered_section_refs(
    text: str, document: str, named_only: bool = False
) -> list[tuple[str, str]]:
    """(chapter, section) pairs a text names in `document`, in the order it names them, each
    once. "6 kap. 2 och 3 §§" gives [("6", "2"), ("6", "3")]. Ranges are expanded; references
    followed by another statute's name are left out. In a statute without chapters the
    chapter is "": "11 och 11 a §§" gives [("", "11"), ("", "11 a")]; with `named_only`, only
    references followed by that statute's name count (in a question, a bare "2 §" could be
    any statute's)."""
    return [ref for _, ref in _positioned_refs(text, document, named_only)]


def _positioned_refs(
    text: str, document: str, named_only: bool
) -> list[tuple[int, tuple[str, str]]]:
    """`ordered_section_refs` with where each pair is first named."""
    found: dict[tuple[str, str], int] = {}
    if document in CHAPTERLESS:
        chaptered = [
            (m.start(), _statute_and_end(text, m.end())[1])
            for regex in (SECTION_LIST, ENGLISH_SECTION)
            for m in regex.finditer(text)
        ]
        for ref in _chapterless_chain(text, document):
            if ref.document != document or ref.chapter or (named_only and not ref.named):
                continue
            found.setdefault(("", ref.section), ref.start)
        for m in ENGLISH_BARE.finditer(text):
            if any(a <= m.start() < b for a, b in chaptered):
                continue  # "chapter 6, section 2"
            if _statute_after(text, m.end()) == document:
                listed = re.sub(r"\s*\b(?:and|or)\b\s*", " och ", m[1], flags=re.IGNORECASE)
                for section in _sections(listed):
                    found.setdefault(("", section), m.start())
        return sorted(((pos, ref) for ref, pos in found.items()), key=lambda f: f[0])
    matches = [(m.start(), m.end(), m[1], m[2]) for m in SECTION_LIST.finditer(text)]
    matches += [(m.start(), m.end(), m[1], m[2]) for m in ENGLISH_SECTION.finditer(text)]
    for start, end, chapter, listed in sorted(matches):
        statute = _statute_after(text, end)
        if statute is not None and (statute == "" or statute != document):
            continue  # "8 kap. 2 § utlänningsförordningen" from a law's provision
        for section in _sections(listed):
            found.setdefault((chapter.lower(), section), start)
    return [(pos, ref) for ref, pos in found.items()]


@dataclass(frozen=True)
class _ChainRef:
    start: int
    document: str
    chapter: str  # "" for a section of a statute without chapters
    section: str
    named: bool  # the statute was named after it, or after the list it is in


@dataclass
class _Token:
    start: int
    end: int  # where the reference ends
    after: int  # where the statute's name after it ends (`end` when none)
    chapter: str | None  # None: a bare "4 §"
    listed: str
    statute: str | None  # a document id, "" for another statute, None when none is named
    named: bool = False


def _chapterless_chain(text: str, document: str) -> list[_ChainRef]:
    """The sections a statute without chapters cites, in order. Its own sections are cited
    bare ("13 a §"); another statute's carry their chapter, and its name after the reference
    or after the list the reference is in ("5 kap. 3 eller 3 a § eller någon av 3 d-3 h §§
    utlänningslagen"). A bare reference joined to a chaptered one shares its chapter and
    statute ("5 kap. 2 § och 4 § utlänningslagen"). A chapter whose statute is not named, or
    is one the finder does not know ("2 kap. 7 § regeringsformen"), is left out: it is not
    this statute's."""
    tokens: list[_Token] = []
    for m in SECTION_LIST.finditer(text):
        statute, after = _statute_and_end(text, m.end())
        tokens.append(_Token(m.start(), m.end(), after, m[1].lower(), m[2], statute))
    for m in BARE_LIST.finditer(text):
        if any(t.start <= m.start() < t.end for t in tokens if t.chapter is not None):
            continue  # the section part of "6 kap. 2 §"
        chapter = None
        if named := CHAPTER_AFTER.match(text, m.end()):
            chapter = named[1].lower()  # "2 § i 5 kap. utlänningslagen"
            statute, after = _statute_and_end(text, named.end())
        else:
            statute, after = _statute_and_end(text, m.end())
        tokens.append(_Token(m.start(), m.end(), after, chapter, m[1], statute))
    tokens.sort(key=lambda t: t.start)
    for t in tokens:
        t.named = t.statute is not None
    # A bare reference right after a chaptered one is in its chapter ("5 kap. 2 § och 4 §"),
    # unless it names a statute without chapters ("och 11 § medborgarskapslagen"), or a name
    # already closed the chaptered one: in "5 kap. 3 § utlänningslagen eller 11 §", 11 § is
    # the citing statute's own again.
    for previous, t in zip(tokens, tokens[1:], strict=False):
        if (
            t.chapter is None
            and previous.chapter is not None
            and previous.statute is None
            and t.statute not in CHAPTERLESS
            and CHAIN.match(text[previous.after : t.start])
        ):
            t.chapter = previous.chapter
    # A name after a list counts for all of it ("5 kap. 2 § och 4 § utlänningslagen"); a bare
    # reference with no chapter only takes the name of a statute without chapters, so in
    # "11 a § eller 5 kap. 3 § utlänningslagen" 11 a § stays this statute's.
    for i in range(len(tokens) - 2, -1, -1):
        t, following = tokens[i], tokens[i + 1]
        if (
            t.statute is None
            and (t.chapter is not None or following.statute in CHAPTERLESS)
            and CHAIN.match(text[t.end : following.start])
        ):
            t.statute, t.named = following.statute, following.named
    refs: list[_ChainRef] = []
    for t in tokens:
        if t.statute == "":
            continue  # another statute's
        if t.chapter is None:
            doc = t.statute if t.statute is not None else document
            if doc not in CHAPTERLESS:
                continue  # a chaptered statute's section without its chapter
            refs += [_ChainRef(t.start, doc, "", s, t.named) for s in _sections(t.listed)]
        elif t.statute is not None and t.statute not in CHAPTERLESS:
            refs += [
                _ChainRef(t.start, t.statute, t.chapter, s, t.named) for s in _sections(t.listed)
            ]
    return refs


def cited_units(text: str, document: str, chapter: str) -> list[str]:
    """Unit ids a statute section's text refers to, in the order it cites them, each once:
    "7 kap. 7 e §" in the same statute (or in the other one when named), and chapterless
    "2 § andra stycket" in `chapter`, the citing section's own. References to any other
    statute ("brottsbalken", "lagen (2016:752)") are left out."""
    if document in CHAPTERLESS:
        chain = _chapterless_chain(text, document)
        return list(dict.fromkeys(unit_id(r.document, r.chapter, r.section) for r in chain))
    cited: list[tuple[int, str]] = []
    spans: list[tuple[int, int, str, str | None]] = []  # start, end, chapter, statute
    for m in SECTION_LIST.finditer(text):
        statute, end = _statute_and_end(text, m.end())
        spans.append((m.start(), end, m[1].lower(), statute))
        if statute != "":
            doc = statute or document
            cited += [(m.start(), unit_id(doc, m[1].lower(), s)) for s in _sections(m[2])]
    for m, named_statute in _bare_statutes(text):
        if any(a <= m.start() < b for a, b, _, _ in spans):
            continue  # the section part of "6 kap. 2 §"
        if named_statute is not None:
            if named_statute in CHAPTERLESS:  # "11 § medborgarskapslagen"
                cited += [(m.start(), unit_id(named_statute, "", s)) for s in _sections(m[1])]
            continue  # otherwise a section of a named statute needs its chapter
        own_chapter, doc = chapter, document
        if named := CHAPTER_AFTER.match(text, m.end()):
            own_chapter = named[1].lower()  # "2 § i 5 kap."
        else:
            before = [
                s for s in spans if s[1] <= m.start() and JOINED.match(text[s[1] : m.start()])
            ]
            if before:  # "6 kap. 2 § och 3 §"
                _, _, own_chapter, statute = before[-1]
                if statute == "":
                    continue
                doc = statute or document
        cited += [(m.start(), unit_id(doc, own_chapter, s)) for s in _sections(m[1])]
    ordered: list[str] = []
    for _, unit in sorted(cited, key=lambda c: c[0]):
        if unit not in ordered:
            ordered.append(unit)
    return ordered


def section_refs(text: str, document: str) -> set[tuple[str, str]]:
    """The pairs of `ordered_section_refs`, as a set."""
    return set(ordered_section_refs(text, document))


def unit_id(document: str, chapter: str, section: str) -> str:
    """'sfs:2005:716/6akap/2a§' for ("sfs:2005:716", "6 a", "2 a"); 'sfs:2001:82/11a§' for
    ("sfs:2001:82", "", "11 a") in a statute without chapters."""
    if document in CHAPTERLESS:
        return f"{document}/{section.replace(' ', '')}§"
    return f"{document}/{chapter.replace(' ', '')}kap/{section.replace(' ', '')}§"


# Statutes whose sections are in the corpus, so a question naming one is looked up and passes
# the relevance floor. The citizenship statutes join when their sources are ingested.
IN_CORPUS = ("sfs:2005:716", "sfs:2006:97")


def named_units(text: str, documents: tuple[str, ...] = IN_CORPUS) -> list[str]:
    """Unit ids of the sections a text names in `documents`, in the order it names them; a
    section in either Aliens statute unless the text says which (the law first). A section of
    a statute without chapters counts only when the text names that statute. Ids that don't
    exist are the caller's to drop."""
    chaptered = [doc for doc in documents if doc not in CHAPTERLESS]
    positioned = {doc: _positioned_refs(text, doc, named_only=False) for doc in chaptered}
    by_document = {doc: [ref for _, ref in refs] for doc, refs in positioned.items()}
    where: dict[tuple[str, str], int] = {}
    for refs in positioned.values():
        for pos, ref in refs:
            where[ref] = min(pos, where.get(ref, pos))
    # Ties (each statute's first-named section) are broken by where the text names them; a
    # set's order would change with the process's hash seed.
    refs = sorted(
        {ref for refs in by_document.values() for ref in refs},
        key=lambda ref: (
            min(r.index(ref) for r in by_document.values() if ref in r),
            where[ref],
            ref,
        ),
    )
    units = [unit_id(doc, *ref) for ref in refs for doc in chaptered if ref in by_document[doc]]
    others = sorted(  # by position, then the order a list names them in
        (pos, listed, unit_id(doc, *ref))
        for doc in documents
        if doc in CHAPTERLESS
        for listed, (pos, ref) in enumerate(_positioned_refs(text, doc, named_only=True))
    )
    if not others:
        return units
    # A chapterless statute's sections go before the first section named after them.
    first = {unit_id(doc, *ref): pos for doc in chaptered for pos, ref in positioned[doc]}
    for pos, _, unit in others:
        later = next((i for i, u in enumerate(units) if first.get(u, -1) > pos), len(units))
        units.insert(later, unit)
    return list(dict.fromkeys(units))
