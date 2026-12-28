"""`Retriever.search(query, as_of, k)` (docs/DESIGN.md, "Phase 1 internals").

Modes (`RetrievalConfig.mode`):
- `vector`: nearest chunks by cosine distance (bge-m3).
- `keyword`: BM25 over the chunks' full-text index, the question stemmed with each chunk's own
  configuration (Swedish or English).
- `hybrid`: both rankings fused with Reciprocal Rank Fusion, plus a direct lookup of sections
  the question names ("6 kap. 2 a §"): up to `MAX_NAMED` of them come first, in the order the
  question names them.

With `translate`, an English question is translated to Swedish (retrieval/translate.py), only
when something uses it: keyword search then matches Swedish chunks with the Swedish text and
English pages with the original, and with `translated_vector` the law's vector ranking is
ordered by the Swedish text too. Scores are always against the original question.

With `rerank`, a cross-encoder (reranking/) reorders each ranking's top `rerank_depth`
candidates; with `mix="rerank"` the groups are merged into one ranking by its scores, which,
unlike cosine scores, compare across law and pages.

With `points`, a law section can be found through one of its numbered points (chunks of
kind 'point', corpus/chunking.py), in both of the law's rankings; the hit is still the
section, with the section's own text. With `meaning_lead`, the law section that leads the
ranking by meaning clearly is kept among the law's first two after fusion.

A question that implies a term without using it (retrieval/terms.py: keeping one's current
citizenship on becoming Swedish is dual citizenship) is searched with the term added.

Returns citable units, not chunks: when several chunks of one unit match, the best one
represents the unit (D2). Only wordings that apply on `as_of` are searched (D8, D5):
wordings waiting for a government decision, and withdrawn ones, never are.
"""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from datetime import date, datetime

import psycopg
from psycopg import sql

from permitnav import tracing
from permitnav.corpus.indexing import EMBEDDING_TABLES, to_pgvector
from permitnav.embedding.port import Embedder
from permitnav.negation import rules_out
from permitnav.parsing.references import CHAPTERLESS, named_units
from permitnav.reranking.port import Reranker
from permitnav.retrieval.terms import with_terms
from permitnav.retrieval.translate import Translator, is_swedish
from permitnav.retrieval.variants import collapse_variants, preferred_siblings, with_siblings


@dataclass(frozen=True)
class Hit:
    unit_id: str
    version_id: int
    chunk_id: int
    text: str
    # Cosine similarity of the chunk to the question, higher is better, in every mode (also
    # keyword): it orders the source groups and is comparable across modes.
    score: float
    authority: str
    heading: str
    url: str
    valid_from: date | None
    valid_to: date | None
    fetched_at: datetime  # when the crawler first saw this wording
    text_hash: str  # identical wordings (repeated page sections) share it
    rerank_score: float | None = None  # the reranker's, when reranking; orders the hits
    # Found through the wording's plain-language description (phase 5 experiment); `text` is
    # still the wording's own text, never the description.
    via_description: bool = False
    # Found through one of the section's numbered points; `text` is the section's own text.
    via_point: bool = False
    # Cosine similarity to the question's Swedish translation, where the search made one (None
    # otherwise). Only the relevance floor reads it: no ranking does, and `score` stays what
    # it was.
    translated_score: float | None = None


# Which wordings apply on a date (D8, D5). Web pages are dated by when the crawler saw them,
# in Swedish time, so the answer does not depend on the database session's time zone.
APPLIES_ON = """
    v.pending IS DISTINCT FROM 'starts'
    AND NOT v.withdrawn
    AND (
      (v.time_basis = 'valid'
        AND (v.valid_from IS NULL OR v.valid_from <= %(d)s)
        AND (v.valid_to IS NULL OR v.valid_to > %(d)s))
      OR (v.time_basis = 'observed'
        AND (v.observed_from AT TIME ZONE 'Europe/Stockholm')::date <= %(d)s
        AND (v.observed_to IS NULL
             OR (v.observed_to AT TIME ZONE 'Europe/Stockholm')::date > %(d)s))
    )
"""


# Source groups for mixing results: legal text, Migrationsverket's guidance (D22), and a
# catch-all ("other": every other source type, e.g. rulings and position papers later).
SOURCE_GROUPS: dict[str, tuple[str, ...]] = {
    "law": ("statute", "transitional"),
    "guidance": ("web_page",),
}
LISTED_TYPES = tuple(t for types in SOURCE_GROUPS.values() for t in types)


MODES = ("vector", "keyword", "hybrid")
RRF_K = 60  # the usual Reciprocal Rank Fusion constant: 1 / (60 + rank)
# Named sections placed first, so a range ("10 kap. 1–17 §§") cannot fill every slot.
MAX_NAMED = 3


@dataclass(frozen=True)
class RetrievalConfig:
    mode: str = "hybrid"  # vector | keyword | hybrid
    strategy: str = "structure"  # which chunks to search
    # Phase 5 experiment: a further ranking of law sections by their plain-language
    # descriptions (chunks of kind 'description', made by `permitnav describe`), fused in
    # with this weight (hybrid only). 0: descriptions are ignored everywhere. Mixed into the
    # same pool as the legal text they dominated it (short plain text scores higher against
    # any question), so they get a ranking of their own.
    description_weight: float = 0.0
    # "interleave": search law and guidance separately and alternate the results, so pages in
    # the question's language cannot push the (Swedish) law out of the top k. "none": one
    # ranking over everything.
    mix: str = "interleave"  # or "none", or "rerank" (one ranking by reranker score)
    candidates: int = 50  # per ranking, before fusion (hybrid)
    # Translate English questions to Swedish for keyword search (needs a Translator), and with
    # translated_vector also for the law's vector ranking.
    translate: bool = False
    translated_vector: bool = False
    # Hybrid: for English questions, a third ranking in the page group, ordered by the Swedish
    # translation's vector and fused with this weight, so Swedish-only pages (no English
    # twin) can reach English questions. 0 = off. Over all pages it crowded out English twins
    # (English readers' page sources in English 73% -> 41%), so by default it covers only
    # sections of pages that have no English version.
    translated_page_weight: float = 0.0
    translated_pages_untranslated_only: bool = True
    # One slot per near-duplicate page section (the same section on the employee, artist,
    # seasonal-worker… pages; retrieval/variants.py). Measured in phase 2 slice 5: recall
    # unchanged, but without it 36 of 512 top-8 slots on the dev set held such a copy.
    collapse_variants: bool = True
    # Reorder each ranking's top candidates with a cross-encoder (needs a Reranker). Measured in
    # phase 2 slice 6: R@5 0.55 -> 0.61 at depth 20 (agency items 0.38 -> 0.62-0.75), at about
    # 4 s per question on the Mac GPU; off by default until the phase 3 hosting decision.
    rerank: bool = False
    rerank_depth: int = 20
    # Slots for the "other" group (rulings, later position papers), placed last among the k
    # results: they complement the law and the guidance instead of taking a third of the
    # places in the interleaving (phase 3: with equal shares, dev R@5 fell 0.53 -> 0.46).
    # None gives the group an equal share, as before.
    other_slots: int | None = 1
    # The rank the "other" slots start at (1-based), the same whatever k a caller asks for,
    # so the eval (k=10) and the answerer (k=8) see the same ranking: the answer's k.
    other_rank: int = 8
    # Slots for position papers of their own (phase 4 experiment): 0 leaves them in "other",
    # competing with the rulings for its slot; n gives them a group and n slots from
    # `paper_rank`, before the "other" slots.
    paper_slots: int = 0
    paper_rank: int = 7
    # With paper slots: prefer the paper sections that cite one of the top n law sections found
    # (a paper interprets the law it cites), over the best match among all papers. 0: off.
    paper_follow_law: int = 0
    # Hybrid: the keyword ranking's weight in the fusion, relative to the vector ranking's 1.
    # 0 keeps only the vector ranking and the lookup of sections the question names. Measured
    # in phase 2 (dev set, 48 items): without translation R@5 0.47 at 0, 0.46 at 0.3, 0.40 at
    # 1, since an English question's words don't occur in the Swedish law; with translation
    # 0.56 at 0.5 (slice 4), the CLI's default. The default here stays offline: 0.
    keyword_weight: float = 0.0
    # A law section's numbered points are searched beside the section as a whole (chunks of
    # kind 'point', made by `permitnav index`): a section that lists unrelated cases is found
    # by the case the question is about. Off: such chunks are ignored, as where none exist.
    points: bool = False
    # Hybrid, law only: when the first law section by meaning leads the second by at least
    # this much (cosine), it is kept within the law's first KEPT_WITHIN places after fusion.
    # Reciprocal Rank Fusion flattens a clear lead: a section the word ranking misses loses
    # to any section both rankings place in their first thirty. 0: off. Without the
    # condition the rule was measured and dropped twice (it promotes a section in most
    # questions, and that section is an expected one in about a third of them).
    meaning_lead: float = 0.0


KEPT_WITHIN = 2  # of the three or four places the law has among eight sources


class Retriever:
    def __init__(
        self,
        conn: psycopg.Connection,
        embedder: Embedder,
        config: RetrievalConfig | None = None,
        translator: Translator | None = None,
        reranker: Reranker | None = None,
    ) -> None:
        self._conn = conn
        self._embedder = embedder
        self._translator = translator
        self._reranker = reranker
        self._citations: dict[int, set[str]] = {}
        self._vectors: dict[str, str] = {}  # query text -> vector, see _embed
        self._lead_kept = False  # the lead rule moved a section in the search under way
        self._swedish_vector: str | None = None  # the translation's, in the search under way
        self.config = config or RetrievalConfig()
        if self.config.rerank and reranker is None:
            raise ValueError("rerank=True needs a reranker")
        if self.config.mix == "rerank" and not self.config.rerank:
            raise ValueError('mix="rerank" needs rerank=True')
        if self.config.rerank_depth < 1:
            raise ValueError("rerank_depth must be >= 1")
        if self.config.translate and translator is None:
            raise ValueError("translate=True needs a translator")
        if self.config.translated_vector and not self.config.translate:
            raise ValueError("translated_vector needs translate=True")
        if self.config.mode not in MODES:
            raise ValueError(f"unknown retrieval mode {self.config.mode!r}; one of {MODES}")
        if self.config.mix not in ("interleave", "none", "rerank"):
            raise ValueError(f"unknown mix {self.config.mix!r}")
        if self.config.keyword_weight < 0 or self.config.candidates < 1:
            raise ValueError("keyword_weight must be >= 0 and candidates >= 1")
        if self.config.translated_page_weight < 0:
            raise ValueError("translated_page_weight must be >= 0")
        if self.config.meaning_lead < 0:
            raise ValueError("meaning_lead must be >= 0")
        if self.config.translated_page_weight > 0 and not self.config.translate:
            raise ValueError("translated_page_weight needs translate=True")
        table = EMBEDDING_TABLES.get(embedder.model_id)
        if table is None:
            raise ValueError(f"no embedding table for model {embedder.model_id!r}")
        self._table = table

    def search(self, query: str, as_of: date | None = None, k: int = 5) -> list[Hit]:
        """The k best units, each represented by its best-matching chunk. Units with
        identical text (Migrationsverket repeats sections across pages) appear once.

        Exact search: every chunk that passes the filters is scored, then the best chunk per
        unit is kept. (An approximate HNSW scan returns its nearest rows before filtering,
        so filters could leave fewer than k; at this corpus size exact search is fast.)
        """
        as_of = as_of or date.today()
        with tracing.span(
            "retrieve",
            "retriever",
            **{
                "permitnav.k": k,
                "permitnav.mode": self.config.mode,
                "permitnav.rerank": self.config.rerank,
                "permitnav.points": self.config.points,
                "permitnav.meaning_lead": self.config.meaning_lead,
            },
        ) as current:
            tracing.text(current, input=query)
            self._lead_kept = False
            self._swedish_vector = None
            # Terms the question implies (retrieval/terms.py); not for a tool's own search.
            hits = self._with_translated_scores(self._search_all(with_terms(query), as_of, k))
            translated = [h.translated_score for h in hits if h.translated_score is not None]
            tracing.set_attributes(
                current,
                **{
                    # What the two law options did to this result (counts, never text): how
                    # many of the sources were found through a point, and whether the lead
                    # rule moved a section. The settings alone do not say: a corpus without
                    # points yet has `points` on and none found.
                    "permitnav.point_hits": sum(1 for h in hits if h.via_point),
                    "permitnav.lead_kept": self._lead_kept,
                    "permitnav.hits": len(hits),
                    # The best score, not the first hit's: named sections come first.
                    "permitnav.top_score": round(max(h.score for h in hits), 4) if hits else None,
                    # The same against the question's translation; none without one. The
                    # relevance floor reads both (answerer._relevant, _declined).
                    "permitnav.top_score_translated": (
                        round(max(translated), 4) if translated else None
                    ),
                    "permitnav.units": [h.unit_id for h in hits],  # ids, never text
                },
            )
            return hits

    # --- tools for a second search (phase 5) -------------------------------------------------

    def search_types(
        self, query: str, as_of: date, k: int, source_types: tuple[str, ...]
    ) -> list[Hit]:
        """A targeted search inside some source types (the `search_rules` tool): the same
        hybrid ranking as one group of `search`, with the query a model wrote."""
        with tracing.span(
            "retrieve", "retriever", **{"permitnav.k": k, "permitnav.tool": "search_rules"}
        ) as current:
            tracing.text(current, input=query)
            vector = self._embed(query)
            swedish = query
            if self._translator is not None and self._uses_translation() and not is_swedish(query):
                swedish = self._translator.translate(query)
            hits = self._ranking((swedish, query), vector, as_of, k, source_types, False, None)
            hits = hits[:k]
            tracing.set_attributes(
                current,
                **{"permitnav.hits": len(hits), "permitnav.units": [h.unit_id for h in hits]},
            )
            return hits

    def rank_units(self, query: str, as_of: date, units: list[str], k: int) -> list[Hit]:
        """The k of the given units whose wording on `as_of` is closest to the query in
        meaning (`follow_citations` and `get_section`). Units with no wording then are left
        out."""
        if not units or k <= 0:
            return []
        return self._search(self._embed(query), as_of, k, None, units=list(units))[:k]

    def section_headings(self, chapter_prefix: str, as_of: date) -> list[tuple[str, str]]:
        """(unit id, heading) of the statute sections in force on `as_of` whose ids start
        with `chapter_prefix` (e.g. "sfs:2005:716/5kap/"), for a table of contents."""
        rows = self._conn.execute(
            "SELECT DISTINCT u.id, u.heading FROM unit u JOIN unit_version v ON v.unit_id = u.id"
            " WHERE u.source_type = 'statute' AND u.id LIKE %s AND NOT v.withdrawn"
            " AND (v.valid_from IS NULL OR v.valid_from <= %s)"
            " AND (v.valid_to IS NULL OR v.valid_to > %s)",
            (chapter_prefix + "%", as_of, as_of),
        ).fetchall()
        return [(row[0], row[1]) for row in rows]

    def cited_sections(self, hit: Hit) -> set[str]:
        """The statute sections a hit's wording cites."""
        return self._cites(hit.version_id)

    def _embed(self, text: str) -> str:
        if text in self._vectors:
            return self._vectors[text]
        with tracing.span(
            "embed", "embedding", **{"gen_ai.request.model": self._embedder.model_id}
        ):
            vector = to_pgvector(self._embedder.embed_query(text))
        if len(self._vectors) >= 64:  # a few questions' worth: a second search reuses them
            self._vectors.clear()
        self._vectors[text] = vector
        return vector

    def _search_all(self, query: str, as_of: date, k: int) -> list[Hit]:
        vector = self._embed(query)
        swedish = query
        if self._translator is not None and self._uses_translation() and not is_swedish(query):
            swedish = self._translator.translate(query)
        keyword = (swedish, query)  # (text for Swedish chunks, text for English chunks)
        law_order = None  # the vector the law is ordered by, when not the question's own
        swedish_vector = None
        if swedish != query and (self.config.translated_vector or self._page_translation()):
            swedish_vector = self._swedish_vector = self._embed(swedish)
        if self.config.translated_vector:
            law_order = swedish_vector
        page_order = swedish_vector if self._page_translation() else None
        first: list[Hit] = []
        named = named_units(query) if self.config.mode == "hybrid" else []
        if named:
            found = {
                h.unit_id: h for h in self._search(vector, as_of, len(named), None, units=named)
            }
            first = [found[u] for u in named if u in found][:MAX_NAMED]
        depth = k + len(first)  # room for results the named sections duplicate
        # Collapsing variants removes results, so rank deeper first and cut after.
        fetch = 3 * depth if self.config.collapse_variants else depth
        if self.config.rerank:
            fetch = max(fetch, self.config.rerank_depth)

        def ranked(types, exclude, order_vector, extra_order=None):
            hits = self._ranking(
                keyword,
                vector,
                as_of,
                fetch,
                types,
                exclude,
                order_vector,
                extra_order,
                keep_lead=True,
            )
            if self.config.rerank:  # the top candidates reordered; the rest kept after them
                cut = self.config.rerank_depth
                hits = self._rerank(query, hits[:cut]) + hits[cut:]
            if self.config.collapse_variants:
                hits = self._with_translated_scores(hits)  # a group shows one page, has the best
                use_named = not rules_out(query)
                missing = preferred_siblings(hits, query, use_named=use_named)
                if missing:  # the general (or named) page's section, when it exists on the date
                    ids = [unit for units in missing.values() for unit in units]
                    found = self._search(vector, as_of, len(ids), None, units=ids, copies=True)
                    hits = with_siblings(hits, found)
                hits = collapse_variants(hits, query, use_named=use_named)
            return hits[:depth]

        if self.config.mix == "none":
            rest = ranked(None, False, None)
        else:
            papers = ("position_paper",) if self.config.paper_slots else ()
            groups = [(t, False) for t in SOURCE_GROUPS.values()]
            if papers:
                groups.append((papers, False))
            groups.append((LISTED_TYPES + papers, True))
            rankings = [
                ranked(
                    t,
                    x,
                    law_order if t == SOURCE_GROUPS["law"] else None,
                    page_order if t == SOURCE_GROUPS["guidance"] else None,
                )
                for t, x in groups
            ]
            other: list[Hit] = []
            if self.config.other_slots is not None:  # the last group is "other"
                other = rankings.pop()[: self.config.other_slots]
            paper_hits: list[Hit] = []
            if papers:  # the group before "other"
                paper_hits = rankings.pop()[: self.config.paper_slots]
                follow = self.config.paper_follow_law
                law_hits = rankings[0] if rankings else []  # the law group comes first
                if follow and law_hits:
                    laws = {h.unit_id for h in law_hits[:follow]}
                    deep = self._ranking(  # past the first few: all candidates
                        keyword, vector, as_of, max(fetch, self.config.candidates), papers, False,
                        None,
                    )  # fmt: skip
                    citing = [h for h in deep if self._cites(h.version_id) & laws]
                    paper_hits = (citing or paper_hits)[: self.config.paper_slots]
            rankings = [hits for hits in rankings if hits]
            if self.config.mix == "rerank":  # one ranking: reranker scores compare across groups
                rest = sorted((hit for hits in rankings for hit in hits), key=_by_rerank_score)
            else:
                # The best-matching group first: by reranker score when reranking.
                rankings.sort(key=lambda hits: -_order_score(hits[0], self.config.rerank))
                rest = [
                    hits[position]
                    for position in range(depth)
                    for hits in rankings
                    if position < len(hits)
                ]
            if other or paper_hits:  # fixed ranks, never in place of a section the question names
                ordered = _unique(first + rest)
                named = len(_unique(first))
                if paper_hits:
                    at = max(named, min(k, self.config.paper_rank) - len(paper_hits))
                    ordered = _unique(ordered[:at] + paper_hits + ordered[at:])
                    named = max(named, at + len(paper_hits))
                if other:
                    at = max(named, min(k, self.config.other_rank) - len(other))
                    ordered = _unique(ordered[:at] + other + ordered[at:])
                return ordered[:k]
        return _unique(first + rest)[:k]

    def _with_translated_scores(self, hits: list[Hit]) -> list[Hit]:
        """The hits, in their order, each with its score against the question's translation,
        when this search embedded one: its wording's best chunk, points included, as in a
        ranking. Those that have one keep it (a variant group's best). No model call."""
        missing = [h.version_id for h in hits if h.translated_score is None]
        if self._swedish_vector is None or not missing:
            return hits
        rows = self._conn.execute(
            sql.SQL(
                "SELECT c.version_id, max(1 - (e.embedding <=> %(q)s::vector))"
                " FROM chunk c JOIN {table} e ON e.chunk_id = c.id"
                " WHERE c.version_id = ANY(%(versions)s) AND c.strategy = %(strategy)s"
                " AND (c.kind = 'text' OR (%(points)s AND c.kind = 'point'))"
                " GROUP BY c.version_id"
            ).format(table=sql.Identifier(self._table)),
            {
                "q": self._swedish_vector,
                "versions": missing,
                "strategy": self.config.strategy,
                "points": self.config.points,
            },
        ).fetchall()
        scores = dict(rows)
        return [
            dataclasses.replace(h, translated_score=scores.get(h.version_id))
            if h.translated_score is None
            else h
            for h in hits
        ]

    def _rerank(self, question: str, hits: list[Hit]) -> list[Hit]:
        assert self._reranker is not None
        with tracing.span("rerank", "span", **{"permitnav.candidates": len(hits)}):
            scores = self._reranker.score(question, [h.text for h in hits])
        scored = [dataclasses.replace(h, rerank_score=s) for h, s in zip(hits, scores, strict=True)]
        return sorted(scored, key=_by_rerank_score)  # stable: ties keep their order

    def _page_translation(self) -> bool:
        return (
            self.config.mode == "hybrid"
            and self.config.translated_page_weight > 0
            and self.config.mix != "none"
        )

    def _uses_translation(self) -> bool:
        """Translation costs a model call: only when keyword search or the law's vector
        ordering will use it."""
        config = self.config
        if not config.translate:
            return False
        keyword_runs = config.mode == "keyword" or (
            config.mode == "hybrid" and config.keyword_weight > 0
        )
        # The law is ordered by the translation whenever groups are searched separately.
        return (
            keyword_runs
            or (config.translated_vector and config.mix != "none")
            or self._page_translation()
        )

    def _cites(self, version_id: int) -> set[str]:
        """The statute sections a stored wording cites ("5 kap. 3 j § utlänningslagen"),
        worked out once per wording. A ruling's citations of a statute without chapters are
        left out: the Citizenship Act was renumbered on 2026-06-06, and the citation is
        followed to the wording that applies on the question's date, so a 2023 ruling's
        "12 §" would bring in today's 12 § (on children), not the waiver it applied. Its
        links (`unit_link`, kind 'cites') resolve on its decision date instead."""
        if version_id not in self._citations:
            row = self._conn.execute(
                "SELECT v.text, u.source_type FROM unit_version v JOIN unit u ON u.id = v.unit_id"
                " WHERE v.id = %s",
                (version_id,),
            ).fetchone()
            cited = set(named_units(row[0])) if row else set()
            if row and row[1] == "ruling":
                cited = {u for u in cited if u.split("/", 1)[0] not in CHAPTERLESS}
            self._citations[version_id] = cited
        return self._citations[version_id]

    def _ranking(
        self,
        keyword: tuple[str, str],
        vector: str,
        as_of: date,
        k: int,
        types: tuple[str, ...] | None,
        exclude: bool,
        order_vector: str | None,
        extra_order: str | None = None,
        keep_lead: bool = False,
    ) -> list[Hit]:
        """One group's ranking. `extra_order`: a further vector ranking (the translated
        question, for pages) fused in with translated_page_weight. `keep_lead`: apply the
        lead rule (meaning_lead) to the law; only the first search asks for it, so a tool's
        search with a query a model wrote ranks as it did."""
        mode = self.config.mode
        if mode == "vector":
            return self._search(vector, as_of, k, types, exclude, order_vector=order_vector)
        if mode == "keyword":
            return self._search(vector, as_of, k, types, exclude, keyword=keyword)
        depth = max(self.config.candidates, k)
        rankings = [self._search(vector, as_of, depth, types, exclude, order_vector=order_vector)]
        weights = [1.0]
        if self.config.keyword_weight > 0:
            rankings.append(self._search(vector, as_of, depth, types, exclude, keyword=keyword))
            weights.append(self.config.keyword_weight)
        if self.config.description_weight > 0:
            rankings.append(self._search(vector, as_of, depth, types, exclude, kind="description"))
            weights.append(self.config.description_weight)
        if extra_order is not None:  # scores stay against the question's own vector
            rankings.append(
                self._search(
                    vector,
                    as_of,
                    depth,
                    types,
                    exclude,
                    order_vector=extra_order,
                    untranslated_only=self.config.translated_pages_untranslated_only,
                )
            )
            weights.append(self.config.translated_page_weight)
        fused = fuse(rankings, weights)
        # Not when the law is ordered by another vector (translated_vector): a hit's score
        # is against the question's own vector, so it would not be that ranking's lead.
        if (
            keep_lead
            and self.config.meaning_lead > 0
            and types == SOURCE_GROUPS["law"]
            and not exclude
            and order_vector is None
        ):
            kept = keep_clear_lead(rankings[0], fused, self.config.meaning_lead)
            self._lead_kept = self._lead_kept or kept is not fused
            fused = kept
        return fused[:k]

    def _search(
        self,
        vector: str,
        as_of: date,
        k: int,
        source_types: tuple[str, ...] | None,
        exclude: bool = False,
        keyword: tuple[str, str] | None = None,
        units: list[str] | None = None,
        order_vector: str | None = None,
        untranslated_only: bool = False,
        kind: str = "text",
        copies: bool = False,
    ) -> list[Hit]:
        """One ranking: by cosine distance, or by BM25 when `keyword` (the question's text for
        Swedish and for English chunks) is given. `units` restricts it to those units.
        `order_vector` orders a vector ranking by another vector (the translated question);
        the score stays against `vector`. `copies`: keep units with identical text apart (a
        lookup of named units wants each of them, not one per text)."""
        keyword_ctes = sql.SQL("")
        keyword_join = sql.SQL("")
        keyword_where = sql.SQL("")
        order = sql.SQL(
            "e.embedding <=> %(oq)s::vector" if order_vector else "e.embedding <=> %(q)s::vector"
        )
        if keyword is not None:
            keyword_ctes = sql.SQL(KEYWORD_CTES).format(  # pyright: ignore[reportArgumentType]
                applies=sql.SQL(APPLIES_ON),  # pyright: ignore[reportArgumentType]
                in_group=sql.SQL(IN_GROUP),  # pyright: ignore[reportArgumentType]
            )
            keyword_join = sql.SQL(
                "JOIN queries kq ON kq.cfg = c.ts_config JOIN corpus co ON co.cfg = c.ts_config"
            )
            keyword_where = sql.SQL("AND c.tsv @@ kq.tsq")
            order = sql.SQL(NEGATIVE_BM25)
        rows = self._conn.execute(
            sql.SQL(
                """
                WITH {keyword_ctes} {twinned}
                scored AS MATERIALIZED (
                  SELECT u.id AS unit_id, v.id AS version_id, c.id AS chunk_id,
                         -- A chunk that only finds its wording (a description, a point) is
                         -- never the text given on: the wording's own text is, and for a
                         -- point of a long section the piece of it that holds the point.
                         CASE WHEN c.kind = 'text' THEN c.text ELSE (
                           SELECT t.text FROM chunk t WHERE t.version_id = c.version_id
                             AND t.strategy = c.strategy AND t.kind = 'text'
                           -- The piece that holds the point's first paragraph (a point
                           -- with sub-points can run over two pieces), cut from the
                           -- chunk's own heading line: a unit's heading can be renamed
                           -- after its chunks were made.
                           ORDER BY (c.kind = 'point' AND strpos(t.text, split_part(
                                      substr(c.text, strpos(c.text, E'\n\n') + 2),
                                      E'\n\n', 1)) > 0) DESC,
                                    t.ordinal LIMIT 1) END AS text,
                         c.kind = 'description' AS via_description,
                         c.kind = 'point' AS via_point,
                         v.text_hash,
                         e.embedding <=> %(q)s::vector AS distance,
                         {order} AS rank_key,
                         u.authority, u.heading, u.url, v.valid_from, v.valid_to, v.observed_from
                  FROM {table} e
                  JOIN chunk c ON c.id = e.chunk_id
                  JOIN unit_version v ON v.id = c.version_id
                  JOIN unit u ON u.id = v.unit_id
                  {keyword_join}
                  WHERE c.strategy = %(strategy)s AND {applies} {keyword_where}
                    AND (c.kind = %(kind)s OR (%(points)s AND c.kind = 'point'))
                    AND (%(types)s::text[] IS NULL
                         OR (u.source_type = ANY(%(types)s::text[])) <> %(exclude)s)
                    AND (%(units)s::text[] IS NULL OR u.id = ANY(%(units)s::text[]))
                    AND (NOT %(untranslated)s OR (u.language = 'sv' AND {no_twin}))
                ),
                best_per_unit AS (
                  SELECT DISTINCT ON (unit_id) * FROM scored ORDER BY unit_id, rank_key, chunk_id
                ),
                -- The site repeats identical sections on many pages; keep one per text.
                best AS (
                  SELECT DISTINCT ON (text_hash, CASE WHEN %(copies)s THEN unit_id END) *
                  FROM best_per_unit
                  ORDER BY text_hash, CASE WHEN %(copies)s THEN unit_id END, rank_key, unit_id
                )
                SELECT unit_id, version_id, chunk_id, text, 1 - distance, authority, heading,
                       url, valid_from, valid_to, observed_from, text_hash, NULL, via_description,
                       via_point
                FROM best ORDER BY rank_key, unit_id LIMIT %(k)s
                """
            ).format(
                no_twin=sql.SQL(NO_LIVE_ENGLISH_TWIN),
                twinned=sql.SQL(TWINNED_CTE),
                keyword_ctes=keyword_ctes,
                order=order,
                table=sql.Identifier(self._table),
                keyword_join=keyword_join,
                applies=sql.SQL(APPLIES_ON),  # pyright: ignore[reportArgumentType]
                keyword_where=keyword_where,
            ),
            {
                "q": vector,
                "oq": order_vector,
                "untranslated": untranslated_only,
                "copies": copies,
                "strategy": self.config.strategy,
                "kind": kind,
                # Points find a section in a ranking of its group; a lookup of given units
                # (sections the question names, a page's siblings) is of whole sections.
                "points": self.config.points and kind == "text" and units is None,
                "d": as_of,
                "k": k,
                "types": list(source_types) if source_types else None,
                "exclude": exclude,
                "units": units,
                "text_sv": _plain(keyword[0] if keyword else ""),
                "text_en": _plain(keyword[1] if keyword else ""),
            },
        ).fetchall()
        return [Hit(*row) for row in rows]


# A Swedish page with no English version that still exists: no twin recorded from either
# side (the Swedish page's hreflang, or an English page naming it) whose sections are still
# observed. A twin that disappeared from the site no longer counts. The Swedish pages that do
# have a live twin are worked out once per query (TWINNED_CTE): as a subquery per unit this
# was the slowest part of a search on the server (0.4-0.9 s of about 1.5 s in the database).
TWINNED_CTE = """
twinned AS MATERIALIZED (
  SELECT DISTINCT pair.document
  FROM (SELECT document, translation AS twin FROM page_translation WHERE language = 'sv'
        UNION ALL
        SELECT translation, document FROM page_translation WHERE language = 'en') AS pair
  JOIN unit tu ON tu.document = pair.twin AND tu.language = 'en'
  JOIN unit_version tv ON tv.unit_id = tu.id AND tv.observed_to IS NULL
  WHERE %(untranslated)s
),
"""
NO_LIVE_ENGLISH_TWIN = "NOT EXISTS (SELECT 1 FROM twinned tw WHERE tw.document = u.document)"


# BM25 over the chunks of one strategy whose wording applies on the date, the statistics
# included. The question is stemmed once per text-search configuration (its Swedish text with
# `swedish`, its original with `english`); each chunk is matched with the configuration it was
# indexed with. Document frequencies come from the GIN index;
# length is the number of distinct lexemes. k1 = 1.2
# (term-frequency saturation) and b = 0.75 (length normalisation), the usual defaults.
IN_GROUP = """(%(types)s::text[] IS NULL
  OR (u.source_type = ANY(%(types)s::text[])) <> %(exclude)s)"""
KEYWORD_CTES = """
terms AS (
  SELECT DISTINCT q.cfg, t.lexeme
  FROM (VALUES ('swedish'::regconfig, %(text_sv)s), ('english'::regconfig, %(text_en)s))
         AS q(cfg, text),
       LATERAL unnest(to_tsvector(q.cfg, q.text)) AS t
),
-- The chunks of the group being searched (its source types) whose wording applies on the date,
-- worked out once: the collection statistics and every term's document frequency read it,
-- instead of each joining chunk, wording and unit again (per term, that was half of a keyword
-- ranking's time).
eligible AS MATERIALIZED (
  SELECT c.id, c.ts_config AS cfg, length(c.tsv) AS len
  FROM chunk c JOIN unit_version v ON v.id = c.version_id JOIN unit u ON u.id = v.unit_id
  WHERE c.strategy = %(strategy)s AND {applies} AND {in_group} AND c.kind = 'text'
),
-- Collection statistics of that group, not of every source: each group is ranked on its own,
-- so adding one kind of source (e.g. position papers) must not shift how another is ranked.
corpus AS MATERIALIZED (
  SELECT cfg, count(*) AS n, avg(len) AS avglen FROM eligible GROUP BY cfg
),
df AS MATERIALIZED (
  SELECT t.cfg, t.lexeme, count(*) AS df
  FROM terms t
  JOIN chunk c ON c.ts_config = t.cfg AND c.tsv @@ quote_literal(t.lexeme)::tsquery
  JOIN eligible e ON e.id = c.id
  GROUP BY t.cfg, t.lexeme
),
queries AS (
  SELECT cfg, string_agg(quote_literal(lexeme), ' | ')::tsquery AS tsq FROM terms GROUP BY cfg
),
"""
NEGATIVE_BM25 = """-(
  SELECT sum(
    ln(1 + (co.n - d.df + 0.5) / (d.df + 0.5))
    * cardinality(x.positions) * (1.2 + 1)
    / (cardinality(x.positions)
       + 1.2 * (1 - 0.75 + 0.75 * length(c.tsv) / NULLIF(co.avglen, 0))))
  FROM unnest(c.tsv) AS x JOIN df d ON d.cfg = c.ts_config AND d.lexeme = x.lexeme
)"""


def _order_score(hit: Hit, reranked: bool) -> float:
    if not reranked:
        return hit.score
    return hit.rerank_score if hit.rerank_score is not None else float("-inf")


def _by_rerank_score(hit: Hit) -> tuple[bool, float]:
    """Highest reranker score first; hits the reranker did not score after all scored ones.
    (Raw scores can be negative, so a missing score is not 0.)"""
    return (hit.rerank_score is None, -(hit.rerank_score or 0.0))


def fuse(rankings: list[list[Hit]], weights: list[float] | None = None) -> list[Hit]:
    """Reciprocal Rank Fusion: each ranking adds weight / (RRF_K + rank) to an item's score.
    Items are identified by their text, so an identical copy found by the other ranking
    counts as the same item; the first ranking's unit represents it."""
    scores: dict[str, float] = {}
    chosen: dict[str, Hit] = {}
    for ranking, weight in zip(rankings, weights or [1.0] * len(rankings), strict=True):
        for rank, hit in enumerate(ranking, start=1):
            scores[hit.text_hash] = scores.get(hit.text_hash, 0.0) + weight / (RRF_K + rank)
            chosen.setdefault(hit.text_hash, hit)
    order = sorted(scores, key=lambda h: (-scores[h], chosen[h].unit_id))
    return [chosen[h] for h in order]


def keep_clear_lead(by_meaning: list[Hit], fused: list[Hit], lead: float) -> list[Hit]:
    """`fused` with the first of `by_meaning` within its first KEPT_WITHIN places, when that
    one leads the second by meaning by at least `lead`; otherwise `fused` as it is."""
    if len(by_meaning) < 2 or by_meaning[0].score - by_meaning[1].score < lead:
        return fused
    first = by_meaning[0]
    if any(hit.text_hash == first.text_hash for hit in fused[:KEPT_WITHIN]):
        return fused
    rest = [hit for hit in fused if hit.text_hash != first.text_hash]
    return rest[: KEPT_WITHIN - 1] + [first] + rest[KEPT_WITHIN - 1 :]


def _unique(hits: list[Hit]) -> list[Hit]:
    seen: set[str] = set()
    out = []
    for hit in hits:
        if hit.unit_id not in seen and hit.text_hash not in seen:
            seen |= {hit.unit_id, hit.text_hash}
            out.append(hit)
    return out


def _plain(text: str) -> str:
    """Question text for to_tsvector: backslashes would break the quoted lexemes."""
    return text.replace("\\", " ")


def units_with_same_text(conn: psycopg.Connection, unit_id: str, as_of: date) -> set[str]:
    """Other units whose wording on a date is identical to this unit's."""
    rows = conn.execute(
        sql.SQL(
            """
            SELECT DISTINCT v.unit_id FROM unit_version v
            WHERE {applies} AND v.unit_id <> %(u)s AND v.text_hash IN (
              SELECT v.text_hash FROM unit_version v WHERE v.unit_id = %(u)s AND {applies})
            """
        ).format(applies=sql.SQL(APPLIES_ON)),  # pyright: ignore[reportArgumentType]
        {"u": unit_id, "d": as_of},
    ).fetchall()
    return {row[0] for row in rows}


def units_applying_on(conn: psycopg.Connection, as_of: date) -> set[str]:
    """Units that have a wording applying on a date: the only ones search can return."""
    rows = conn.execute(
        sql.SQL("SELECT DISTINCT v.unit_id FROM unit_version v WHERE {applies}").format(
            applies=sql.SQL(APPLIES_ON)  # pyright: ignore[reportArgumentType]
        ),
        {"d": as_of},
    ).fetchall()
    return {row[0] for row in rows}
