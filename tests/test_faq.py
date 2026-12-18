"""The public FAQ (permitnav.faq): ten answers written and reviewed by a person, each tied to
golden items that ask the same thing and to the sources it links, which the drift check
watches. See docs/DESIGN.md, "A public FAQ"."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import psycopg
import pytest

from permitnav import faq, site
from permitnav.corpus.drift import Drift
from permitnav.evals.golden import load_golden

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = {i.id: i for f in sorted((ROOT / "evals").glob("golden.*.jsonl")) for i in load_golden(f)}


def test_each_answer_is_dated_sourced_and_tied_to_golden_items() -> None:
    entries = faq.load()
    assert len(entries) == 10
    assert {e.topic for e in entries} == set(faq.TOPICS)
    for e in entries:
        assert re.fullmatch(r"[a-z]+(-[a-z]+)*", e.id), e.id
        assert e.question.endswith("?") and e.answer and e.details, e.id
        assert date(2026, 12, 1) <= e.reviewed <= date.today(), e.id
        # Law and Migrationsverket's guidance, each linked where a reader can open it.
        assert any(s.unit.startswith("sfs:") for s in e.sources), e.id
        assert any(s.unit.startswith("web:") for s in e.sources), e.id
        for s in e.sources:
            host = (
                "https://www.riksdagen.se/"
                if s.unit.startswith("sfs:")
                else "https://www.migrationsverket.se/"
            )
            assert s.url.startswith(host) and s.label, (e.id, s.url)
            if s.unit.startswith("web:"):
                # The link opens the section the drift check watches.
                page, _, anchor = s.unit.removeprefix("web:").partition("#")
                url = s.url.removeprefix("https://www.migrationsverket.se/").partition("#")
                assert url[0] == page + ".html", (e.id, s.url)
                assert url[2].removeprefix("h-").lower() == ("" if anchor == "intro" else anchor)
        # The golden items it answers exist, were checked, and their expected sources are
        # among those the entry links (any one of each group of alternatives).
        assert e.golden, e.id
        units = {s.unit for s in e.sources}
        for gid in e.golden:
            item = GOLDEN[gid]
            assert item.review == "checked", gid
            for group in item.expected:
                assert units & set(group), (e.id, gid, group)


def test_no_answer_copies_a_golden_reference_answer() -> None:
    """The answers are written from the sources, not from the eval set's references: no run
    of twelve words is shared with the reference answer of an item the entry is tied to.
    Shorter runs are shared by two translations of the same statute ("a total of four years
    during the last seven"); a copied clause is longer."""

    def runs(text: str) -> set[tuple[str, ...]]:
        words = re.findall(r"[\w,.%]+", text.lower())
        return {tuple(words[i : i + 12]) for i in range(len(words) - 11)}

    raw = {e["id"]: e for e in json.loads((ROOT / "src/permitnav/faq.json").read_text())["entries"]}
    for e in faq.load():
        written = runs(" ".join([e.answer, *e.details]))
        for gid in e.golden:
            reference = GOLDEN[gid].reference_answer
            assert not written & runs(reference), (e.id, gid)
        assert raw[e.id]["reviewed"] == e.reviewed.isoformat()


def test_the_page_says_what_it_is_and_when_each_answer_was_reviewed() -> None:
    entries = faq.load()
    page = faq.body(entries, {})
    for e in entries:
        assert f'id="{e.id}"' in page and f'href="#{e.id}"' in page
        assert e.question in page.replace("&#x27;", "'")
        for s in e.sources:
            assert s.url.replace("&", "&amp;") in page
    work = "Last checked against official sources: 9 December 2026."
    assert page.count(work) == 5  # the work-permit answers
    assert page.count("Last checked against official sources:") == len(entries)
    # Grouped by topic, each under its heading, in the order of faq.TOPICS.
    tops = [page.index(f'<h2 class="faq-topic" id="{k}">') for k in faq.TOPICS]
    assert tops == sorted(tops)
    for e in entries:
        at, k = page.index(f'id="{e.id}"'), list(faq.TOPICS).index(e.topic)
        assert tops[k] < at and all(at < t for t in tops[k + 1 :]), e.id
    assert "They are not legal advice" in page and '<a href="/">Ask PermitNav</a>' in page
    assert "An unchanged source does not prove an answer right" in page
    assert "<script" not in page and "faq-due" not in page
    # An entry whose source changed is marked, the others are not.
    marked = faq.body(
        entries, {"losing-a-job": [Drift("faq:losing-a-job", "u", "page changed", "")]}
    )
    assert marked.count("faq-due") == 1
    section = marked.split('id="losing-a-job"', 1)[1].split("</section>", 1)[0]
    assert "has changed since it was last checked on 9 December 2026" in section


def test_only_the_builds_own_script_is_taken_out_and_the_answers_are_escaped() -> None:
    """site.page removes the script tag our own build wrote into index.html, the only thing
    it is given to filter. It is not what keeps markup in an answer from running: that is
    the escaping, which holds however a tag is written."""
    built = (ROOT / "web" / "index.html").read_text("utf-8")
    assert re.findall(r"<script\b", built, re.I) == ["<script"]  # one, in lower case
    markup = "<SCRIPT>alert(1)</SCRIPT ><img src=x onerror=alert(1)>"
    entry = faq.load()[0]
    source = replace(entry.sources[0], label=markup, url=f'https://x.example/"{markup}')
    hostile = replace(entry, question=markup, answer=markup, details=(markup,), sources=(source,))
    page = site.page(built, faq.PATH, "https://x.example", faq.body([hostile], {}))
    assert not re.search(r"<(script|img)\b", page, re.I)
    assert page.count("&lt;SCRIPT&gt;alert(1)&lt;/SCRIPT &gt;") == 6  # every place it was put


STOP = (
    "web:en/you-have-a-permit-in-sweden/work/if-you-change-employer-or-profession-or-stop-working"
    "#ifyouaregoingtostopworking"
)


@pytest.fixture
def watched(conn: psycopg.Connection) -> psycopg.Connection:
    """Every source of every entry, as it read before the review date."""
    download = conn.execute(
        "INSERT INTO download (source, url, fetched_at, content_hash, storage_path, http_status)"
        " VALUES ('t', 'u', now(), 'h', 'p', 200) RETURNING id"
    ).fetchone()
    assert download is not None
    seen = datetime(2026, 11, 20, tzinfo=UTC)
    for uid in dict.fromkeys(s.unit for e in faq.load() for s in e.sources):
        law = uid.startswith("sfs:")
        conn.execute(
            "INSERT INTO unit (id, source_type, authority, language, document, heading, url)"
            " VALUES (%s, %s, %s, %s, 'd', 'h', 'u')",
            (uid, "statute" if law else "web_page", "law" if law else "migrationsverket",
             "sv" if law else "en"),
        )  # fmt: skip
        conn.execute(
            "INSERT INTO unit_version (unit_id, text, text_hash, time_basis, valid_from,"
            " observed_from, download_id) VALUES (%s, 'x', 'x', %s, %s, %s, %s)",
            (uid, "valid" if law else "observed", date(2020, 1, 1) if law else None, seen,
             download[0]),
        )  # fmt: skip
    return conn


@pytest.mark.db
def test_an_answer_whose_source_changed_is_due_for_review(watched: psycopg.Connection) -> None:
    entries = faq.load()
    today = date(2026, 12, 20)
    assert faq.due(watched, entries, today) == {}
    items = {i.id: i for i in faq.drift_items(entries)}
    assert set(items) == {f"faq:{e.id}" for e in entries}
    reviewed = {f"faq:{e.id}": e.reviewed for e in entries}
    assert all(i.as_of == reviewed[i.id] and i.review == "checked" for i in items.values())
    # Migrationsverket's page changes after the review: that answer is due, and only it.
    changed = datetime(2026, 12, 15, tzinfo=UTC)
    watched.execute("UPDATE unit_version SET observed_to = %s WHERE unit_id = %s", (changed, STOP))
    watched.execute(
        "INSERT INTO unit_version (unit_id, text, text_hash, time_basis, observed_from,"
        " download_id) SELECT unit_id, 'y', 'y', 'observed', %s, download_id"
        " FROM unit_version WHERE unit_id = %s",
        (changed, STOP),
    )
    found = faq.due(watched, entries, today)
    assert list(found) == ["losing-a-job"]
    assert [(d.unit, d.kind) for d in found["losing-a-job"]] == [(STOP, "page changed")]
    # A new wording of a law section in force after the review: due as well.
    law = entries[0].sources[0].unit
    watched.execute("UPDATE unit_version SET valid_to = '2026-12-18' WHERE unit_id = %s", (law,))
    watched.execute(
        "INSERT INTO unit_version (unit_id, text, text_hash, time_basis, valid_from,"
        " observed_from, download_id) SELECT unit_id, 'new', 'new', 'valid', '2026-12-18',"
        " now(), download_id FROM unit_version WHERE unit_id = %s",
        (law,),
    )
    assert entries[0].id in faq.due(watched, entries, today)


def test_a_slow_check_holds_up_no_other_request() -> None:
    """While one request checks the sources, the others get the last result at once."""
    import threading

    started, release = threading.Event(), threading.Event()
    calls: list[int] = []

    class Slow:
        def __enter__(self) -> Slow:
            calls.append(1)
            started.set()
            release.wait(5)
            raise psycopg.OperationalError("timed out")

        def __exit__(self, *exc: object) -> None:
            return None

    review = faq.Review(lambda: Slow(), lambda: date(2026, 12, 20))  # type: ignore[arg-type,return-value]
    first = threading.Thread(target=review, args=(faq.load(),))
    first.start()
    assert started.wait(5)
    assert review(faq.load()) == {}  # answered at once, without a second check
    release.set()
    first.join(5)
    assert calls == [1]


@pytest.mark.db
def test_the_page_is_served_unmarked_when_the_check_fails(watched: psycopg.Connection) -> None:
    def broken() -> psycopg.Connection:
        raise psycopg.OperationalError("no database")

    review = faq.Review(broken, lambda: date(2026, 12, 20))
    assert review(faq.load()) == {}
