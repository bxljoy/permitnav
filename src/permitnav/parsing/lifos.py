"""Migrationsverket's legal position papers in Lifos (phase 4, slice 5).

Lifos's search pages are closed to crawlers (robots.txt: `Disallow: /sokning*`, added by
Migrationsverket 2026-04-15), so PermitNav never fetches them. A person runs the search in a
browser and saves the result pages; `parse_results` reads those saved pages. Each hit gives:

    <a title="Rättsligt ställningstagande. Ordningen för … - RS/005/2022 (Version 10.0)"
       href="https://lifos.migrationsverket.se/dokument?documentSummaryId=50385">
    <div id="hitsMetaData"> Källa: Migrationsverket · Upphovsdatum: 2026-11-02 · Dokumentnr: 50385

Single document pages and the RSS feed are allowed and are what the pipeline fetches.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

DOCUMENT_URL = "https://lifos.migrationsverket.se/dokument?documentSummaryId={id}"
RS = re.compile(r"RS/(\d{3})/(\d{4})")
VERSION = re.compile(r"\(\s*version\s+(\d+(?:\.\d+)?)\s*\)", re.I)
HIT = re.compile(  # one hit: its header link, then everything up to the next hit's header
    r'class="hitsResults hitsResultHeader"[^>]*>\s*<a\s+title="(?P<title>[^"]*)"\s+'
    r'href="[^"]*documentSummaryId=(?P<id>\d+)"'
    r'(?P<rest>.*?)(?=class="hitsResults hitsResultHeader"|$)',
    re.S,
)


@dataclass(frozen=True)
class LifosHit:
    document_id: int
    title: str  # "Rättsligt ställningstagande. Ordningen för … - RS/005/2022 (Version 10.0)"
    rs: str | None  # "RS/005/2022"
    version: str | None  # "10.0"; None when the title gives none
    date: date | None  # "Upphovsdatum"
    source: str  # "Migrationsverket"

    @property
    def url(self) -> str:
        return DOCUMENT_URL.format(id=self.document_id)

    @property
    def is_position_paper(self) -> bool:
        return self.title.lower().startswith("rättsligt ställningstagande") and self.rs is not None


def parse_results(page: str) -> list[LifosHit]:
    """The hits of one saved Lifos result page, in page order."""
    hits = []
    for match in HIT.finditer(page):
        title = re.sub(r"\s+", " ", html.unescape(match["title"])).strip()
        meta = html.unescape(re.sub(r"<[^>]+>", " ", match["rest"]))
        rs = RS.search(title)
        version = VERSION.search(title)
        when = re.search(r"Upphovsdatum:\s*(\d{4}-\d{2}-\d{2})", meta)
        source = re.search(r"Källa:\s*([^\n·]+?)\s{2,}", meta + "  ")
        hits.append(
            LifosHit(
                document_id=int(match["id"]),
                title=title,
                rs=rs.group(0) if rs else None,
                version=_normal_version(version.group(1)) if version else None,
                date=date.fromisoformat(when.group(1)) if when else None,
                source=source.group(1).strip() if source else "",
            )
        )
    return hits


def _normal_version(value: str) -> str:
    return value if "." in value else f"{value}.0"


# --- the curated list --------------------------------------------------------------------

# Title words that put a paper in scope (work permits and the people around them), and words
# that put it out (asylum, return, detention, citizenship, procedure). A paper matching both,
# or neither, goes to review: a person decides. Matched on the lower-cased title.
IN_SCOPE = {
    "work": ("arbetstillstånd", "arbetstagare", "anställning", "arbetsgivar", "blåkort",
             "säsongsarbet", "forskare", "näringsverksamhet", "spårbyte", "företagsintern",
             "rätt att arbeta"),
    "family": ("anknytning", "anhörig", "familjemedlem", "familjeåterförening"),
    "maintenance": ("försörjningskrav", "egen försörjning"),
    "permanent residence": ("permanent uppehållstillstånd", "varaktigt"),
    "extension": ("förlängning av uppehållstillstånd", "förlängning av arbetstillstånd",
                  "fortsatt uppehållstillstånd"),
    "several grounds": ("flera grunder",),
    "revocation": ("återkallelse av",),
    "conduct": ("vandel",),
}  # fmt: skip
OUT_OF_SCOPE = (
    "asyl", "skydd", "förvar", "verkställighet", "återvänd", "återvandring", "avvisning",
    "utvisning", "utvisad", "medborgarskap", "tolk", "biträde", "ombud", "säkerhetsärend", "pass ",
    "pass)", "00-pass", "hemlandspass", "schengens informationssystem", " sis", "mottagande",
    "frivillig avresa", "flykting", "europakonventionen", "belastningsregister", "identitet",
    "medicinska", "dublin", "åldersbedömning", "barns ålder i ärenden om asyl", "21 kap.",
    "lma", "gymnasielagen", "återreseförbud", "preskription", "palestina", "förföljelse",
    "vidarebosättning", "säkerhetsavdelning", "konfliktbedömning", "barns bästa", "höra barn",
    "coronautbrott", "fristadskonstnär", "artikel 8", "12 kap.", "nytt land",
)  # fmt: skip


@dataclass(frozen=True)
class Paper:
    key: str  # the RS number, or the title without its version when the title has none
    latest: LifosHit
    superseded: tuple[LifosHit, ...]  # older versions found in the same results
    topics: tuple[str, ...]
    suggestion: str  # include | exclude | review


def title_key(title: str) -> str:
    """The paper's title without its RS number or '(version …)' suffix, so a later revision
    that adds a previously omitted RS number still matches its existing row."""
    without_version = re.sub(r"\s*\(\s*version[^)]*\)\s*", " ", title, flags=re.I)
    without_rs = re.sub(r"\s*-?\s*RS/\d{3}/\d{4}\b", " ", without_version)
    return re.sub(r"\s+", " ", without_rs).strip(" -")


def paper_key(hit: LifosHit) -> str:
    if hit.rs:
        return hit.rs
    return re.sub(r"\s*\(\s*version[^)]*\)\s*$", "", hit.title, flags=re.I).strip()


def version_order(hit: LifosHit) -> tuple[int, ...]:
    """'10.0' > '9.0' > no version (the first version has no suffix)."""
    return tuple(int(p) for p in (hit.version or "1.0").split("."))


def classify(title: str) -> tuple[tuple[str, ...], str]:
    lowered = title.lower()
    topics = tuple(t for t, words in IN_SCOPE.items() if any(w in lowered for w in words))
    out = any(w in lowered for w in OUT_OF_SCOPE)
    if topics and not out:
        return topics, "include"
    if out and not topics:
        return topics, "exclude"
    return topics, "review"


def curate(hits: list[LifosHit]) -> list[Paper]:
    """One entry per paper (newest version first in each), newest papers first."""
    groups: dict[str, list[LifosHit]] = {}
    for hit in hits:
        groups.setdefault(paper_key(hit), []).append(hit)
    papers = []
    for key, versions in groups.items():
        ordered = sorted(
            {h.document_id: h for h in versions}.values(),
            key=lambda h: (version_order(h), h.date or date.min),
            reverse=True,
        )
        topics, suggestion = classify(ordered[0].title)
        papers.append(Paper(key, ordered[0], tuple(ordered[1:]), topics, suggestion))
    return sorted(papers, key=lambda p: (p.latest.date or date.min, p.key), reverse=True)


# --- the review file ---------------------------------------------------------------------

COLUMNS: tuple[str, ...] = (
    "decision", "suggestion", "key", "rs", "version", "date", "document_id", "topics", "title",
    "url", "superseded", "former_titles",
)  # fmt: skip


def _split_former_titles(value: str | None) -> list[str]:
    return [t for t in (value or "").split("|") if t]


def _combine_aliased_papers(papers: list[Paper], aliases: dict[str, str]) -> list[Paper]:
    """Merge incoming title-only and RS-numbered Paper entries that map to the same canonical
    RS key once `merge_review` has verified no competing RS number exists in `existing`."""
    if not aliases:
        return papers
    grouped: dict[str, list[LifosHit]] = {}
    passthrough: list[Paper] = []
    for paper in papers:
        target_key = aliases.get(paper.key, paper.key)
        if target_key != paper.key or paper.key in aliases.values():
            grouped.setdefault(target_key, []).extend([paper.latest, *paper.superseded])
        else:
            passthrough.append(paper)
    combined = list(passthrough)
    for key, versions in grouped.items():
        ordered = sorted(
            {h.document_id: h for h in versions}.values(),
            key=lambda h: (version_order(h), bool(h.rs), h.date or date.min),
            reverse=True,
        )
        topics, suggestion = classify(ordered[0].title)
        combined.append(Paper(key, ordered[0], tuple(ordered[1:]), topics, suggestion))
    return sorted(combined, key=lambda p: (p.latest.date or date.min, p.key), reverse=True)


def _route_known_document_ids(
    papers: list[Paper], existing: list[dict[str, str]]
) -> tuple[list[Paper], dict[str, str]]:
    """Match incoming hits whose `document_id` is already recorded on a unique existing row
    (as `document_id` or `superseded`) directly to that row, independent of title changes."""
    existing_by_key = {row["key"]: row for row in existing}
    owners_by_doc: dict[str, set[str]] = {}
    for row in existing:
        for doc in [row.get("document_id", ""), *(row.get("superseded") or "").split(";")]:
            if doc:
                owners_by_doc.setdefault(doc, set()).add(row["key"])
    unique_owner = {doc: next(iter(keys)) for doc, keys in owners_by_doc.items() if len(keys) == 1}
    if not unique_owner:
        return papers, {}

    doc_aliases: dict[str, str] = {}
    regrouped: dict[str, list[LifosHit]] = {}
    kept_papers: list[Paper] = []
    changed = False
    for paper in papers:
        p_rs = paper.latest.rs or (paper.key if RS.fullmatch(paper.key) else "")
        all_hits = [paper.latest, *paper.superseded]
        if p_rs:
            regrouped.setdefault(paper.key, []).extend(all_hits)
            for hit in all_hits:
                owner = unique_owner.get(str(hit.document_id))
                if owner and not existing_by_key[owner].get("rs") and p_rs not in existing_by_key:
                    doc_aliases[owner] = p_rs
            continue
        remaining: list[LifosHit] = []
        for hit in all_hits:
            owner = unique_owner.get(str(hit.document_id))
            if owner and owner != paper.key:
                regrouped.setdefault(owner, []).append(hit)
                changed = True
            else:
                remaining.append(hit)
        if remaining:
            ordered = sorted(
                {h.document_id: h for h in remaining}.values(),
                key=lambda h: (version_order(h), bool(h.rs), h.date or date.min),
                reverse=True,
            )
            topics, suggestion = classify(ordered[0].title)
            kept_papers.append(Paper(paper.key, ordered[0], tuple(ordered[1:]), topics, suggestion))
    if not changed:
        return papers, doc_aliases
    combined = list(kept_papers)
    for key, versions in regrouped.items():
        ordered = sorted(
            {h.document_id: h for h in versions}.values(),
            key=lambda h: (version_order(h), bool(h.rs), h.date or date.min),
            reverse=True,
        )
        topics, suggestion = classify(ordered[0].title)
        combined.append(Paper(key, ordered[0], tuple(ordered[1:]), topics, suggestion))
    return (
        sorted(combined, key=lambda p: (p.latest.date or date.min, p.key), reverse=True),
        doc_aliases,
    )


def title_aliases(
    papers: list[Paper],
    existing: list[dict[str, str]],
    seen_rs: Iterable[tuple[str, str]] = (),
) -> dict[str, str]:
    """Unnumbered key -> canonical RS number, only when their connected component across all
    observed titles (existing rows, persisted former titles, all paper versions, and RSS
    announcements) holds exactly one RS number and one unnumbered key that also share a
    current document title and do not already coexist in `existing`."""
    existing_keys = {row["key"] for row in existing}
    existing_versions: dict[tuple[str, str], str] = {}
    for row in existing:
        node = ("rs", row["rs"]) if row.get("rs") else ("unnum", row["key"])
        existing_versions[node] = row.get("version") or "1.0"
    incoming_versions: dict[tuple[str, str], str] = {}
    for paper in papers:
        p_rs = paper.latest.rs or (paper.key if RS.fullmatch(paper.key) else "")
        node = ("rs", p_rs) if p_rs else ("unnum", paper.key)
        ver = paper.latest.version or "1.0"
        if node not in incoming_versions or _newer(ver, incoming_versions[node]):
            incoming_versions[node] = ver

    titles_of_id: dict[tuple[str, str], set[str]] = {}
    current_of_id: dict[tuple[str, str], set[str]] = {}
    ids_of_title: dict[str, set[tuple[str, str]]] = {}

    def link(kind: str, ident: str, raw_title: str, *, current: bool) -> None:
        norm = title_key(raw_title)
        if not ident or not norm:
            return
        node = (kind, ident)
        titles_of_id.setdefault(node, set()).add(norm)
        ids_of_title.setdefault(norm, set()).add(node)
        if current:
            current_of_id.setdefault(node, set()).add(norm)

    for row in existing:
        kind, ident = ("rs", row["rs"]) if row.get("rs") else ("unnum", row["key"])
        node = (kind, ident)
        is_current = node not in incoming_versions or _newer(
            row.get("version"), incoming_versions[node]
        )
        link(kind, ident, row.get("title") or row["key"], current=is_current)
        if not row.get("rs"):
            link(kind, ident, row["key"], current=is_current)
        for prev in _split_former_titles(row.get("former_titles")):
            link(kind, ident, prev, current=False)
    for paper in papers:
        p_rs = paper.latest.rs or (paper.key if RS.fullmatch(paper.key) else "")
        kind, ident = ("rs", p_rs) if p_rs else ("unnum", paper.key)
        node = (kind, ident)
        old_ver = existing_versions.get(node)
        is_current = old_ver is None or not _newer(old_ver, paper.latest.version or "1.0")
        link(kind, ident, paper.latest.title, current=is_current)
        for hit in paper.superseded:
            link(kind, ident, hit.title, current=False)
        if not p_rs:
            link(kind, ident, paper.key, current=is_current)
    for title, rs in seen_rs:
        if rs:
            link("rs", rs, title, current=False)

    aliases: dict[str, str] = {}
    visited: set[tuple[str, str]] = set()
    for start in titles_of_id:
        if start in visited:
            continue
        comp_rs: set[str] = set()
        comp_unnum: set[str] = set()
        stack = [start]
        visited.add(start)
        while stack:
            node = stack.pop()
            if node[0] == "rs":
                comp_rs.add(node[1])
            else:
                comp_unnum.add(node[1])
            for norm in titles_of_id.get(node, ()):
                for neighbor in ids_of_title.get(norm, ()):
                    if neighbor not in visited:
                        visited.add(neighbor)
                        stack.append(neighbor)
        if len(comp_rs) == 1 and len(comp_unnum) == 1:
            (the_rs,) = comp_rs
            (the_unnum,) = comp_unnum
            shares_current = bool(
                current_of_id.get(("rs", the_rs), set())
                & current_of_id.get(("unnum", the_unnum), set())
            )
            if shares_current and not (the_rs in existing_keys and the_unnum in existing_keys):
                aliases[the_unnum] = the_rs
    return aliases


def merge_review(
    papers: list[Paper],
    existing: list[dict[str, str]],
    seen_rs: Iterable[tuple[str, str]] = (),
) -> list[dict[str, str]]:
    """The review file's rows: a person's decisions are kept; a newer version updates its row
    (the decision stays: it is the same paper); a new paper starts undecided unless the
    suggestion is clear (include/exclude), which the person can still change."""
    seen_list = list(seen_rs)
    papers, doc_aliases = _route_known_document_ids(papers, existing)
    aliases = {**title_aliases(papers, existing, seen_list), **doc_aliases}
    papers = _combine_aliased_papers(papers, aliases)
    kept = {aliases.get(row["key"], row["key"]): row for row in existing}
    seen_by_rs: dict[str, list[str]] = {}
    for title, rs in seen_list:
        if rs:
            seen_by_rs.setdefault(rs, []).append(title_key(title))
    rows = []
    for paper in papers:
        hit = paper.latest
        paper_rs = hit.rs or (paper.key if RS.fullmatch(paper.key) else "")
        old = kept.pop(paper.key, None)
        old_superseded = old.get("superseded", "").split(";") if old else []
        old_former = _split_former_titles(old.get("former_titles")) if old else []
        canonical_rs = paper_rs or (old.get("rs", "") if old else "")
        extra_seen = seen_by_rs.get(canonical_rs, []) if canonical_rs else []
        if old and (
            _newer(old.get("version"), hit.version or "1.0")
            or (
                bool(old.get("rs"))
                and not hit.rs
                and not _newer(hit.version, old.get("version", ""))
            )
        ):
            # these results are older than (or lack the RS number of) what the file already names;
            # backfill rs/key and retain any differing historical titles
            older = [str(h.document_id) for h in (paper.latest, *paper.superseded)]
            merged_old = [s for s in [*old_superseded, *older] if s and s != old.get("document_id")]
            kept_norm = title_key(old.get("title") or old["key"])
            history = [
                *old_former,
                *(title_key(h.title) for h in (paper.latest, *paper.superseded)),
                *extra_seen,
            ]
            former = "|".join(dict.fromkeys(t for t in history if t and t != kept_norm))
            rows.append(
                {
                    **old,
                    "key": canonical_rs or old["key"],
                    "rs": canonical_rs,
                    "superseded": ";".join(dict.fromkeys(merged_old)),
                    "former_titles": former,
                }
            )
            continue
        decision = (
            old["decision"] if old else ("" if paper.suggestion == "review" else paper.suggestion)
        )
        raw_superseded = [
            *([old["document_id"]] if old else []),
            *old_superseded,
            *(str(h.document_id) for h in paper.superseded),
        ]
        current_id = str(hit.document_id)
        superseded = [s for s in raw_superseded if s and s != current_id]
        current_norm = title_key(hit.title)
        history = [
            *([title_key(old.get("title") or old["key"])] if old else []),
            *old_former,
            *(title_key(h.title) for h in paper.superseded),
            *extra_seen,
        ]
        former = "|".join(dict.fromkeys(t for t in history if t and t != current_norm))
        rows.append(
            {
                "decision": decision,
                "suggestion": paper.suggestion,
                "key": canonical_rs or paper.key,
                "rs": canonical_rs,
                "version": hit.version or "1.0",
                "date": hit.date.isoformat() if hit.date else "",
                "document_id": current_id,
                "topics": ";".join(paper.topics),
                "title": hit.title,
                "url": hit.url,
                "superseded": ";".join(dict.fromkeys(superseded)),
                "former_titles": former,
            }
        )
    for leftover in kept.values():  # papers not in these results stay as they are
        leftover_rs = leftover.get("rs", "")
        leftover_norm = title_key(leftover.get("title") or leftover["key"])
        leftover_history = [
            *_split_former_titles(leftover.get("former_titles")),
            *(seen_by_rs.get(leftover_rs, []) if leftover_rs else []),
        ]
        rows.append(
            {
                **leftover,
                "former_titles": "|".join(
                    dict.fromkeys(t for t in leftover_history if t and t != leftover_norm)
                ),
            }
        )
    return sorted(rows, key=lambda r: (r["date"], r["key"]), reverse=True)


def _newer(version: str | None, than: str) -> bool:
    def order(v: str | None) -> tuple[int, ...]:
        return tuple(int(p) for p in (v or "1.0").split("."))

    return bool(than) and order(version) > order(than)
