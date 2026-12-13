"""The public FAQ (/faq): questions about work permits and citizenship, answered by a person,
each against the sources it links and dated by that review (src/permitnav/faq.json). See
docs/DESIGN.md, "A public FAQ".

Nothing on the page is generated, and nothing here writes an answer: an answer changes only
by an edit to faq.json, which is a change a person makes and reviews. What this module adds
is the watch on the sources. Each entry is checked like a golden item (permitnav.corpus.drift):
its sources' wordings on the `reviewed` date against today's. A change marks the entry on
the page as due for review and goes into the nightly drift report. An entry with no change
is not thereby right: the check says when to look again, not that the answer is correct.
"""

from __future__ import annotations

import html
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from importlib import resources

import psycopg

from permitnav.corpus.drift import NEEDS_REVIEW, Drift, golden_drift
from permitnav.evals.golden import GoldenItem

log = logging.getLogger(__name__)

PATH = "/faq"
TITLE = "Swedish work permit and citizenship questions, answered with sources · PermitNav"
HEADING = "Common questions about Swedish work permits and citizenship"
DESCRIPTION = (
    "Common questions about Swedish work permits (salary, losing or changing a job, family,"
    " permanent residence) and Swedish citizenship (residence time, income, language and"
    " society, dual citizenship, children). Each answer links the law and Migrationsverket's"
    " guidance and says when it was last checked against them. Not legal advice."
)
# The page's topics, in order, with their headings: each entry names one (faq.json).
TOPICS = {"work-permits": "Work permits", "citizenship": "Swedish citizenship"}
ID_PREFIX = "faq:"  # how an entry is named in the drift report, beside the golden items


@dataclass(frozen=True)
class Source:
    label: str
    url: str
    unit: str  # the corpus unit whose wording is watched


@dataclass(frozen=True)
class Entry:
    id: str
    topic: str  # a key of TOPICS
    question: str
    answer: str
    details: tuple[str, ...]
    sources: tuple[Source, ...]
    golden: tuple[str, ...]  # golden items that ask the same thing (evals/golden.*.jsonl)
    reviewed: date  # when a person last checked the answer against its sources


def load() -> list[Entry]:
    raw = json.loads(resources.files("permitnav").joinpath("faq.json").read_text("utf-8"))
    entries = [
        Entry(
            id=e["id"],
            topic=e["topic"],
            question=e["question"],
            answer=e["answer"],
            details=tuple(e["details"]),
            sources=tuple(Source(**s) for s in e["sources"]),
            golden=tuple(e["golden"]),
            reviewed=date.fromisoformat(e["reviewed"]),
        )
        for e in raw["entries"]
    ]
    if len({e.id for e in entries}) != len(entries):
        raise ValueError("faq.json: an id appears twice")
    if unknown := {e.topic for e in entries} - set(TOPICS):
        raise ValueError(f"faq.json: unknown topic {sorted(unknown)}")
    return entries


def drift_items(entries: list[Entry]) -> list[GoldenItem]:
    """Each entry as the drift check reads a golden item: dated by its review and expecting
    every source it links."""
    items = []
    for e in entries:
        units = [s.unit for s in e.sources]
        items.append(
            GoldenItem(
                id=ID_PREFIX + e.id,
                question=e.question,
                original_language="en",
                translation_of=None,
                type="faq",
                as_of=e.reviewed,
                expected=tuple((u,) for u in dict.fromkeys(units)),
                review="checked",
                authority=None,
            )  # fmt: skip
        )
    return items


def due(conn: psycopg.Connection, entries: list[Entry], today: date) -> dict[str, list[Drift]]:
    """The entries whose sources changed since their review, with what changed."""
    found: dict[str, list[Drift]] = {}
    for d in golden_drift(conn, drift_items(entries), today):
        if d.kind in NEEDS_REVIEW:
            found.setdefault(d.item.removeprefix(ID_PREFIX), []).append(d)
    return found


class Review:
    """Which entries are due for review, for the page: worked out from the database at most
    every ten minutes. When it cannot be worked out, the page is served without the marks
    and the failure is logged; the nightly report still has them."""

    def __init__(self, connect: Callable[[], psycopg.Connection], today: Callable[[], date]):
        self._connect, self._today = connect, today
        self._lock = threading.Lock()
        self._at = float("-inf")
        self._due: dict[str, list[Drift]] = {}

    def __call__(self, entries: list[Entry]) -> dict[str, list[Drift]]:
        # One request checks; the others meanwhile get the last result and do not wait, so a
        # slow database holds one worker, not every request for the page.
        if time.monotonic() - self._at < 600 or not self._lock.acquire(blocking=False):
            return self._due
        try:
            with self._connect() as conn:
                conn.execute("SET statement_timeout = '5s'")
                self._due = due(conn, entries, self._today())
        except Exception:  # noqa: BLE001 — the page is still served, unmarked
            log.exception("the FAQ's sources could not be checked")
            self._due = {}
        finally:
            self._at = time.monotonic()
            self._lock.release()
        return self._due


def _day(d: date) -> str:
    return f"{d.day} {d.strftime('%B %Y')}"


def body(entries: list[Entry], marked: dict[str, list[Drift]]) -> str:
    """The page's content, as HTML that needs no script."""
    e = html.escape
    groups = [(k, h, [x for x in entries if x.topic == k]) for k, h in TOPICS.items()]
    groups = [g for g in groups if g[2]]
    out = [
        '<main class="notice faq"><article>',
        '<p class="notice-back"><a href="/">← PermitNav</a></p>',
        f"<h1>{e(HEADING)}</h1>",
        "<p>Short answers to questions people often ask, each with the law and"
        " Migrationsverket's guidance it rests on. The work-permit answers describe the general"
        " rules for an employee with an ordinary work permit, and the citizenship answers the"
        " general rules for adults who apply. They are not legal advice: your own case can turn"
        " on details these answers leave out, so check with Migrationsverket before you act.</p>",
        '<nav aria-label="Questions">',
    ]
    for key, heading, xs in groups:
        out += [
            f'<p class="faq-index-topic"><a href="#{e(key)}">{e(heading)}</a></p>',
            '<ul class="faq-index">',
            *(f'<li><a href="#{e(x.id)}">{e(x.question)}</a></li>' for x in xs),
            "</ul>",
        ]
    out.append("</nav>")
    for key, heading, xs in groups:
        out.append(f'<h2 class="faq-topic" id="{e(key)}">{e(heading)}</h2>')
        for x in xs:
            out += [
                f'<section class="faq-entry" id="{e(x.id)}">',
                f"<h3>{e(x.question)}</h3>",
                f'<p class="faq-answer">{e(x.answer)}</p>',
            ]
            if x.id in marked:
                out.append(
                    '<p class="notice-gap faq-due">A source this answer relies on has changed'
                    f" since it was last checked on {e(_day(x.reviewed))}. Until it is checked"
                    " again, read the sources below before relying on it.</p>"
                )
            out += [
                "<ul>",
                *(f"<li>{e(d)}</li>" for d in x.details),
                "</ul>",
                "<h4>Sources</h4>",
                '<ul class="faq-sources">',
                *(
                    f'<li><a href="{e(s.url)}" rel="noopener noreferrer">{e(s.label)}</a></li>'
                    for s in x.sources
                ),
                "</ul>",
                '<p class="muted small">Last checked against official sources:'
                f" {e(_day(x.reviewed))}. Describes the rules in force on that date.</p>",
                "</section>",
            ]
    out += [
        '<section class="faq-entry">',
        "<h2>Your own situation</h2>",
        "<p>Details change answers: when your permit was granted, when you apply, your"
        " occupation, your family, your time in Sweden and your citizenships."
        ' <a href="/">Ask PermitNav</a> about your own case and see'
        " the law and Migrationsverket's guidance behind the answer, for today or for a date"
        " you choose. PermitNav is an AI and can be wrong; it is not legal advice.</p>",
        "<h2>How these answers are kept up to date</h2>",
        "<p>A person checks each answer against the sources it links and dates that review."
        " Every night PermitNav compares those sources with their wording on the review date."
        " When one has changed, the answer is marked here as due for review; it is not"
        " rewritten automatically. An unchanged source does not prove an answer right: the"
        " check only tells us when to look again.</p>",
        "</section>",
        "</article></main>",
    ]
    return "".join(out)
