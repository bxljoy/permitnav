"""The topic of a question, from the ids of its sources alone (permitnav.topics)."""

import csv
from pathlib import Path

import pytest

from permitnav import topics
from permitnav.answering.answerer import Answer, Citation
from permitnav.answering.context import Source
from permitnav.topics import TOPICS, answer_topic, topic, unit_topic

SALARY = "sfs:2005:716/6kap/2§"
EXTEND = "web:sv/du-vill-forlanga/arbeta/anstalld-eller-egen-foretagare/anstalld"


@pytest.mark.parametrize(
    ("unit_id", "expected"),
    [
        (SALARY, "work_permit"),
        ("sfs:2005:716/6akap/1§", "work_permit"),
        ("sfs:2006:97/5kap/8a§", "work_permit"),
        ("sfs:2005:716/6kap/4a§", "extension"),  # not its chapter's topic
        ("sfs:2026:295/övergång/2", "extension"),
        ("sfs:2005:716/5kap/5§", "put"),
        ("sfs:2005:716/5akap/1§", "put"),
        ("sfs:2006:97/4kap/4e§", "put"),
        ("sfs:2005:716/5kap/3j§", "family"),
        ("sfs:2006:97/4kap/4a§", "family"),
        ("sfs:2005:716/7kap/7e§", "employer"),
        ("sfs:2005:716/5bkap/4§", "traineeship"),
        ("sfs:2005:716/5bkap/3§", "other"),  # studies
        ("sfs:2005:716/4kap/1§", "other"),  # asylum
        ("sfs:2001:82/11§", "citizenship"),
        ("sfs:2001:82/övergång/4", "citizenship"),
        ("sfs:2005:716/5kap/18§", None),  # where to apply from: any permit
        ("sfs:2005:716/14kap/3§", None),  # appeals
        ("sfs:2099:1/1§", None),
        ("mig:2024:12", None),
        ("rs:RS/084/2021/3.1.1", "put"),
        ("rs:RS/008/2026/2.3.3.1", "family"),
        ("rs:RS/999/2030/1", None),
        ("web:en/you-want-to-apply/work/employee-or-self-employed/employees#intro", "work_permit"),
        (f"{EXTEND}#narkanjagansokaomforlangning", "extension"),
        ("web:en/employers/extending-a-permit/employees#intro", "extension"),
        (
            "web:en/employers/extending-a-permit/employees"
            "#iftheemployeeappliesforapermanentresidencepermit",
            "put",
        ),
        (
            "web:en/you-have-a-permit-in-sweden/work/"
            "if-you-change-employer-or-profession-or-stop-working#x",
            "employer",
        ),
        ("web:sv/du-vill-ansoka/arbeta/tillfalligt-arbete-i-sverige/praktik#krav", "traineeship"),
        ("web:sv/du-vill-ansoka/svenskt-medborgarskap/ar-jag-svensk-medborgare#x", "citizenship"),
        # the page an employer reads about an applicant's nationality
        ("web:en/employers/who-can-you-employ/citizenship#intro", "work_permit"),
        ("web:en/you-want-to-apply/work/x/artists#ifyourfamilywantstoapplywithyou", "family"),
        # an au pair's host family is not a family permit
        ("web:en/you-want-to-apply/work/x/au-pairs#ifyouwanttochangehostfamily", "work_permit"),
        ("web:sv/du-vill-ansoka/arbeta/x/au-pair#omduvillbytavardfamilj", "work_permit"),
        ("web:sv/kontakta-oss/vantetider#arbeta", None),
        ("", None),
        ("nonsense", None),
    ],
)
def test_the_topic_of_one_source(unit_id: str, expected: str | None) -> None:
    assert unit_topic(unit_id) == expected


def test_the_cited_sources_decide_and_the_found_ones_only_without_them() -> None:
    assert topic(["sfs:2005:716/5kap/5§"], [SALARY] * 8) == "put"
    assert topic([], ["sfs:2005:716/5kap/5§", SALARY]) == "put"
    # a ruling alone does not say what the question was about
    assert topic(["mig:2024:12"], ["sfs:2005:716/5kap/3§"]) == "family"
    assert topic(["mig:2024:12"], []) == "unknown"
    assert topic([]) == "unknown"


def test_only_the_first_found_sources_are_asked() -> None:
    family = [f"sfs:2005:716/5kap/3{letter}§" for letter in "adefg"]
    assert topic([], [SALARY, "sfs:2006:97/5kap/8a§", EXTEND + "#x", *family]) == "work_permit"


def test_a_mixed_answer_gets_the_topic_most_sources_have() -> None:
    put, family = "sfs:2005:716/5kap/5§", "sfs:2005:716/5kap/3§"
    assert topic([family, put, "sfs:2005:716/5kap/7§"]) == "put"
    assert topic([family, put]) == "family"  # equal: the first cited
    assert topic([SALARY, EXTEND + "#x"]) == "extension"  # the salary rule goes with everything
    assert topic([SALARY, "sfs:2006:97/5kap/8a§", EXTEND + "#x"]) == "work_permit"
    # one source cited twice (two wordings of a section) is one source
    assert topic([SALARY, SALARY, SALARY, put]) == "put"


def test_every_topic_is_from_the_fixed_list() -> None:
    named = {t for t, _ in topics._PAGES} | set(topics._CHAPTERS.values())
    named |= set(topics._SECTIONS.values()) | {t for t in topics.POSITION_PAPERS.values() if t}
    assert named | {"unknown"} == set(TOPICS)


def test_every_position_paper_in_the_corpus_has_been_given_a_topic_or_none() -> None:
    curation = Path(__file__).parent.parent / "curation" / "position_papers.csv"
    with curation.open(encoding="utf-8") as file:
        taken = {row["rs"] for row in csv.DictReader(file) if row["decision"] == "include"}
    assert taken == set(topics.POSITION_PAPERS)


def _source(unit_id: str, role: str) -> Source:
    return Source("S1", unit_id, 1, role, "law", "", "", "", "")


def test_an_answers_topic_reads_ids_and_never_words() -> None:
    words = "Jag vill bli svensk medborgare och ta hit min familj"
    cited = Citation("S1", SALARY, words, words, "law", words, words, words)
    assert answer_topic(Answer(kind="answered", text=words, citations=[cited])) == "work_permit"
    # nothing cited: what the search found, not the passages that came along with it
    sources = [
        _source("mig:2024:12", "retrieved"),
        _source("sfs:2005:716/5kap/3§", "referenced"),
        _source("sfs:2001:82/11§", "retrieved"),
    ]
    assert answer_topic(Answer(kind="failed", text=words, sources=sources)) == "citizenship"
    assert answer_topic(Answer(kind="failed", text=words)) == "unknown"
