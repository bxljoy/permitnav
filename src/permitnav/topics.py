"""What an answered question was about, as one word from a fixed list: a tag on its trace, so
that questions can be counted by subject without reading any (XIA-129).

Worked out from the ids of the sources alone: the sections, pages and position papers the
answer cites or, when it cites none that says anything, the first ones the search found.
Never from the question or the answer, and no model is asked. So it is a coarse guess, for
seeing where the service is used and where it does badly, never a fact about a person.

Each source votes for one topic or for none (a ruling's number, or a section about procedure,
does not say what a question was about). `work_permit` is the ground everything else stands
on: a question about an extension or a change of employer also cites the salary rule, so
another topic wins over it with as many votes. Other ties go to the source that comes first.

The words are stored with traces: rename one and older traces keep the old word.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from permitnav.answering.answerer import Answer

TOPICS = {
    "work_permit": "a first work permit, its conditions, and permits for certain kinds of work",
    "extension": "extending a work permit",
    "employer": "changing employer or profession, losing a job, changes during the employment",
    "put": "permanent residence (permanent uppehållstillstånd), long-term resident status",
    "family": "permits for family members, and having a child here",
    "citizenship": "Swedish citizenship",
    "traineeship": "traineeships and internships",
    "other": "a subject none of these covers: asylum, visas, studies, research",
    "unknown": "no source says: nothing was searched (declined, failed), or nothing usable found",
}

# When nothing is cited: only the first few, since a search always fills its places and the
# later ones are often about something else.
TOP_HITS = 3

# Migrationsverket's pages, by their address in either language; the first that matches.
# Whole path segments ("/x/"), or the anchor (after "#"), which names the page's section.
_PAGES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (topic, re.compile(pattern))
    for topic, pattern in (
        ("citizenship", r"/svenskt-medborgarskap/|/swedish-citizenship/"),
        ("citizenship", r"/nyheter/[^/]*medborgarskap|/news/[^/]*citizenship"),
        (
            "put",
            r"/permanent-uppehallstillstand/|/permanent-residence-permit/"
            r"|/varaktigt-bosatt-i-sverige/|/long-term-residents-in-sweden/"
            r"|#.*(permanentuppehallstillstand|permanentresidencepermit)",
        ),
        ("family", r"/familj-till-|/family-of-|/du-ska-fa-barn/|/you-are-going-to-have-a-baby/"),
        ("family", r"#.*((?<!host)family|(?<!vard)familj)"),  # not an au pair's host family
        ("traineeship", r"/praktik|/traineeships?-|/trainee-"),
        (
            "employer",
            r"/byta-arbetsgivare-|/if-you-change-employer-|/under-anstallningstiden/"
            r"|/during-the-employment-period/",
        ),
        (
            "extension",
            r"/du-vill-forlanga/|/you-want-to-extend/|/forlanga-tillstand/"
            r"|/extending-a-permit/|/du-har-ansokt-om-forlangning/"
            r"|/you-have-applied-for-an-extension/",
        ),
        ("work_permit", r"/arbeta/|/work/|/arbetsgivare/|/employers/|/andra-aktorer/"),
    )
)

# The citizenship acts and ordinances, with their transitional provisions.
_CITIZENSHIP = ("sfs:2001:82/", "sfs:2001:218/", "sfs:2026:451/")

# Aliens Act (2005:716) and Aliens Ordinance (2006:97): whole chapters. A chapter with
# neither an entry here nor sections below is about procedure, and says nothing.
_CHAPTERS = {
    "sfs:2005:716/3kap": "other",  # visas
    "sfs:2005:716/4kap": "other",  # international protection
    "sfs:2005:716/5akap": "put",  # long-term resident status
    "sfs:2005:716/5bkap": "other",  # research, studies, volunteers, au pairs
    "sfs:2005:716/6kap": "work_permit",
    "sfs:2005:716/6akap": "work_permit",  # EU Blue Card
    "sfs:2005:716/6bkap": "work_permit",  # ICT permits
    "sfs:2005:716/6ckap": "work_permit",  # seasonal work
    "sfs:2005:716/21kap": "other",  # temporary protection
    "sfs:2006:97/3kap": "other",  # visas
    "sfs:2006:97/3ckap": "other",  # international protection
    "sfs:2006:97/4akap": "other",  # research and studies
    "sfs:2006:97/5kap": "work_permit",
    "sfs:2006:97/5akap": "work_permit",
    "sfs:2006:97/5bkap": "work_permit",
    "sfs:2006:97/5ckap": "work_permit",
}

# Sections that differ from their chapter, and chapters that mix subjects. A section of a
# mixed chapter (Act ch. 5 and 7, Ordinance ch. 4) that is not listed says nothing.
_SECTIONS = {
    unit: topic
    for topic, prefix, sections in (
        ("extension", "sfs:2005:716/6kap", "4a"),
        ("traineeship", "sfs:2005:716/5bkap", "4"),
        ("family", "sfs:2005:716/5bkap", "19 20 24 28"),
        (
            "family",
            "sfs:2005:716/5kap",
            "1a 2a 2d 3 3a 3b 3c 3d 3e 3f 3g 3h 3i 3j 3k 3l 3m 16 17a 17b 27",
        ),
        ("put", "sfs:2005:716/5kap", "2b 2c 5 7 8 18a 24"),
        ("work_permit", "sfs:2005:716/5kap", "9 10 10a 25"),
        ("other", "sfs:2005:716/5kap", "1 1b 4 6 11 12 13 14 15 15b 15c 15d 16a 16b"),
        ("employer", "sfs:2005:716/7kap", "7e"),  # the job ended, or its terms fell short
        ("family", "sfs:2005:716/7kap", "7f 7g"),
        ("put", "sfs:2005:716/7kap", "7 7i"),
        ("work_permit", "sfs:2005:716/7kap", "7h"),
        ("other", "sfs:2005:716/7kap", "7a 7b 7c 7d 7j"),
        ("family", "sfs:2006:97/4kap", "4a 4b 4c 4d 5c 16 16a 21a 21c 27"),
        ("put", "sfs:2006:97/4kap", "4e 19a 19b 19c 19d 19e 19f 19g 22a 23a"),
        ("work_permit", "sfs:2006:97/4kap", "7 7a 21b"),
        ("other", "sfs:2006:97/4kap", "5 5a 5b 5d 5e 19 19h 19i 19j"),
        ("family", "sfs:2006:97/4akap", "6 7"),
        ("employer", "sfs:2006:97/5kap", "3"),  # a new permit after the job ended
        ("put", "sfs:2006:97/5kap", "3a"),
    )
    for unit in (f"{prefix}/{section}§" for section in sections.split())
}
# Which salary rule applies to an extension (the rules of 1 June 2026).
_SECTIONS |= {"sfs:2026:295/övergång/2": "extension", "sfs:2026:605/övergång/2": "extension"}

# Migrationsverket's legal position papers, by number: every one the corpus takes in
# (curation/position_papers.csv; a test compares). None: several subjects, or none of ours.
POSITION_PAPERS: dict[str, str | None] = {
    "RS/006/2020": None,
    "RS/014/2021": None,
    "RS/019/2021": "put",
    "RS/028/2021": None,
    "RS/030/2021": "family",
    "RS/032/2021": "family",
    "RS/038/2021": "family",
    "RS/055/2025": "work_permit",
    "RS/079/2021": "family",
    "RS/080/2021": "put",
    "RS/082/2021": "extension",
    "RS/083/2021": None,
    "RS/084/2021": "put",
    "RS/001/2022": "family",
    "RS/005/2026": None,
    "RS/008/2026": "family",
}


def unit_topic(unit_id: str) -> str | None:
    """What one source is about, or None when its id does not say."""
    kind, _, rest = unit_id.partition(":")
    if kind == "web":
        path, _, anchor = rest.partition("#")
        address = f"/{path}/#{anchor}"
        return next((topic for topic, page in _PAGES if page.search(address)), None)
    if kind == "rs":
        return POSITION_PAPERS.get("/".join(rest.split("/")[:3]))
    if kind != "sfs":
        return None
    if unit_id.startswith(_CITIZENSHIP):
        return "citizenship"
    return _SECTIONS.get(unit_id) or _CHAPTERS.get(unit_id.rpartition("/")[0])


def _vote(unit_ids: Iterable[str]) -> str | None:
    votes = Counter(t for u in dict.fromkeys(unit_ids) if (t := unit_topic(u)) is not None)
    # max() and the counter keep the order of the sources: the first of equals wins.
    return max(votes, key=lambda t: (votes[t], t != "work_permit"), default=None)


def topic(cited: Iterable[str], found: Iterable[str] = ()) -> str:
    """The one topic of a question, always a key of TOPICS. `cited`: the ids of the sources
    the answer cites, in order. `found`: those the search found, best first."""
    return _vote(cited) or _vote(list(dict.fromkeys(found))[:TOP_HITS]) or "unknown"


def answer_topic(answer: Answer) -> str:
    """`topic` of a finished answer, a failed one too: read from its sources' ids only."""
    return topic(
        (c.unit_id for c in answer.citations),
        # Not the passages added to go with a source (a referenced section, an older wording).
        (s.unit_id for s in answer.sources if s.role == "retrieved"),
    )
