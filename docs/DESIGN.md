# PermitNav design

The design decisions behind [`ROADMAP.md`](../ROADMAP.md). The roadmap says what gets built and in what order; this file says how the key parts work and why. Facts about the sources (formats, APIs, copyright, crawling rules, the AI Act) are in [`research/source-facts.md`](research/source-facts.md).

Decided 2026-11-19. Each decision has an ID (D1–D23) so code, issues and commits can refer to it. To change a decision, edit it here and add the date and the reason.

---

## Scope

### D1. What the first version covers

- **In:** work permits (including the EU Blue Card), family members of work-permit holders, permanent residence (PUT) and EU long-term resident status.
- **Later:** study permits and citizenship.
- **Out entirely:** asylum, protection status and deportation. The assistant says it doesn't cover them and points to Migrationsverket.

Why: every topic in scope needs golden questions, sources and time handling. Asylum is the most sensitive area and the one most driven by discretion, which is where the assistant would help least and could harm most.

---

## Data model

### D2. A "source" is a citable unit

The unit of retrieval, citation, verification and evaluation is the **citable unit**, independent of chunking:

| Source type | Citable unit | Example ID |
|---|---|---|
| Statute or ordinance | One section (§) | `sfs:2005:716/6kap/2§` |
| Transitional provision | One numbered point in an amending act | `sfs:2026:385/övergång/1` |
| Position paper | One heading section | `rs:RS/005/2022/3` |
| MIG ruling | The whole ruling | `mig:2023:1` |
| Migrationsverket web page | One heading section | `web:sv/arbeta-i-sverige/…#krav` |

A web section's anchor is the site's own heading anchor (`h-Krav…`, made from the heading text). Ids that page components generate (`card-header-4Y2vfY9CK1nvwnbX`) can change on any publish, so for those, and for headings with no id, the anchor is made from the heading text instead. The link still uses the element id the page has today.

Chunks record which unit they belong to. Metrics, citations and the golden set use unit IDs, never chunk IDs, so the chunking strategy can change without invalidating the evals.

### D3. Three layers: unit, version, chunk

```
unit            stable identity: id, source_type, authority_level, law/chapter/section, language
 └─ unit_version   one row per wording: text, valid_from, valid_to, amended_by, evidence
     └─ chunk         built from a unit_version: text, embedding, tsvector
```

- **`unit`:** the stable ID from D2, plus fields that never change: source type, authority level (law / ordinance / position paper / ruling / web page) and language.
- **`unit_version`:** the text as it reads in one period.
  - `valid_from` and `valid_to` (empty while current).
  - No stored status: whether a wording is upcoming, applies or no longer applies depends on the date asked about, so it is computed from `valid_from` / `valid_to` (changed 2026-11-20 after the time-model prototype; see Phase 1 internals).
  - `amended_by`: the SFS number of the act that introduced this wording.
  - `evidence`: a reference to the raw fetch it came from.
- **`chunk`:** always built from a `unit_version`, never from a unit directly. When a unit gets a new version, its new chunks are built and the old ones remain attached to the old version.
- **Raw fetches** are kept separately in object storage, one per fetch with a content hash, as the evidence each version came from.

This keeps two kinds of time apart:
- **Valid time:** when a wording applied.
- **Fetch time:** when we saw it.

Retrieval filters on valid time, using the conversation's `as_of` (D8).

### D4. Transitional provisions link automatically, both ways

A transitional provision is its own unit (D2), owned by its amending act. It links to:

1. **Every version the act introduced:** versions whose `amended_by` is the act, cross-checked against the amendment register's (SFSR) list of sections changed.
2. **Every version the act ended:** versions of the same sections whose `valid_to` equals the act's in-force date.

The second link answers "I applied before the change". When either version is retrieved, its linked transitional provisions are always added to the context (D11).

A small manual override list covers provisions that refer to sections outside their own act.

### D5. Dates for sources without legal in-force dates

- **Position papers:** `valid_from` is the decision date. `valid_to` is the decision date of the next version (they are versioned, e.g. RS/005/2022 version 10.0). Key on RS number plus version.
- **Web pages:** only the dates we saw them are known, recorded as `first_seen` and `last_seen`.
  - Answers say "as shown on migrationsverket.se on [date]".
  - A page version is excluded when `as_of` is before its `first_seen`: it may have said something else then, and we can't know what.

### D6. English and Swedish pages are linked translations

- English and Swedish Migrationsverket pages are separate units, linked as translations where the site pairs them.
- Retrieval may return either language.
- For citations, the Swedish page wins on a disagreement, and the verifier flags any disagreement it sees (D13).
- In the golden set, either language counts as a hit (D16).

### D7. Rulings record what they interpreted

- Each MIG ruling stores the units it cites (from the Sök rättspraxis API) and its decision date.
- The verifier compares each cited section's version on the ruling date with its version on the conversation's `as_of`.
- If they differ, the answer says "this ruling interpreted an earlier wording of the section" instead of citing it as current law.

---

## Time

### D8. One `as_of` date per conversation

- Every conversation has one `as_of` date. It defaults to today.
- It changes only when the user sets it, or when the assistant asks for it because a retrieved transitional provision depends on a date (e.g. the application date).
- The transitional provisions decide which version applies. The system never invents its own rule for which date matters.
- Retrieval returns only unit versions that apply on `as_of`, plus `upcoming` versions as "coming change" notes when `as_of` is today.

### D9. Future dates are allowed, up to 2 years ahead

- When `as_of` is in the future, retrieval uses `upcoming` versions that will be in force on that date.
- Every such answer adds: "based on changes known on [today]; more changes may still be decided".

### D10. History is rebuilt back to 1 January 2023, for in-scope sections only

No official source publishes past consolidated wordings (see `research/source-facts.md`). History is rebuilt from the amending acts:

1. Start from today's consolidated text (riksdagen API).
2. Walk the SFSR amendment register newest-first, using each act's in-force date as `valid_from`.
3. For each changed section, take the previous wording from the act named in the footnote "Senaste lydelse …", or from the original act if there is no footnote.
4. Undo renumberings, and take split or later in-force dates from the separate in-force ordinances.

Limits:
- **Only the sections in scope (D1):** the work, family, PUT and long-term resident chapters of utlänningslagen and utlänningsförordningen.
- **Only back to 1 January 2023.** For an `as_of` before that, the assistant says the period isn't covered.
- **Tested, not trusted:** rebuilt versions are checked against lagen.nu in tests. lagen.nu is unofficial and never cited.

This is a phase 4 task.

---

## Answering

### D11. What text goes to the model

- **Short unit versions** (under about 800 tokens; most statute sections and web page headings) are sent whole.
- **Longer ones** (rulings, long position paper sections) are sent as their matched chunks plus a header: title, unit ID, `valid_from` / `valid_to` or `first_seen`, and authority level.
- **Linked transitional provisions** are always added (D4).
- Context is ordered by relevance after reranking, with each unit's ID visible so citations can refer to it.

### D12. Quotes show the Swedish original plus an unofficial translation

- Answers are written in the user's language.
- A cited quote shows the Swedish original and, for non-Swedish users, a translation clearly labelled "unofficial translation".
- The verifier checks claims against the Swedish original only, never against a translation.

### D13. The verifier: one retry, then remove

The verifier checks every claim against the Swedish text it cites, at the version that applies on `as_of`. It also flags web-page/law disagreements (D6) and rulings on older wordings (D7).

1. A claim that fails is sent back to the generator once, with the reason.
2. If it still fails, it is removed from the answer.
3. If removing failed claims leaves no answer, the assistant says the sources don't settle the question.

A claim that hasn't passed the verifier is never shown.

### D14. Session memory is a fixed "your situation" structure

| Field | Example |
|---|---|
| `permit_type` | work permit |
| `permit_start_date` | 2024-03-01 |
| `application_date` | 2026-02-10 |
| `employer_changes` | 1, in 2025 |
| `family_members` | spouse, 1 child |
| `as_of` | 2026-11-19 (D8) |

- Intake fills it from what the user said. A missing field the rules depend on becomes a stated branch in the answer; the assistant asks at most one question, and only when the answer splits into more than two or three branches (revised 2026-11-23 from "at most 3 questions": see "Phase 5 plan").
- The user sees it as a small editable panel.
- It lives on the client and is sent with each request, together with the last several turns of the conversation: never stored on the server. The front end keeps the conversation in the browser's local storage (phase 6), with a delete button, so it survives closing the tab on that device. Because the fields are fixed, the privacy page can say exactly what is held.

### D15. Model choice

Updated 2026-11-20 from [`research/providers.md`](research/providers.md).

**Criteria for any provider that receives other people's questions** (from the public beta, phase 7, onwards; until then the only questions are the author's own and the golden set):
- **Must:** a data processing agreement, no training on API data, retention of 30 days or less, and a valid transfer basis (processing in the EU, or a provider certified under the EU–US Data Privacy Framework). No provider that processes or stores data in China.
- **Preferred now, required before a paid launch:** processing in the EU, and zero retention.

**Answer model, during development (phases 1–6):**
- **Through OpenRouter,** one account for every candidate model. Only the author's questions and the golden set are sent, so the criteria above don't apply yet.
- **Claude Haiku 5.5 is the starting answer model.** It is the cheapest candidate ($0.10 / $0.50 per million tokens, slightly below Mistral Small 4) and good enough to build the pipeline with. Its likely weak spots are multi-source reasoning, transitional provisions, recognising "not settled" questions, and verification.
- **Phase 2 compares Haiku 5.5, Sonnet 5.5 and one Mistral model** on the golden set, reported per question type, not just overall. A likely result is a mix: Haiku for cheap steps (query translation, intake, simple answers) and Sonnet only where Haiku measurably fails, such as the verifier (D13) or multi-source questions.
- Switching models is a configuration change, because the LLM client sits behind an interface.

**Answer model, from the public beta (phase 7):** the chosen models move to a path that meets the criteria above:
- **Claude through Amazon Bedrock's EU cross-region profile,** with model-invocation logging and retention turned off in the account. Anthropic's own API has no EU-only option. Google Cloud's `eu` region is the alternative (its abuse-logging terms for Claude are unverified).
- **Mistral's own API** (EU-hosted by default) if a Mistral model wins.
- **OpenRouter stays for development and evals only.**

**Never DeepSeek** for anything that touches user data: it processes and stores data in China and offers no data processing agreement.

**Judge:** a different model family from the answer model (D19). While Claude answers, a Mistral model judges, through OpenRouter; if Mistral answers, Claude judges.

**Embeddings:**
- **`bge-m3`, self-hosted with a Python library** (`sentence-transformers` or `FlagEmbedding`) behind the embedding interface. It runs on the developer's machine and on the phase 3 VM, so user questions never leave the server. On public Swedish benchmarks it matches `text-embedding-3-large`; `text-embedding-3-small` is the weakest model checked and is dropped.
- **Phase 2 compares it with one stronger model** on the golden set, e.g. `Qwen3-Embedding-8B` through OpenRouter or `text-embedding-3-large`, and keeps `bge-m3` unless the gain is clear.
- **OpenRouter only for offline experiments** on the corpus, never in the path of user questions once the beta starts.
- Embedding cost is negligible for any option (under $6 a month at 100k questions); the decision rests on quality and privacy.

---

## Evaluation

### D16. Golden items: required groups of alternative sources

Each golden item lists one or more **required groups**. Each group is a set of acceptable alternative units.

- A group counts as found if **any** of its units is in the top k.
- **recall@k** is the share of groups found. MRR and nDCG use the rank of each group's first hit.
- Linked translations (D6) are listed as alternatives in the same group.

Example item (`evals/golden.dev.jsonl`, one line):

```json
{
  "id": "work-salary-001",
  "question": "What is the minimum salary for a work permit?",
  "original_language": "en",
  "translation_of": null,
  "type": "time-dependent",
  "as_of": "2026-11-19",
  "expected": [
    ["sfs:2006:97/5kap/X§"],
    ["web:sv/arbeta-i-sverige/…#lon", "web:en/working-in-sweden/…#salary"]
  ],
  "reference_answer": "…",
  "expects_follow_up": false,
  "expects_not_settled": false,
  "expects_out_of_scope": false
}
```

(The section number and URLs are placeholders.)

### D17. Every golden item has its own `as_of`

- Items written as "today" get the date they were written.
- Version-dependent items get the past or future date they test. Past dates must be on or after 1 January 2023 (D10).
- Evals always run each item with its own `as_of`, so items don't go wrong when the rules change.
- **Drift check:** a separate job re-asks every item as of today and lists those whose expected units have a newer version since the item's `as_of`. Those items get a fresh copy dated today, after review. The old copy stays as a historical test. (2026-12-06: an item whose source was only *read again*, the kind `corrected`, is re-dated in place after review and gets no copy; see "Drift from a corrected reading".)

### D18. Out-of-scope items

- 6–8 items in both languages ask about asylum, protection and deportation. They are scored on whether the assistant declines and points to Migrationsverket.
- They include near-misses about switching from an asylum track to a work permit (spårbyte). That rule used to exist, which makes these the hardest boundary.
- A few items ask about topics unrelated to immigration (driving licences, taxes, housing). Nothing in the corpus answers them, which tests the relevance floor and that the assistant labels them out of scope, not "not settled".

### D19. Trusting the LLM judge

- The judge is from a different model family than the answer model (D15).
- It is calibrated on about 30 hand-labelled answers. It must agree with the labels on at least 85% before its scores go in the results table.
- It is re-calibrated whenever the judge model or the judge prompt changes.

### D20. Questions in two languages

- Each question is written in whichever language comes naturally, translated by an LLM, and the translation is checked by hand.
- Each item records `original_language` and `translation_of`.
- Results are reported separately for original and translated questions, because translated questions tend to use the source's own wording, which makes them easier.

### D21. Plain RAG gets the same prompt as the agent

The phase 2 plain-RAG baseline is given the same instructions as the phase 5 agent:
- it may ask one follow-up question
- it may say "the sources don't settle this"
- it may decline out-of-scope questions

The phase 5 comparison then measures only what the agent adds: the loop, the tools, session memory and the verifier.

---

## Sources and authority

Added 2026-11-20, after working through the first real case for the golden set: most of a first work-permit application is governed by Migrationsverket's own requirements, not by the law.

### D22. Legal requirements and agency practice are different kinds of claims

Every claim in an answer is one of two kinds:

| Kind | Examples | Authority | On a disagreement |
|---|---|---|---|
| **Legal requirement** | the salary requirement, 4 of the last 7 years for PUT, applying before entry | Law, then ordinance, then MIGRFS, then rulings and position papers | The law wins; the verifier flags the web page (D13) |
| **Agency practice** | the application steps, advertising the job, the union statement, the list of required insurances, what happens when the union doesn't answer, processing times | Migrationsverket's published guidance (web pages, position papers) | The more specific and more recent Migrationsverket source wins; the answer says the guidance has changed if it can see that |

Consequences:

- **Answers say which kind a claim is.** Agency practice is stated as "Migrationsverket requires…", not as law. When the law is silent, the answer says so rather than inventing a legal basis.
- **Authority-aware ranking prefers the law only when the law and a web page cover the same claim.** For practice questions the web page is the primary source, not a fallback.
- **Migrationsverket's site is indexed broadly for the in-scope topics** from phase 1: the pages for applicants *and* for employers, FAQs and processing times, in both English and Swedish. English-speaking users read the English pages, so they matter even where the Swedish page wins on a disagreement (D6).
- **The golden set covers both kinds.** Items record which kind of source answers them (`authority`: `law`, `agency` or `both`; see `evals/README.md`), and results are reported per kind.

### D23. What people learn from Migrationsverket's phone service and emails

Answers from Migrationsverket's phone service, emails and individual case officers are real but unpublished, so a user can't check them.

- **They are used only to write test items:** in golden-set `notes` and reference answers, as "what actually happens". They are never retrieved, quoted or shown as a source.
- **Revisit after the beta.** A "reported practice" source (written by the project, labelled unofficial, dated, lowest authority) may be worth adding once several independent reports agree on a claim. Until then, a wrong or outdated note shown to users is exactly the harm the verifier exists to prevent.

---

### D24. English-primary; answers in the question's language

PermitNav's primary users are people who move to Sweden for work: applicants for a first permit, people changing employer or extending, and those heading for permanent residence. Many of them do not read Swedish well, and English is the language they most often share. Swedish speakers (employers, HR staff, long-term residents) are served too, and Swedish is the language of every source.

- **Priorities and evaluation are English-first.** When a change is judged, the English slice is the headline number (D20 already reports both languages); a change that helps Swedish but hurts English needs a strong reason. Cross-language work (an English question, Swedish law) gets priority because it is the hardest path and the main one.
- **Answers are in the language of the question,** not English by default: Swedish questions get Swedish answers, English ones English. When the language is unclear (very short, mixed, another language), no language is imposed and the model follows the question (forcing English on unclear questions answered German and Arabic in English).
- **English is the default around the answer:** the interface, PermitNav's fixed texts, and the unofficial translation of Swedish quotes for every non-Swedish question (D12), which for English users is part of the product, not a courtesy.
- **Swedish stays first-class in the pipeline:** the sources are Swedish, the Swedish page wins on a disagreement (D6), and answers quote the Swedish text.
- **V1 supports English and Swedish.** Other languages may work (the translator turns any language into Swedish for keyword search, and the model answers in the question's language) but nothing measures them; which ones to add is decided from real usage after V1.
- **The golden set keeps its English/Swedish pairs,** which keep the comparison fair; new items can lean on questions written in English.

## Phase 1 internals

Added 2026-11-20. How the concepts above become code for phase 1 (baseline RAG), designed so that phases 2–5 add behaviour behind the same interfaces instead of changing them.

### Modules and seams

Each module hides a lot behind a small interface. A **seam** (a swappable dependency with more than one implementation) exists only where something really varies; everything else is a plain module.

| Module | Interface (what callers use) | What it hides | Depends on | Seam? |
|---|---|---|---|---|
| `sources` | `fetch(ref) -> RawFetch` | Per-source discovery and URLs, robots rules, rate limit (1 req/s), user agent, caching, content hash | HTTP | **Yes: `Http`.** Live HTTP, and a fixture adapter that serves saved files, so tests never touch the network. |
| `parsing` | `parse(raw) -> list[ParsedUnit]` | Statute parser (chapters, sections, "Lag (…)" markers, duplicated sections with "/Träder i kraft/" and "/Upphör att gälla/", transitional provisions); web page parser (split by heading, strip menus) | Nothing (pure) | No. Tested directly on real files. |
| `corpus` | `ingest(raw, units) -> IngestReport`, `rebuild_chunks(strategy)` | Versioning per unit (D3): compare text hashes, open new versions, close old ones; transitional links (D4); chunking; embedding new chunks | Postgres, `Embedder` | Postgres: no (tested against a real Postgres in Docker). |
| `embedding` | `embed_documents(texts)`, `embed_query(text)`, `model_id`, `dims` | Model loading, device (Mac GPU or CPU), batching, input length cap, fp16 | `bge-m3` weights | **Yes: `Embedder`.** `bge-m3` (local), a deterministic fake for tests; phase 2 adds a second real model for comparison. |
| `retrieval` | `search(query, as_of, k, filters) -> list[Hit]` | Query embedding, `as_of` filtering (D8, D5), vector search; from phase 2 also keyword search, fusion (RRF), reranking and authority-aware ranking (D22) | Postgres, `Embedder` | No. One backend; phase 2's variants are a config setting (`mode`), not separate implementations. |
| `llm` | `complete(request) -> Completion` | Provider HTTP, retries, token and cost accounting | OpenRouter | **Yes: `LLM`.** OpenRouter, and a scripted fake for tests; from the beta, Bedrock EU or Mistral (D15). |
| `answering` | `answer(question, as_of=None) -> Answer` | Context assembly (D11), the prompt (D21), translation of quotes (D12), parsing citations and checking they point at retrieved units, mapping the outcome to answered / follow-up / not settled / out of scope | `retrieval`, `llm` | No. |
| `evals` | `run_retrieval(golden, retriever)`, later `run_generation(golden, answerer, judge)` | Loading and validating golden files, the metrics (recall@k, MRR, nDCG by required groups, D16), bootstrap intervals, MLflow logging | `retrieval`, `answering`, `llm` | No. |
| `api` | `POST /ask` | FastAPI wiring | `answering` | No. Thin by design. |

What this buys:
- **The eval harness and the API call the same two interfaces** (`Retriever.search`, `Answerer.answer`), so what is measured is what users get.
- **Phase 2 changes configuration, not callers:** chunking strategy, retrieval mode, embedding model and answer model are all settings.
- **The hard logic is testable without a network:** parsers on saved files, versioning against a local Postgres, answering with the fake LLM.

### Key types

```python
@dataclass(frozen=True)
class RawFetch:            # one downloaded document, stored as evidence
    source: str            # "riksdagen" | "migrationsverket" | ...
    url: str
    fetched_at: datetime
    content: bytes
    content_hash: str      # sha256 of content

@dataclass(frozen=True)
class ParsedUnit:          # one citable unit as read from one fetch (D2)
    unit_id: str           # e.g. "sfs:2005:716/6kap/2§"
    source_type: str       # statute | ordinance | transitional | position_paper | ruling | web_page
    authority: str         # law | ordinance | regulation | ruling | position_paper | web_page
    language: str          # sv | en
    heading: str           # chapter and section title, or page heading path
    text: str
    time_basis: str        # valid | observed
    valid_from: date | None
    valid_to: date | None
    amended_by: str | None # "2026:295"
    links: list[tuple[str, str]]   # (kind, target unit_id), e.g. ("transitional_for", ...)

@dataclass(frozen=True)
class Hit:                 # one retrieved chunk, with what citations and the verifier need
    unit_id: str
    version_id: int
    chunk_id: int
    text: str
    score: float
    authority: str
    heading: str
    url: str
    valid_from: date | None
    valid_to: date | None
    fetched_at: datetime

@dataclass(frozen=True)
class Answer:
    kind: str              # answered | follow_up | not_settled | out_of_scope
    text: str
    citations: list[Citation]   # unit_id, version_id, Swedish quote, valid_from, fetched_at
    usage: Usage           # tokens and cost, for the evals and the spend cap
```

```python
class Embedder(Protocol):
    model_id: str
    dims: int
    def embed_documents(self, texts: list[str]) -> list[list[float]]: ...
    def embed_query(self, text: str) -> list[float]: ...
    # Two methods because several candidate models (e5, Qwen3) embed queries
    # differently from documents; bge-m3 treats them the same.

class LLM(Protocol):
    def complete(self, request: CompletionRequest) -> Completion: ...
    # CompletionRequest: model, system, messages, max_tokens.
    # Completion: text, model, input_tokens, output_tokens, cost_usd.
    # No sampling parameters: current Claude models reject them.
```

### Database schema

The three layers from D3 plus the evidence table (`download`). Two kinds of time are kept apart: **valid time** (`valid_from` / `valid_to`, when a wording applied in law) and **observed time** (`observed_from` / `observed_to`, when the crawler saw it), which is all a web page has (D5).

```sql
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS btree_gist;

-- Evidence: every download, raw bytes in object storage (data/raw locally).
-- (Not called "fetch": that is a reserved word in Postgres.)
CREATE TABLE download (
  id            bigserial PRIMARY KEY,
  source        text        NOT NULL,
  url           text        NOT NULL,
  fetched_at    timestamptz NOT NULL,
  content_hash  text        NOT NULL,
  storage_path  text        NOT NULL,
  http_status   int         NOT NULL
);

-- Stable identity of a citable unit (D2).
CREATE TABLE unit (
  id              text PRIMARY KEY,        -- 'sfs:2005:716/6kap/2§'
  source_type     text NOT NULL,
  authority       text NOT NULL,
  language        text NOT NULL,           -- 'sv' | 'en'
  document        text NOT NULL,           -- 'sfs:2005:716', page URL, 'mig:2023:1'
  heading         text NOT NULL,
  url             text NOT NULL,
  translation_of  text REFERENCES unit(id) -- linked translations (D6)
);

-- One row per wording of a unit (D3).
CREATE TABLE unit_version (
  id             bigserial PRIMARY KEY,
  unit_id        text NOT NULL REFERENCES unit(id),
  text           text NOT NULL,
  text_hash      text NOT NULL,
  time_basis     text NOT NULL CHECK (time_basis IN ('valid', 'observed')),
                                           -- 'valid': legal sources, dated by valid_from/valid_to
                                           -- 'observed': web pages, dated only by when they were seen (D5)
  valid_from     date,                     -- NULL = start not known (before rebuilt history, D10)
  valid_to       date,                     -- NULL = still applies
  amended_by     text,                     -- '2026:295'
  observed_from  timestamptz NOT NULL,     -- first download that showed this wording
  observed_to    timestamptz,              -- NULL = still seen
  download_id    bigint NOT NULL REFERENCES download(id),
  -- No two wordings of a legal unit may apply on the same day. An unknown
  -- start counts as "since forever", so it is checked too.
  CONSTRAINT one_wording_per_day
    EXCLUDE USING gist (unit_id WITH =, daterange(valid_from, valid_to) WITH &&)
    WHERE (time_basis = 'valid')
);
-- No stored status: "upcoming", "applies" and "no longer applies" depend on
-- the date asked about, so they are computed from the dates at query time.

-- Links between units: transitional provisions both ways (D4), rulings' cited units (D7).
CREATE TABLE unit_link (
  from_unit_id    text   NOT NULL REFERENCES unit(id),
  to_version_id   bigint NOT NULL REFERENCES unit_version(id),
  kind            text   NOT NULL,         -- transitional_introduced | transitional_ended | cites
  PRIMARY KEY (from_unit_id, to_version_id, kind)
);

-- Chunks are built from a version, per chunking strategy (phase 2 compares two).
CREATE TABLE chunk (
  id          bigserial PRIMARY KEY,
  version_id  bigint   NOT NULL REFERENCES unit_version(id),
  strategy    text     NOT NULL,           -- 'structure' | 'fixed500'
  ordinal     int      NOT NULL,
  text        text     NOT NULL,           -- with heading prepended
  ts_config   regconfig NOT NULL,          -- 'swedish' | 'english'
  tsv         tsvector GENERATED ALWAYS AS (to_tsvector(ts_config, text)) STORED,
  UNIQUE (version_id, strategy, ordinal)
);
CREATE INDEX ON chunk USING gin (tsv);     -- keyword half of hybrid search (phase 2)

-- Embeddings per model, so phase 2 can compare models side by side.
CREATE TABLE chunk_embedding_bge_m3 (
  chunk_id   bigint PRIMARY KEY REFERENCES chunk(id),
  embedding  vector(1024) NOT NULL
);
CREATE INDEX ON chunk_embedding_bge_m3 USING hnsw (embedding vector_cosine_ops);
```

Notes:
- **One embedding table per model,** because models have different dimensions and pgvector indexes are per column. A larger model in phase 2 (e.g. 4096 dimensions) needs `halfvec`, since pgvector's HNSW index covers `vector` only up to 2,000 dimensions; check this against the pgvector version used.
- **The `as_of` filter** (D8) for legal sources: `valid_from <= as_of` (or unknown) and `valid_to` empty or after `as_of`. For web pages: `observed_from <= as_of` and `observed_to` empty or after `as_of` (D5).
- **Context for a version also follows its transitional provisions back** (D4, D11): add the provisions linked to the version that applies, *and* the older version each of them ended. Transitional provisions usually say "the older wording still applies to…", so the answer needs that older text, not just the provision.
- **The golden set stays in JSONL files,** versioned in git, not in the database.
- **Migrations** are plain SQL files applied in order; no ORM.

### Layout

```
pyproject.toml              Python 3.12, managed with uv
docker-compose.yml          Postgres + pgvector, and the API (phase 3); the CLI runs natively on the Mac, for the GPU
.env.example                DATABASE_URL, OPENROUTER_API_KEY, ANSWER_MODEL, EMBEDDING_MODEL
migrations/                 001_schema.sql, …
src/permitnav/
  sources/                  http.py (Http seam), riksdagen.py, migrationsverket.py
  parsing/                  statute.py, webpage.py, types.py
  corpus/                   store.py, versioning.py, chunking.py
  embedding/                port.py, bge_m3.py, fake.py
  retrieval/                retriever.py
  llm/                      port.py, openrouter.py, fake.py
  answering/                answerer.py, context.py, citations.py
  evals/                    golden.py, retrieval_metrics.py, run.py
  api/                      app.py
  prompts/                  answer.md, … (in git, shipped with the package, D15)
  cli.py                    permitnav fetch | ingest | index | ask | eval
tests/
  fixtures/                 short statute and page excerpts, with source and fetch date
  …                         tests per module, through its interface
evals/                      golden.dev.jsonl, README.md
scripts/validate_golden.py  moves into evals/golden.py once the package exists
```

### Build order for phase 1

1. **Statute parser,** test-first on the fetched utlänningslagen and utlänningsförordningen text: units, headings, amendment markers, duplicated sections, transitional provisions.
2. **Schema and `corpus.ingest`:** versions, links, re-ingesting the same fetch changes nothing, a changed section gets a new version.
3. **`bge-m3` embedder and chunking;** measure memory and speed on the Mac.
4. **`Retriever.search`** (vector only) with `as_of` filtering, and **the retrieval eval** on the golden items that cite statutes only. This gives the first recall@k number, before any LLM is involved.
5. **Migrationsverket page fetcher and parser,** so the `web:tbd/…` placeholders in the golden set get real unit IDs.
6. **`Answerer` with the OpenRouter `LLM`** and the D21 prompt; `permitnav ask` on the command line; the API last.

### What the time-model prototype showed

Tested 2026-11-20 with a throwaway script against Postgres 17 + pgvector, using real text from the riksdagen API: two wordings of 6 kap. 4 § (one in force, one from 2028-01-01), the current 6 kap. 2 § (changed by SFS 2026:295 from 2026-06-01), and the transitional provisions of 2026:295 and 2026:1687.

| Check | Result |
|---|---|
| The `as_of` filter returns the right wording on 2026-05-01, 2026-11-20 and 2028-02-01 | Works |
| A second wording overlapping a known one is rejected | Works |
| A second wording with an *unknown* start date is rejected | **Failed** in the first schema (the rule skipped unknown starts); fixed with `time_basis` |
| Several versions of a web page, dated only by when they were seen, are accepted | Works after the fix |
| A stored `status` stays correct over time | **Failed**: an "upcoming" wording was still "upcoming" after its start date; status is now computed |
| A version-dependent question ("extension registered before 1 Dec 2026 for a permit granted before 1 June 2026") gets the right context | Works only when context also follows transitional provisions back to the older wording; now part of the design |
| Table named `fetch` | **Failed**: reserved word; renamed `download` |

One more finding: the older wording of 6 kap. 2 § (before 2026-06-01) is **not** in the riksdagen API text, yet transitional provision 2026:295 punkt 2 says it still governs some extensions decided now. So rebuilding history (D10, phase 4) matters for current questions too, not only historical ones. For 6 kap. 2 § in particular, consider rebuilding its older wording already in phase 1.

### Known open points

- **LangGraph (phase 5)** works with its own chat-model wrappers. The `LLM` interface either gets a LangGraph adapter then, or the agent calls `Retriever` and `Answerer` as tools and keeps the `LLM` interface for the plain-RAG baseline. Decide in phase 5; nothing in phase 1 depends on it.
- **Changes "on the day the government decides"** (found by the statute parser): resolved in slice 2 (migration 002). `unit_version.pending` is `starts` or `ends`; a `starts` wording never applies and is left out of the overlap rule until the source gives a date, when ingest updates it in place.
- **Undated changes** (slice 2): when a stored wording disappears and the source gives no date for the change, ingest ends it, and starts its replacement, on the day the crawler saw the change, with `dates_estimated = true`. Rebuilding history from the amending acts (phase 4) replaces these estimates.
- **Transitional links are broad** (slice 2; handled in slice 6): every point of an amending act links to every section that act amended. Context assembly now keeps a point only for the sections it names ("6 kap. 2 §"), keeps points that name no section (up to three per hit), and drops points that name only other sections. Ranges ("10 kap. 1–17 §§") are not expanded yet.
- **Inconsistent consolidated text:** the riksdagen text sometimes gives one section two different upcoming wordings from the same day (seen once: 10 kap. 14 § utlänningslagen, 2027-12-01). The parser keeps the later one and reports a conflict; check such cases against the SFS PDF.
- **Swedish keyword stemming is incomplete** (slice 3): Postgres's `swedish` configuration maps "medianlönen" to "medianlön" but leaves "anställningsavtalet" and "arbetstillståndet" unchanged, so keyword search misses some definite forms. Phase 2's hybrid search should test this on the golden set and consider a better Swedish dictionary (e.g. a Hunspell `sv_SE` dictionary) or relying on the vector half for inflected forms.
- **Pages crowd out the law** (slice 5; much improved in phase 2: law items R@5 0.29 → 0.69 after slices 1 and 4): an English question matches an English Migrationsverket page far better (cosine ~0.78) than the Swedish statute (~0.57), so with pages indexed, statute sections dropped out of the top 10. Phase 1 interleaves law and guidance results (`RetrievalConfig.mix = "interleave"`); law items recovered only partly (R@5 0.46 → 0.29, and R@1 is now always a page). Phase 2's authority-aware fused ranking (D22) and keyword search replace this.
- **Repeated page sections** (slice 5; near-identical variants handled in phase 2 slice 5): Migrationsverket repeats identical sections across many pages (the union paragraph is on ~20). Search keeps one per distinct text, and the eval counts an identical copy of an expected section as a hit. Near-identical variants (the same section on the employee, artist, seasonal-worker… pages) are collapsed to one slot by `retrieval/variants.py`, showing the variant the question names or else the employee page. Still open: a question about a variant family the keyword list misses gets the employee page's version.
- **Cross-references are not followed** (found with `permitnav ask`, 2026-11-21; handled in phase 2 slice 3): 6 kap. 4 a § says "det som föreskrivs i 2 § andra stycket" also applies to a new employment, but 6 kap. 2 § was not retrieved, so the model could only say a requirement exists that its sources don't show. Phase 2: when a retrieved section refers to another section of the same statute, add that section to the context (reusing `section_refs`), within a limit.
- **Search has no relevance floor** (same run; handled in phase 2 slice 2, as a safety net only): search always returns the k nearest sections, even for a question nothing in the corpus answers. "How do I exchange my foreign driving licence?" sent 11 unrelated sources (4,814 tokens) to the model, which declined correctly but at full cost. Phase 2: set a minimum similarity score from the golden set (in-scope versus out-of-scope items); when nothing passes it, skip the answer model or tell it that no relevant sources were found.
- **Unrelated topics get the wrong label** (same run; handled in phase 2 slice 2): the prompt defines out of scope only as asylum, protection and deportation, so the driving-licence question came back as `not_settled` ("the rules don't settle this"). Phase 2: widen rule 7 of `prompts/answer.md` to any topic outside work permits, their family members and permanent residence, and add unrelated-topic items to the golden set (D18).
- **OpenRouter model IDs** for Claude Haiku 5.5 and the Mistral judge are configuration values, to be confirmed against OpenRouter's model list at setup.

## Phase 2

### Build order

Each slice ends with the retrieval eval (dev set, drafts included, so development numbers only) and a code review. Retrieval slices come first because they are measurable without an LLM; the judge needs your hand-labelled answers.

1. **Hybrid search:** BM25 keyword search over `chunk.tsv`, Reciprocal Rank Fusion, and a direct lookup of sections the question names. *(Done; results below.)*
2. **Questions the corpus can't answer:** a relevance floor calibrated on the golden set, the wider out-of-scope rule in the prompt, unrelated-topic golden items (D18), and a behaviour eval. *(Done; results below.)*
3. **Cross-references:** add sections a retrieved section refers to ("2 § andra stycket") to the context. *(Done; results below.)*
4. **Query translation for keyword search:** English questions translated to Swedish before BM25; then re-measure the keyword weight. *(Done; results below.)*
5. **Authority-aware ranking (D22):** replaces the law/guidance interleaving. *(Done, re-scoped by measurement: interleaving stays; near-duplicate page variants are collapsed. Results below.)*
6. **Reranker:** `bge-reranker-v2-m3` over the top 30–50; gain and latency. *(Done; results below.)*
7. **LLM judge:** calibrated on ~30 answers you label, ≥85% agreement (D19). *(Done; results below.)*
8. **Answer-model comparison (D15):** Haiku 5.5, Sonnet 5.5, one Mistral model.
9. **Experiment grid and the hold-out run:** MLflow; your golden-set review (`checked`), then one hold-out run. *(Dev-set review done 2026-11-21: all 64 items checked, no changes.)*

### Slice 1 results: hybrid search

`RetrievalConfig.mode` is `vector`, `keyword` (BM25 only) or `hybrid` (the default). Hybrid fuses the vector and keyword rankings with RRF (1 / (60 + rank), the keyword ranking weighted by `keyword_weight`), within each source group, and puts up to three sections the question names ("6 kap. 2 a § utlänningslagen", "chapter 6, section 2 of the Aliens Act") first, in the question's order. BM25 is computed in SQL: document frequencies from the GIN index, each chunk matched with its own text-search configuration.

Dev set, 48 items, structure chunks:

| Configuration | R@1 | R@5 | R@10 | MRR | Identifier (8) |
|---|---|---|---|---|---|
| vector (phase 1) | 0.06 | 0.32 [0.21, 0.44] | 0.45 | 0.18 | 0.12 |
| keyword only | 0.03 | 0.10 | 0.18 | 0.06 | 0.00 |
| hybrid, keyword weight 1.0 | 0.24 | 0.40 | 0.57 | 0.32 | 1.00 |
| hybrid, keyword weight 0.3 | 0.25 | 0.46 | 0.61 | 0.35 | 1.00 |
| **hybrid, keyword weight 0 (default)** | 0.23 | **0.47 [0.34, 0.59]** | 0.57 | 0.33 | 1.00 |

- **The gain comes from the named-section lookup.** Identifier questions went from 0.12 to 1.00; nothing else changed at weight 0.
- **BM25 helps Swedish questions and hurts English ones.** Swedish R@10 rose from 0.56 to 0.69 at weight 0.3, but English R@5 fell, because an English question's words, stemmed as Swedish, match noise in the law. The default stays at 0 until query translation (slice 4) gives keyword search Swedish words to match; the differences between 0, 0.3 and 0.5 are one or two items, inside the noise.
- **Performance:** BM25's per-term document counts must be computed once per query (`MATERIALIZED`); inlined, Postgres recomputed them for every matching row, about 1 s per search instead of ~50 ms.

### Slice 2 results: questions the corpus can't answer

- **Golden items:** three unrelated-topic pairs in the dev set (driving licence, income tax return, rental housing queue) and one in the hold-out (bank account), 16 out-of-scope items in the dev set in all.
- **Relevance floor (`AnswerConfig.min_score`, `BGE_M3_FLOOR = 0.55`):** when every source scores below it and the question names no section, the answerer declines without a model call. Calibration on the dev set (best source's cosine score): in-scope 0.589–0.809, near misses (asylum, deportation) 0.640–0.734, unrelated 0.491–0.641. The ranges overlap: unrelated English questions mention Sweden and taxes, which the work-permit pages also discuss. So the floor sits below every in-scope question with a margin and is only a safety net (1 of 6 unrelated questions, and nonsense input). A higher floor would refuse real questions, which is worse than a wasted model call.
- **Prompt rule 7** now names the service's scope and declines any other topic, not only asylum and deportation; "not_settled" is reserved for in-scope questions the sources leave open.
- **Behaviour eval (`permitnav eval-answers`):** each item expects one answer kind from its `expects_*` flags; the eval compares the answerer's `kind` with it. No judge, about $0.08 for the 64 dev items with Haiku 5.5.

Out-of-scope items (16), Haiku 5.5:

| Configuration | Right | Wrong |
|---|---|---|
| Old prompt, no floor | 9 | 7 "not settled" (all six unrelated, one deportation) |
| New prompt, no floor | 14 | 2 follow-ups (deportation) |
| New prompt, floor 0.55 | 14 | 1 "not settled", 1 follow-up (asylum, deportation); 1 declined without a model call |

All 64 dev items, new prompt and floor: 44 right. No in-scope question was declined. answered 20/28 (8 follow-ups instead), follow_up 3/4, not_settled 7/16 (7 follow-ups, 2 answered), out_of_scope 14/16.

Found by the behaviour eval, for later slices:

- **Too many follow-up questions:** 15 items that expect an answer or "not settled" got a follow-up question. Some golden labels are debatable (whether applying for permanent residence together with an extension "depends on your situation"), so the golden-set review comes before any prompt tuning.
- **The near-miss boundary is unstable:** which asylum and deportation questions fail changes from run to run. One of them (a final deportation decision and a work-permit extension) is partly covered by Migrationsverket's employer pages, so its out-of-scope label should be checked in the review.
- **Language:** some Swedish questions got English answers (put-apply-with-extension-302-sv, family-spouse-put-income-401-sv, work-extension-insurance-history-204-sv), against rule 8.

### Slice 3 results: cross-references

- **Parsing (`parsing/references.py`, `cited_units`):** references with a chapter ("7 kap. 7 e §") point into the same statute, or the other one when it is named ("5 kap. 3 § utlänningslagen" from the ordinance); chapterless ones ("2 § andra stycket", "3 eller 3 a §", "9–11 §§") into the citing section's chapter. References to any other statute ("brottsbalken", "lagen (2016:752)") are left out. In the stored statutes there are about 480 chapterless and 410 chaptered references across 922 sections.
- **Context (`answering/context.py`):** for each retrieved law section, the sections it cites, in citing order and in the wording that applies on `as_of`, with the role `referenced`: at most 2 per section and 4 per answer, skipping sections already in the context. A long referenced section is cut at a paragraph and marked […]. Prompt rule 10 tells the model what `referenced` means.
- **Effect on the context (dev set, no model calls):** 61 of 64 items get references, 3.1 on average, adding about 700 tokens to a mean of 2,200. In 11 items a reference brings in an expected section that search had missed (e.g. 6 kap. 2 § for the employer-steps questions, 7 kap. 7 e § for the insurance-history ones).
- **The question that found the gap** ("Can I start working for a new employer while my extension is processed?") now cites 6 kap. 2 § and says what a new job must meet, instead of only saying that a requirement exists.
- **Behaviour eval:** no change beyond noise. Not-settled items scored 8 and 8 of 16 with references, 9 and 8 without; a single run of all 64 items gave 4 of 16, so one run swings by four or five items. **Compare behaviour-eval results across repeated runs, never one run against one.**
- **A retrieval metric for the context** would show this kind of gain directly: the share of expected sections that reach the model (search plus references and transitional provisions), next to recall@k. Worth adding with the judge (slice 7).

### Slice 4 results: query translation

- **Translation (`retrieval/translate.py`):** a question is recognised as Swedish without a model call (Swedish letters outside statute names, or more Swedish than English function words; right for all 64 dev questions). An English question is translated by the answer model (or `TRANSLATE_MODEL`) with `prompts/translate.md`, which asks for the law's own terms ("make, maka eller sambo", "status som varaktigt bosatt") and keeps section references. Translations are cached per (model, question) in `data/cache/translations.json`, so repeated evals are free and repeatable. About $0.0001 and a second per English question.
- **Keyword search per language:** Swedish chunks are matched with the Swedish text, English pages with the original question. Before, an English question stemmed as Swedish matched noise in the law.
- **Defaults:** the CLI (`ask`, `eval`, `eval-answers`) translates and uses keyword weight 0.5; `--no-translate` turns both off (weight 0). `RetrievalConfig`'s own defaults stay offline (no translation, weight 0), as do the tests.

Dev set, 48 items:

| Configuration | R@1 | R@5 [95% CI] | R@10 | MRR | English R@5 | Law R@5 |
|---|---|---|---|---|---|---|
| slice 1 default (no translation, weight 0) | 0.23 | 0.47 [0.34, 0.59] | 0.57 | 0.33 | 0.44 | 0.56 |
| translate, weight 0.3 | 0.25 | 0.52 | 0.63 | 0.37 | 0.54 | 0.65 |
| **translate, weight 0.5 (default)** | 0.25 | **0.56 [0.44, 0.68]** | 0.66 | 0.38 | **0.58** | **0.69** |
| translate, weight 1.0 | 0.25 | 0.49 | 0.62 | 0.37 | 0.52 | 0.65 |
| translate + law vector, weight 0 | 0.22 | 0.50 | 0.61 | 0.35 | 0.50 | 0.62 |
| translate + law vector, weight 0.5 | 0.28 | 0.53 | 0.66 | 0.40 | 0.52 | 0.62 |

- **English questions gain the most** (0.44 → 0.58): keyword search can now reach the Swedish law. Law items: 0.56 → 0.69 (0.29 in phase 1).
- **Searching the law with the translated question's vector adds nothing** on top; it stays an option (`--translated-vector`), off by default.
- **Translations vary a little between runs:** a fresh set of translations (after the cache key began to include the prompt) gave R@5 0.55 instead of 0.56, one item. The cache keeps a run repeatable; a new prompt or model means new translations and a slightly different number.
- **The weight is not tuned finely:** 0.3–1.0 differ by one to three items; 0.5 is the middle of that range, and the hold-out run will show whether it carries over.
- **Behaviour eval:** 44, 42 and 44 of 64 in three runs, the same as before. Across all runs so far, about 3 of ~380 answers came back `failed`, intermittently; `eval-answers --out` now keeps the model's raw reply and finish reason for failed answers, so the next one can be diagnosed.

### Slice 5 results: authority and page variants

The plan was to replace the law/guidance interleaving with an authority-aware ranking. Measuring first changed the slice:

| Items (dev set) | Interleaved | One ranking over everything |
|---|---|---|
| law (26) | **0.69** | 0.37 |
| agency (8) | 0.38 | 0.38 |
| both (14) | 0.39 | 0.29 |

- **Interleaving is the authority-aware ranking that works,** so it stays: without it, pages push law items from 0.69 to 0.37. It already does what D22 asks of ranking: the law is never crowded out, and for practice questions the pages get half the slots, not leftovers. Preferring the law *for the citation* when both cover a claim is the answer's job (prompt rule 3) and the verifier's (D13), not ranking's.
- **Agency items do not fail because the law takes their slots:** with no law in the results at all they still score 0.38. They fail inside the page ranking. The expected sections were at ranks 23–39, so this is ranking quality, which the reranker (slice 6) addresses. Some expected sections are also debatable (an applicant's "prepare your application" section versus the employer's version of it), which the golden-set review should settle.
- **Near-duplicate page variants are collapsed (`retrieval/variants.py`, `RetrievalConfig.collapse_variants`, on by default).** Migrationsverket publishes the same section on parallel pages for employees, artists, athletes, ICT permits, seasonal workers, seafarers, researchers and others: 456 sections appear on two or more sibling pages. (Since 2026-11-27 a group also spans the ordinary-work and temporary-work directories: see "Page variants across the ordinary-work and temporary-work directories".) Embeddings cannot separate them from different sections (variants 0.85–0.96; different sections on one page up to 0.95), but the structure can: the same section anchor, compared whole, on sibling pages of the known variant families (general and specialised pages), excluding intros. Other sibling pages that share a heading, such as the pages for a first application and for an extension, differ in content and stay apart. A group takes one slot where its best member ranked, with that member's score (so the relevance floor and the group order are unaffected); it shows the variant the question names ("I'm an artist", whole unambiguous words only), else the general page (employees), else the best-ranked one.
- **Effect:** recall unchanged (R@5 0.55 with and without), because the missed sections ranked far below the freed slots. But without collapsing, 36 of the 512 top-8 slots on the dev set (8 sources × 64 questions) held a section with the same anchor as one on a sibling page already shown, in 21 of 64 questions; with it, 5, all on sibling pages outside the variant families, kept apart on purpose. The answer model sees more distinct material.

### Slice 6 results: reranking

- **Reranker (`reranking/`):** a port (`score(question, texts)`), `BgeReranker` (`BAAI/bge-reranker-v2-m3` with sentence-transformers, Mac GPU in half precision, pairs capped at 512 tokens) and a fake for tests. It reorders each source group's top `rerank_depth` candidates before variant collapsing; named sections still come first. Opt-in: `--rerank` (`RetrievalConfig.rerank`).
- **Cost:** a one-time 2.3 GB download, 4.6 s to load, about 2.6 GB of memory. Per question, about 4 s more on the Mac GPU at depth 20 (5.5 s with a 1,024-token cap; 2.4 s at depth 10); the eval goes from 20 s to about 220 s for 48 questions. A CPU-only server would be several times slower.

Dev set, 48 items (hybrid, translation, keyword weight 0.5, variants collapsed):

| Configuration | R@5 [95% CI] | R@10 | MRR | Law R@5 | Agency R@5 | Time per question added |
|---|---|---|---|---|---|---|
| no reranker | 0.55 [0.43, 0.68] | 0.67 | 0.38 | 0.69 | 0.38 | – |
| rerank top 10 | 0.58 | 0.68 | 0.40 | 0.67 | 0.50 | ~2.4 s |
| **rerank top 20** (512 tokens) | **0.61 [0.49, 0.73]** | 0.72 | 0.41 | 0.67 | **0.75** | **~4 s** |
| rerank top 20 (1,024 tokens)* | 0.61 | 0.76 | 0.42 | 0.71 | 0.62 | ~5.5 s |
| rerank top 30* | 0.59 | 0.76 | 0.41 | 0.67 | 0.62 | ~7 s |
| one ranking by reranker score (`--mix rerank`)* | 0.45 | 0.56 | 0.33 | 0.38 | 1.00 | ~7 s |

\* Measured before the code review's fixes (sigmoid scores; candidates past the rerank depth dropped instead of kept after the reranked ones). The rows without a star were measured after them; rerank top 20 gave the same figures before and after.

- **The gain is where slice 5 pointed:** agency items, whose right sections ranked 23–39, go from 0.38 to 0.62–0.75 (R@10 to 1.00). Overall R@5 0.55 → 0.61; multi-source items 0.12 → 0.25.
- **Interleaving still matters:** one ranking by reranker score, which unlike cosine compares across groups, lets the plain-language pages push law items from 0.69 to 0.38. The cross-encoder prefers explanations to statute text, just as cosine does.
- **Deeper is not better:** 30 candidates add time without gain; 20 is the best on every measure.
- **For phase 3 (hosting):** measured on CPU (the M3's cores, full precision), one question at depth 20 (40 pairs) takes 8.8 s with 2 threads and 7.4 s with 4; a typical cloud vCPU is slower. So the local model on the planned 8 GB CPU server would add 8 s or more to every answer. A hosted rerank API was not measured: it needs an account with a provider that offers one (OpenRouter does not). The options are a hosted rerank API (no memory cost, a per-call price, and EU data processing to check), a server with a GPU, or depth 10 on a bigger CPU server (R@5 0.58 instead of 0.61). Until that decision, reranking stays off by default; evals that use it say so in their header.

### Golden-set review (dev set)

Reviewed on 2026-11-21 with a review page showing each item's expected sources (with their text on the item's date), reference answer and expected behaviour; deliberately not what PermitNav retrieved or answered. All 64 items were marked correct, with no changes, and are now `checked`, so dev-set results are reported without `--include-drafts`. The review took about 4.5 minutes in all; the owner confirmed it as a full review.

It settles the questions the evals raised, as labelled:

- the deportation item (oos-deportation-work-permit-602) stays out of scope;
- put-apply-with-extension-302, family-spouse-put-income-401, family-spouse-stays-403 and work-new-or-extension-202 expect a direct answer, not a follow-up question;
- work-extension-insurance-history-204, work-update-pending-application-207 and work-switch-in-sweden-104 expect "not settled", not a follow-up;
- the expected Migrationsverket sections for the agency items stand.

So the behaviour eval's main finding, too many follow-up questions (15 items), is now a prompt problem to fix, not a labelling question. The hold-out set (24 items, private) is still unreviewed; it gets its own review before the hold-out run.

### Follow-up questions and unreadable replies

After the golden-set review confirmed the labels, the behaviour eval's main error (the model asking a follow-up question where the item expects an answer or "not settled") became a prompt problem. Rules 5 and 6 of `prompts/answer.md` were rewritten three ways, each measured over three full runs of the 64 dev items with Haiku 5.5 (one run swings by four or five items):

| Prompt | Runs (right of 64) | Mean | Real follow-ups asked (of 4) | Failed replies (3 runs) |
|---|---|---|---|---|
| original ("ask when it depends on facts you do not have") | 44, 42, 44 | 43.3 | 3–4 | – |
| A: answer by default, rarely ask | 53, 54, 50 | 52.3 | 0 | 0 |
| B: ask when the question doesn't say which permit, or for how long | 46, 48, 47 | 47.0 | 3 | 3 |
| C: answer by default; a missing date or duration is a condition to state; ask only when the question says nothing about which permit | 52, 48, 47 | 49.0 | 2 | 6 |
| **C, with unreadable replies asked for again (kept)** | **54, 52, 49** | **51.7** | 2–3 | **0** |

- **C is kept:** as good as A within the noise, and it keeps the follow-up behaviour the labels and D14 call for, which A drops. Rule 6 now also sends a question that names no permit, where knowing the permit would settle the outcome, to rule 5 instead of "not settled" (after the code review, worded to match rule 5's condition; one run afterwards: 54 of 64, none failed). The prompt's example of a broad question is deliberately not a golden question.
- **Unreadable replies:** two causes. The parser rejected replies with real line breaks inside JSON strings (strict JSON) and then picked up an inner quote object instead, which was a bug (fixed: `strict=False`) and behind most of the intermittent `failed` answers since slice 3. Separately, the model sometimes answers in prose or writes invalid JSON (unescaped quotes); the answerer now shows it its reply once and asks for the JSON object only (`REASK`), which costs one extra call on 1–3% of answers. An empty reply is repeated as the same request (an empty assistant turn is rejected); if the second call fails, the first answer and its cost are kept. Costs reported by `ask` and `eval-answers` include every call, and `eval-answers --out` keeps the earlier raw replies of a failed answer.
- **Is it the model's size?** Sonnet 5.5 (20× Haiku's price) was run once on the 20 contested items (follow-up and not-settled) with the same prompt and retrieval: 13 of 20 right, against 12–15 for Haiku, and it misses the same items. The broad questions (put-work-003, work-working-while-pending-105) get an answer with conditions instead of a question, and 204, 207 and 304 get a caveated answer instead of "not settled". So the remaining errors sit on a judgement boundary (sources that partly answer: an answer with conditions, or "not settled"?), not on model capability. Haiku stays the answer model; the full comparison, with the judge measuring content, is slice 8.

### Slice 7 results: the LLM judge

- **The judge (`evals/judge.py`)** gives two verdicts per answer, in two separate calls so neither can leak into the other: **correctness** against the reference answer (correct / partly / incorrect; `prompts/judge_correctness.md`, which sees no sources) and **faithfulness** to the sources the answer model was shown (every claim supported, or a list of the unsupported ones; `prompts/judge_faithfulness.md`, which never sees the reference). Statements about the sources ("the sources do not say …") need no support; a claim counts as supported if any source shown states it; a number or date needs a source that gives it.
- **Calibration set:** 30 answers from the current configuration, one per in-scope question pair plus six in the other language (`evals/judge/answers.jsonl`, `judge-sample`), labelled by the owner on a review page that hid the judge (`labels.jsonl`). Real answers are mostly right, so a judge that approves everything would agree with them; the set therefore also has **12 seeded errors** (`seeded.jsonl`): copies of real answers with one mistake planted (five wrong numbers, one wrong condition, two flipped conclusions, three invented requirements, one unsupported detail in an otherwise right answer), labelled by construction. Correctness agreement is gated on correct vs not correct; the exact three-level agreement is reported too.
- **Adjudication:** where the best candidate disagreed with a label, the owner looked again with the evidence (`adjudications.jsonl`). Five labels changed where the sources or the reference showed the label was wrong (202 had already been caught by the first judge run: its answer says "apply for a new permit, not an extension", against the reference and the owner's own experience); four changes the owner had first accepted were reverted because the cited source does contain the claim, or the claim needs no support under the judge's rules. Accepting a judge's view without checking the source is the easy path on such a page, and would make the calibration confirm itself. The five changed items make the agreement below somewhat optimistic; the independent check is agreement on answers the judge has not been calibrated on.
- **Candidates** (42 answers, two calls each):

| Judge | Correctness | Faithfulness | Real answers c / f | Seeded errors c / f | Per run | Notes |
|---|---|---|---|---|---|---|
| Mistral Large 4 | – | – | – | – | ~$0.45, ~85 min | reasoning cannot be turned off; ~6,000 thinking tokens and ~3 min a verdict at "low" |
| Mistral Large 2512 | 76% | 40% | 73% / 20% | 83% / 92% | $0.13 | over-flags faithfulness (wrong in 2 of 3 spot-checked claims); judged a flipped conclusion correct; upstream rate limits |
| GPT-6 Luna (low) | 55% | 40% | 43% / 17% | 83% / 100% | $0.04 | far too harsh: 15 of 30 good answers "partly" |
| Mistral Medium 3.1 | – | – | – | – | – | retired upstream ("invalid model") although still listed |
| Gemini 3.1 Flash Lite (low) | 86% | 83% | 93% / 80% | 67% / 92% | $0.12 | missed planted wrong numbers (90→80 %, 3→1 years); flipped its own verdicts between runs |
| **Gemini 3.5 Flash Lite (low), kept** | **90%, 88%** | **88%, 86%** | 93/93%, 90/90% | 83% / 75% (both runs) | **$0.10–0.13** | two runs; 4 of 84 verdicts changed between them |

- **Kept: `google/gemini-3.5-flash-lite` with low reasoning effort** (`JUDGE_MODEL`, `JUDGE_REASONING_EFFORT`). It catches every planted wrong number and flipped conclusion. **Its blind spot:** plausible added requirements ("you must also pass a Swedish B1 test [S12]") and small unsupported details; it missed 3 of 12 planted errors on faithfulness. Judged scores are more trustworthy for wrong content than for added content.
- **`eval-answers --judge`** judges every answered, follow-up and not-settled answer and reports correctness and faithfulness per expected kind; `--out` keeps each verdict and its unsupported claims. About $0.15 for the 64 dev items on top of the answers.
- **First judged run** (64 dev items, Haiku 5.5, default retrieval): **correct 39 of 48 items that should be answered (81%)** (answered 23/28, follow-up 3/4, not settled 13/16; 9 partly or wrong), and no unsupported claims detected in the 48 answers judged. Given the judge's blind spot, read faithfulness as an upper bound. The wrong answers are the list to work through, the way 202 was. Denominators are all items of a kind: a declined, failed or unreadable one counts as not correct, so declining more can never look better.
- **Production (D15):** offline, the judge sees only golden-set questions. If it later checks samples of real answers (online monitoring, phase 3), it sees user data and must run on an EU-compliant route; Gemini has one through Vertex AI in an EU region. Check the provider's data-processing terms before then.
- **Re-calibrate** whenever the judge model or a judge prompt changes (D19): `permitnav judge-calibrate`.

### Working through the judged errors

The second judged run (saved with `--out`) flagged 12 answers. Each was traced to its cause before anything was changed:

| Cause | Answers | Finding | Action |
|---|---|---|---|
| Conditions applied loosely | family-spouse-stays-403-en, family-spouse-put-income-401-en | 403 applied the "lived together abroad / well-established relationship" exception to someone it does not cover: 5 kap. 3 j § grants it only when the sponsor is a Swedish, EEA or Swiss citizen. 401 added a way to meet the support requirement ("including through your income") that no source gives. | Prompt rule 11: apply conditions exactly as the sources state them, check whom an exception is for, invent no ways of meeting a requirement. Both answers correct and faithful in both runs since. |
| Not combining sources | work-extension-insurance-history-204-sv | 6 kap. 4 a § point 4 makes refusal depend on 7 kap. 7 e §; both were in the context, but the answer stopped at "the sources do not say". | Rule 10 extended: combine a section with the one its rule depends on. Right in one of two runs since: not reliably fixed. |
| Answer language | 13 of 24 Swedish questions | Answered in English despite rule 8, with an English prompt and mixed sources. | The answerer detects the question's language (`language_of`) and tells the model ("Answer in Swedish, the language of the question"); when the question is neither clearly Swedish nor clearly English (another language, a tie, fewer than two words of evidence) no language is imposed. `eval-answers` reports "in the question's language" over every reply the model wrote, declines included, ignoring quoted passages and leaving out replies whose language cannot be told: 49 of 63 before, 63 of 63 in both runs since. |
| Retrieval depth | work-employer-steps-101-sv | The employer-preparation section ranks 14th: below page intros and a partly relevant section; not a collapsing or translation problem, and the reranker does not lift it into the top 8. | Not tuned for one question; the depth was measured as a whole (below) and stays at 8. |
| Missing source | work-union-statement-102-en/sv | No crawled section said what happens if the union does not reply. The owner found it: Migrationsverket's page for trade unions (`/andra-aktorer/fackforbund.html`, outside the crawl rules): "Om fackförbundet inte har yttrat sig inom 14 dagar kan arbetsgivaren gå vidare i processen utan att vänta in yttrandet", and otherwise Migrationsverket checks the collective agreement and wage statistics. | That page added to the crawl scope (only it, not all of `/andra-aktorer/`); 102 gets a second required group and a precise reference, its `as_of` moved to the day the page was first crawled (pages are dated by observation, D5). The Swedish answer now gives the 14-day rule; the English one does not reach the page (below). |
| Two words for one application | work-new-or-extension-202-en/sv | Migrationsverket's page says "submit a new application" for a new job; the law (6 kap. 4 a §) and the e-service ("Extend the existing work permit") treat it as an extension. The owner's experience settles it: "new application" means a new decision, because the permit is tied to an employer; the application category for someone with a valid permit is the extension. | References updated to lead with the extension and explain the page's wording; the phone service's advice is in the notes (D23). A prompt sentence for such cases (lead with the law's term, explain the page's) changed nothing in two tries and was removed. 6 kap. 4 a § is in the context (rank 4), yet the answer follows the page and adds "not an extension", which no source says. No crawled section names the e-service option. |
| Known kind boundary | work-working-while-pending-105-en/sv, oos-deportation-work-permit-602-en | Follow-up vs not settled; an out-of-scope question answered. | Unchanged (measured in the follow-up tuning). |

Two judged runs with rules 10–11 and the language fix: correct 41 and 39 of 48 (85%, 81%), the same as before within the noise; faithful 46 and 48 of 48; behaviour 49 and 53 of 64; language 63 of 63. The fixes repair the answers they target without moving the total, as expected for changes aimed at 2–3 of 48 items. Both new prompt examples were first written from golden cases (204, 403) and replaced with neutral ones before measuring.

Open points from this round:

- **Swedish-only pages and English questions (handled):** the trade-union page is the only one of 114 Swedish pages with no English version. For the English 102 question its 14-day section ranked 59th by meaning (cosine 0.56 against 0.66 for English union sections) though 2nd by keyword search, so it missed the top 8. Fix (`RetrievalConfig.translated_page_weight`, `translated_pages_untranslated_only`): for English questions, a third ranking in the page group, ordered by the Swedish translation's vector (scores stay against the question), fused with RRF.

| Configuration | R@5 | R@10 | 102-en: 14-day section | English questions' page sources in English |
|---|---|---|---|---|
| without | 0.53 | 0.66 | not found | 73% |
| A: all pages, weight 1 | 0.53 | 0.68 | rank 5 | 41% |
| **B: only pages with no English version, weight 1 (CLI default)** | 0.53 | 0.67 | **rank 1** | **70%** |
| B, weight 2 | 0.53 | 0.66 | rank 1 | 69% (crowds out 102-en's other requirement) |

  Over all pages the translated ranking pushed English readers' sources from English to Swedish twins (D6), for no recall gain; restricted to pages without an English version it reaches the Swedish-only guidance and leaves the rest alone. The English 102 answer now gives the 14-day rule. The page-language share is reported by `permitnav eval`.
- **A page's plain wording over the law's term:** in 202 the answer model prefers Migrationsverket's "new application" to the law's "extension" even with 6 kap. 4 a § in the context, and invents the contrast. A candidate for the answer-model comparison (slice 8): whether a stronger model reads the two together.
- **The language instruction can still slip:** one `ask` of a Swedish question (102-sv) answered in English, although both judged runs had every reply in the question's language.
- **More sources outside the crawl rules:** the trade-union page shows that useful guidance can live outside the applicant and employer sections. When an answer says "the sources do not say", check the site before treating it as a gap in the rules.

### Retrieval depth: 8 sources stay

Does giving the answer model more sources (`AnswerConfig.k`, `--k`) help? First without model calls, the share of expected sources that reach the model (search, transitional provisions and references together):

| Sources | Expected sources reaching the model | English | Swedish | Context |
|---|---|---|---|---|
| **8 (kept)** | 49 of 72 (68%) | 25/36 | 24/36 | ~3,100 tokens |
| 10 | 53 of 72 (74%) | 25/36 | 28/36 | ~3,800 |
| 12 | 55 of 72 (76%) | 26/36 | 29/36 | ~4,400 |

Then judged, two runs each:

| | k = 8 | k = 12 |
|---|---|---|
| Correct (of 48) | 41, 40 | 44, 43 |
| English correct (of 24) | 22, 20 | 22, 21 |
| Faithful (of 48 judged) | 48, 48 | 46, 45 |
| Behaviour (of 64) | 52, 55 | 51, 51 |
| Answer cost, 64 questions | $0.104 | $0.12 |

- **More sources help Swedish questions, not English ones:** about three more correct answers per run, nearly all Swedish; English unchanged.
- **More sources add unsupported claims, in both languages:** two or three per run, against none at 8. Of the five, three were substantive: content from the artists' page answering a general question (a near-miss variant slipping in), an inference no source states, and a claim about which trips count towards residence time that the cited source does not support.
- **Kept at 8 (owner's decision, D24):** the English slice is the headline, and there k = 12 adds unsupported claims without making answers more correct; in a legal answer an unsupported confident claim is worse than a missing detail. Not tried: k = 10, which may keep most of the gain with less dilution, and more sources for Swedish questions only (easy, but tuned to a 24-item slice).

### The hold-out run (phase 2 result)

The 24 private hold-out items were reviewed on 2026-11-22 (eight references made more precise, each new fact checked against the sources first; one cited court ruling, MIG 2017:24, kept in the item's notes because rulings are not crawled yet, D7) and then run **once** with the default configuration (hybrid search with translation and keyword weight 0.5, variant collapsing, the Swedish-only page ranking, k = 8, Haiku 5.5, the calibrated judge). Aggregate numbers only; the items stay private.

| | Dev set (tuned on) | **Hold-out (run once)** |
|---|---|---|
| Retrieval R@5 [95% CI] | 0.53 [0.41, 0.65] | **0.31** [0.14, 0.50] (18 scored) |
| Law items R@5 | 0.69 | 0.40 |
| English R@5 | 0.54 | 0.25 |
| Behaviour (right kind of answer) | 49–55 of 64 (~81%) | **14 of 24 (58%)** |
| Judged correct (items that should be answered) | 39–44 of 48 (81–85% at k = 8) | **11 of 18 (61%)** |
| Faithful (judged) | 43–48 of 48 | 18 of 18 |
| Answers in the question's language | 63 of 63 | 24 of 24 |

- **The dev numbers were optimistic.** Every phase 2 choice was tuned on the dev set (prompt wording, fusion weights, variant rules, the follow-up line), and part of the gain was specific to those 64 questions: about 20 points of correctness and 23 of behaviour do not carry over. The hold-out is also small (CIs overlap) and somewhat harder (more multi-source items; references just made more precise).
- **What carried over:** faithfulness (no unsupported claims detected) and the answer-language fix. Changes to *how* the system answers generalised; tuning of *what* it retrieves, and of when it answers rather than says "not settled", generalised less: four answerable hold-out questions got "not settled".
- **Phase 2's headline is therefore:** dev 81–85% correct, hold-out 61%; retrieval R@5 0.53 dev, 0.31 hold-out.
- **This hold-out is now spent.** Nothing may be tuned on it. Its failures can be read to find general causes (multi-source retrieval, over-caution), but every fix must be shown on new questions: a fresh hold-out of 20–30 items, reviewed the same way, before the next round of changes is judged.

### Why the hold-out scored lower (diagnosis, read-only)

The hold-out's failures were read to find general causes; nothing was tuned on them, and any fix must be shown on a fresh hold-out. Counts only; the items stay private.

1. **Situational questions do not reach the law, and the dev set hid it.** Of the 20 required sources the hold-out missed (outside the top 10), 17 are law sections. Most were near misses: of 30 required sources, 10 ranked in the top 10, 15 at 11–40, 3 at 41–100 and 2 beyond 100. The dev set's law score (R@5 0.69) was flattered by identifier questions ("What does 6 kap. 2 a § say?"), which the named-section lookup answers perfectly: 8 of 48 dev items, 2 of 18 hold-out items. A question that describes a situation in everyday words ("my family, after I lose my job") misses statute wording ("anknytning", "anställningen har upphört"); Swedish questions miss too, so this is vocabulary, not language.
2. **Over-caution follows.** With the deciding law section missing, the answer honestly says the sources do not say, which scores as "not settled" or a follow-up where an answer was expected. In one case the right section was retrieved and the answer still hedged: the "not settled" line from the dev tuning is too strong.
3. **The hold-out is harder in composition:** multi-source items are 6 of 18 (33%) against 8 of 48 (17%) in the dev set.
4. **Minor:** the waiting-times page ranks low for processing-time questions; the temporary-protection boundary is still unstable.

Candidates for the next round, each to be validated on a fresh hold-out, not this one:

- **Law near misses:** the reranker, since most misses sit at ranks 11–40, exactly the range it reorders (on the dev set it did not help law, 0.69 → 0.67, but there the law items were dominated by identifier questions it cannot improve); and legal-vocabulary query expansion, extending the existing translation step to restate a situation in statute terms.
- **Over-caution:** reserve "not settled" for questions the sources address but leave open.
- **Golden sets:** the fresh hold-out should look like real users' questions (mostly situational, few identifier ones), and the dev set should gain situational items so that dev numbers stop flattering law retrieval.

### Law retrieval for situational questions: what did not work (dev set)

Following the hold-out diagnosis, three fixes were tried on the dev set with throwaway prototypes (nothing was added to the code). Split by question kind, the dev set shows the same problem: law sources for situational questions reach the top 5 in 43% of cases (44 groups), identifier questions in 100% (8 groups).

| Try | Situational law in top 5 | Note |
|---|---|---|
| Baseline | 0.43 (0.57 in top 8) | |
| Reranker (built, opt-in) | 0.45 (0.52 in top 8) | Helps pages (0.35 → 0.50), not the law |
| Statute-style restatement of the question by Haiku (HyDE for the law), as extra vector and keyword rankings in the law group, weight 1 and 2 | 0.41–0.45 | No effect |
| Leave out the EU/EEA chapters (3 a and 3 b kap.), which never apply to the service's users | unchanged | Missed sections move up 1–6 places |
| A model names the likely sections, fetched by the named-section lookup | — | Haiku names 11 of 44 required sections and 4 of the 19 misses; Sonnet 22 of 44 and 8 of the 19, at about $0.012 a question and with 149 of 171 proposals not needed |

- **Why:** inside the law group, 24 of the 44 sources rank in the top 3, 5 rank 4–10 (cut only by interleaving with the other groups) and 15 rank below 10, often very deep (6 kap. 2 § at 99 for an insurance question, 7 kap. 3 § at 52 for a job loss). The missed sections are the long, general central provisions; their wording is too general for word or meaning similarity to pick them out. Only knowledge of the law finds them.
- **Decision:** law retrieval is parked. Section naming by a strong model is the only lever that worked and is a later design decision on cost (about 8× the answer's cost per question). The interleaving loss (5 of 44) is small and cheaper to address later.
- **Gotcha found on the way:** Haiku 5.5 spends its token budget on hidden reasoning first; with `max_tokens=300` it returned empty text. The query translator (400 tokens) was checked: every English dev and hold-out question has a cached translation.

### A softer "not settled" rule: tried and reverted

The spent hold-out was used as private development data for this fix (with the owner's agreement), because the dev set barely shows the over-caution: 0–1 answerable questions got "not settled" per dev run, against 4 of 14 on the hold-out. Hold-out 2 stays untouched.

Rule 6 of `prompts/answer.md` was rewritten to reserve "not settled" for questions whose main point the sources leave open, and to answer when a source states the deciding rule even if it does not mention the person's exact circumstances. Three runs each, with the judge (about $1):

| | Dev, right kind | Dev, judged correct | Hold-out, right kind | Hold-out, answerable → "not settled" |
|---|---|---|---|---|
| Old rule 6 (2 dev runs, 3 hold-out runs) | 52, 55 of 64 | 40–41 of 50 | 13–14 of 24 | 4, 4, 4 |
| New rule 6 | 48, 48, 50 of 64 | 41–43 of 50 | 13–15 of 24 | 3, 4, 4 |

- **No gain where intended, a loss elsewhere:** the hold-out's over-caution barely moved, while dev questions that really are open were answered as settled 7–9 times per run (2–3 before), and an out-of-scope question was answered. Reverted.
- **The diagnosis overstated this cause.** The hold-out's over-caution is two topics (each in two languages), identical in every run: one whose required sources were not retrieved at all (an honest "the sources do not say", so cause 1 again), and one borderline item where the answer gives the right rule but declines to draw the conclusion the reference draws from it (that a break does not reset a total counted over a period). A general prompt change was the wrong tool for one borderline item.
- **Where the hold-out findings stand:** law retrieval for situational questions is the real problem; over-caution is mostly its consequence. The one lever that worked for retrieval (a strong model naming the sections) needs a cost decision.

### Hold-out 2 and the close of phase 2

Hold-out 2 (22 private items, 11 topics in English and Swedish, drafted from Migrationsverket's own Q&A and rephrased as situations, human-reviewed, never used before) was run once against the frozen commit `71eb06a` (prompt hashes and full config printed in each report). Retrieval once; answers three times with the judge (about $0.30). Aggregate numbers only.

| | Dev set (tuned on) | Hold-out 1 (spent) | **Hold-out 2 (fresh)** |
|---|---|---|---|
| Retrieval R@5 [95% CI] | 0.53 [0.41, 0.65] | 0.31 [0.14, 0.50] | **0.61** [0.43, 0.80] |
| Right kind of answer | ~81% | 58% | **19–20 of 22 (86–91%)** |
| Judged correct | 81–85% | 61% | **20 of 22 in each run (91%)** |
| Faithful (judged) | 43–48 of 48 | 18 of 18 | 20–22 of 22 |
| In the question's language | 63 of 63 | 24 of 24 | 22 of 22 |

- **Not comparable to hold-out 1 as "better":** every hold-out 2 item expects a direct answer, and Migrationsverket's Q&A sections hold their answer in one place, so the set is easier by construction. It measures the answered path on realistic wording; follow-ups, "not settled" and out-of-scope questions are not covered by it.
- **The law problem shows here too:** items that need a law section (multi-source) have R@5 0.31, against 0.79 for page-only items — the same weakness the hold-out 1 diagnosis found.
- **Failures are concentrated:** the only incorrect answers are one topic (both languages, every run), answered as "not settled". Three answers in total were judged unfaithful, spread over two topics in single runs.
- **Hold-out 2 is now spent** once its failures are acted on; the next independent check needs a hold-out 3, which should include follow-up, not-settled and out-of-scope items and questions from real cases.

**Phase 2 closes here.** Its honest results: on fresh questions that should be answered, about 90% judged correct and faithful, in the question's language; on harder situational questions (hold-out 1) about 60%. The main open problem is law retrieval for situational questions (only a strong model naming the sections helped, a cost decision for later); over-caution turned out to be mostly a consequence of it.

---

## Phase 3

Build order (agreed 2026-11-22): widen the corpus first (MIG rulings, then position papers), because it is the only part of phase 3 that can change answer quality; then the HTTP API and container, tracing, CI eval levels and deployment.

**Position papers move to phase 4** (decided 2026-11-22): Lifos has no API, its search is blocked by robots.txt and Migrationsverket's pages do not link to the papers, so they need a curated list kept fresh through the Lifos RSS feed. They are versioned documents ("version 10.0"), which is what phase 4's freshness pipeline handles, and rulings showed that a new source type brings a small gain here. Phase 3's "with position papers and rulings" row is therefore "with rulings" only.

### Corpus widening 1: MIG rulings

- **Source:** the courts' open data API (Sök rättspraxis, PUH API, CC0), `GET /api/v1/publiceringar?domstolkod=MIOD`, 100 records a page, 1 request/s. One fetch (all 535 Migration Court of Appeal publications, with full text and cited sections) is saved as one raw download (`sources/domstol.py`).
- **Scope (`parsing/ruling.py`):** a ruling is kept if it cites sections on work permits, family ties, permanent residence or long-term residents (5 kap. 3–3 l, 5, 7, 8, 10 with 6 kap., 17, 18 §§, 5 a, 6, 6 a, 6 b kap., 7 kap. 3 and 7–7 f §§ of utlänningslagen; 4 kap. 4–4 f §§, 5 and 6 kap. of the ordinance) and none on protection, exceptional grounds, spårbyte, enforcement or studies, and if it was decided from 2009 (after the labour-migration reform of 2008-12-15). **97 rulings kept**; 406 out of scope, 32 older. One (MIG 2024:13) has no full text in the source and is kept with its summary.
- **Unit (D2):** `mig:2017:24`, the whole ruling: summary, cited sections, then the court's text. Dated by the decision date (`valid_from`, no end). A corrected text (or full text added later) withdraws the old one rather than ending it, since both start on the decision date. 1,644 chunks.
- **Citations (D7):** `cites` links to each cited section's wording on the decision date. Only 71 of 191 citations link: the others cite sections whose only stored wording starts after the ruling (6 kap. 2 § as amended 2026-06-01, for example). Until history is rebuilt (D10, phase 4), D7's check ("this ruling interpreted an earlier wording") cannot be relied on, so answers state each ruling's date and the prompt (rule 3) says to note that the law may have changed since.
- **Retrieval:** rulings form the "other" group. With an equal share in the interleaving they took about a third of the places: dev R@5 0.53 → 0.46, law 0.69 → 0.62, hold-out 1 0.31 → 0.19, with a ruling in the top 3 for 46 of 48 dev items. Now the group gets **one place, at rank 8** (`RetrievalConfig.other_slots`, `other_rank`; the same rank whatever k a caller asks for, and never in place of a section the question names): dev R@5 0.52, law 0.69, hold-out 1 0.31.
- **Answers (3 judged runs on dev and hold-out 1 each, against the same day's baseline):**

| | Baseline | With rulings |
|---|---|---|
| Dev, judged correct | 41, 40 of 50 (82%, 80%) | 41, 43, 44 of 50–51 (82%, 86%, 86%) |
| Dev, right kind | 52, 55 of 64 | 52, 53, 52 of 64 |
| Dev, faithful | 50, 50 | 50, 48, 47 |
| Hold-out 1, judged correct | 61%, 61%, 50% | 72%, 67%, 50% |
| Answer cost per dev run | ~$0.105 | ~$0.115 |

  - A small gain (3–4 points on dev, within the run-to-run noise) and no new risk: answers citing a ruling (67 of 208 judged) were 84% correct with 1 unfaithful, against 75% and 7 for the rest; none of the unfaithful claims came from a ruling.
  - The case that motivated it works: the insurance-history question now cites the precedent the reviewer named, but still labels the question "not settled".
  - **Kept.** Rulings are the right sources for edge cases at little cost, but they are not a fix for law retrieval on situational questions.

### The HTTP API and container

- **`POST /ask`, `GET /health`** (FastAPI, `api.py`) over the same pipeline and default settings as the CLI and the evals (`service.py`). Every `/ask` needs a bearer token; without `API_TOKEN` the app refuses to start unless local use is allowed explicitly. Private until the public beta (D15).
- **Concurrency:** requests run on worker threads. The embedder and reranker sit behind one lock (Hugging Face tokenizers are not thread-safe); each request gets its own translator with no disk cache, so no question text is stored.
- **Container:** CPU-only PyTorch on Linux (no CUDA libraries; image 3.3 GB), non-root, migrations on start, bge-m3 weights in a volume. `docker compose up` starts Postgres and the API. Locally: ~1.1 GB of memory, three concurrent questions answered in 10–13 s each.

### Tracing

- **OpenTelemetry, exported to Langfuse Cloud (EU)** over OTLP/HTTP (`tracing.py`); no vendor SDK, so the backend is a configuration choice (LangSmith, for instance, also accepts OTLP). Exporters come from the environment (Langfuse keys, or a local JSON-lines file); with neither, nothing is recorded.
- **Spans:** `ask` > `answer` > `retrieve` (> `embed`, `translate`, `embed`, `rerank`) and `generate`. Model calls are Langfuse generations with model, tokens and cost.
- **Only questions are traced** (added 2026-11-23). FastAPI (0.165) traces every request once a tracer provider exists, adding `fastapi.dependencies/endpoint/serialization` spans under each. In the first day on the VM, health checks (the uptime check every minute, Docker, deploys) and internet scanners made ~19K observations, ~97% of the total, and used 49% of the Langfuse Hobby plan's 50K monthly units. A sampler (`keep_trace`, parent-based) now keeps a trace only if its root is `POST /ask` or not an HTTP request at all (CLI, evals, the refresh's retrieval check); a dropped root drops its children. It decides on the start attributes (`http.request.method`, `url.path`), because FastAPI names the span only `POST` until routing has run. The tests' tracer uses the same sampler.
- **Eval runs are traced only on request** (added 2026-11-24). The day after the sampler fix, local eval runs (~10 observations per judged question: answer, retrieve, embeds, translate, generate, evidence check, two judge calls) used ~5,700 of the Hobby plan's 50,000 monthly units, and the nightly retrieval check another ~150 a night, while their per-item `--out` files and Cloud Logging already hold what was needed. The CLI now installs a tracer only for `ask` (one question, metadata) and for `eval`, `eval-answers`, `smoke`, `judge-sample` and `judge-calibrate` given `--trace` (e.g. for phase 5's Langfuse experiments). Without it no exporter is installed and spans cost nothing. Production (`POST /ask`) is unchanged.
- **Privacy:** the content mode is fixed in code, not configuration: the API and `ask` record metadata only (lengths, timings, tokens, costs, answer kind, unit ids); eval commands, which ask golden-set questions only, record full text (since 2026-11-27 so does a request sent with the maintainer's own token: see "Online evals" below). Exceptions are recorded by type, never by message (provider errors can hold account details or echo the question). Tests trace into memory only.
- **Measured (one question, Haiku 5.5):** about 8 s and **$0.0012 per question**: `generate` 6.0 s and $0.0012 (6,368 in / 1,056 out tokens), `translate` 1.0 s and $0.00005, the two embeddings 0.18 s, the database searches ~0.7 s. About $1.25 per 1,000 questions.

### CI eval levels

- **Every push and pull request, no model, no secret (job `retrieval-eval`):** the retrieval eval on the dev set against the eval corpus, a public release asset (`eval-corpus-2026-11-22`, 25.8 MB: every stored wording, links, page translations, `structure` chunks with bge-m3 embeddings; public source text with attribution, never rebuilt history), with the questions' vectors and translations replayed from `evals/queries.dev.json`. Deterministic: a restored database reproduces the local numbers exactly (R@5 0.5208, MRR 0.3537), so the job fails below R@5 0.52 or MRR 0.35. Works for pull requests from forks.
- **On merge to main, nightly and on demand, with the answer model (job `smoke`):** 12 dev questions covering every answer kind and both languages, chosen from the 35 that were right in all five dev runs of the current configuration. Checks: the answer kind, a citation for an answer, the reply's language. A failing question is asked once more; one failing question is allowed. Measured: 11, 12 and 12 of 12 in three local runs (one random flip in 36 answers), $0.019 a run. Runs on a CI-only OpenRouter key with a $5 monthly credit limit and an expiry.

### Deployment (Google Cloud, free trial)

- **One VM in Stockholm** (`europe-north2`, `e2-standard-2`: 2 vCPU, 8 GB), created with Terraform (`infra/`): static IP, firewall, the VM's own service account, an EU backup bucket. Docker Compose with Caddy in front (`deploy/`); the API and Postgres have no host ports. Live at a subdomain of the owner's domain (DNS only, no proxy: a proxy would see questions in plain text). The domain stays in the VM's secrets, not in the repo.
- **Deliberately minimal** (phase 3 is "small on purpose"): no managed database, load balancer, autoscaling or Secret Manager. These become relevant at the public beta, together with the EU model provider (D15); Compose keeps each upgrade separate.
- **Security:** from outside only TCP 443, TCP 80 (redirects to HTTPS) and ping (GCP's default ICMP rule) are reachable (verified: 22, 3389, 5432 and 8000 closed); SSH only through Google's IAP tunnel and OS Login; shielded VM; daily automatic security updates; the VM may create, list and read backups but not delete or overwrite them; a production Postgres password; secrets only in a root-owned `/opt/permitnav/.env`, never in Terraform, metadata or the repo; a server-only OpenRouter key with its own limit.
- **Backups:** nightly `pg_dump` to the EU bucket, versioned, kept 30 days. First run: a 24.7 MB dump.
- **The corpus** is loaded from the public eval-corpus snapshot; phase 4 adds re-crawling on the server.
- **Measured live (HTTPS, from Stockholm):** 7.7 s for an answer (17.1 s for the very first request after start), 4.1 s for an out-of-scope decline; API ~0.97 GB, Postgres ~0.18 GB, Caddy ~0.03 GB of memory; 9.5 GB of the 30 GB disk.
- **Found and fixed while deploying:** the VM first had `objectAdmin` on the backups (could delete them; now `objectCreator`, plus `objectViewer` because `gcloud storage cp` reads the destination first: the first backup run failed with 403 until then; verified that the VM still cannot delete a backup); GCP's default network allows SSH and RDP from anywhere (outranked by a deny rule for this VM; the default rules are the project's, not the module's); a token appended to a `.env` without a final newline merged into the previous line (the API's start-up check refused the empty token, as designed).
- **Trial deadline:** the $300 credit runs for 90 days; about $55–60 a month is used. Before it ends, upgrade the billing account or move (a database dump, a new VM, a DNS change).

### Monitoring

- **Cloud Monitoring and Logging** (`infra/monitoring.tf`), within their free allowances, alerts by email (the address only in the git-ignored `permitnav.tfvars`).
- **Is it up?** An uptime check on `/health` every 5 minutes from six regions (HTTP 200, `"ok"` in the body, a valid certificate); "PermitNav is down" when two or more regions fail (Google's 1200 s alignment recipe).
- **Did the nightly backup fail?** `backup.sh` writes INFO or ERROR to Cloud Logging: an `EXIT` trap reports every non-zero exit (also a missing variable, which skips an `ERR` trap), and a systemd `OnFailure=` unit reports a killed run. "PermitNav backup failed" fires on any ERROR.
- **Not:** a "backup missing" absence alert (its window is shorter than a day, so it would fire before every nightly run; a VM that is down is caught by the uptime check), and container log shipping (Docker's `gcplogs` driver can stop containers starting when Cloud Logging is unreachable; logs stay on the VM).
- **Tested live, end to end:** a real backup logged INFO; a forced failure (a bucket that does not exist) logged ERROR and the alert email arrived; all six regions' uptime checks passed.
- The API logs only the first part of a provider error (`OpenRouter HTTP 402`), never its body, which can carry account details.

### Deploy on merge (pull-based)

- **The VM pulls, GitHub does not push** (`deploy/update.sh`, a systemd timer every 5 minutes): GitHub needs no credentials for the VM, and nothing outside can reach in; the VM only reads the public repository.
- **Only checked commits:** the ruleset on `main` already requires *Secret scan*, *Lint, types and tests*, *Retrieval eval (no models)* and (since the image slice) *Build image*; the VM checks them again for the exact commit (GitHub's public check-runs API), against a push that bypassed the ruleset. A pending check means "try again later".
- **Safe switch:** pull the image CI built (since the image slice; before, the VM built it), restart, wait up to 5 minutes for the health check, then for the site to answer over HTTPS through Caddy, with a valid certificate (since 2026-12-19; before, a broken web server went unnoticed); if not, roll back to the previous commit. If Caddy did not work before the deploy either, only the API decides and an ERROR says so: the new version may be the repair. A failed commit is remembered and skipped until a newer one arrives, so a broken merge cannot restart the service every 5 minutes. A commit whose check failed is reported once and not remembered, so a re-run that passes is deployed; a required check missing after an hour (a renamed job) is reported once.
- **Database migrations:** when `migrations/` changed, a backup is taken before the deploy, and a failed deploy is **not** rolled back automatically (old code on a migrated schema can pass the health check and still fail); the alert says so and points to the restore.
- **One at a time:** a lock shared with the boot-time build; the timer waits for the startup script; the script runs from a private copy, since a deploy may change the script itself. A changed Caddyfile recreates Caddy (a single-file bind mount keeps the old file).
- **Alerting:** each deploy logs INFO or ERROR (`permitnav-deploy`); every failure path reports (explicit reports, an `EXIT` trap, an `OnFailure=` unit for a killed run); "PermitNav deploy failed" fires on ERROR.
- **Not automatic:** changes to `infra/` (Terraform, the startup script) are applied by hand. A deploy reaches the server up to 5 minutes after the merge's checks finish.
- **First run (2026-11-22):** installing the timer on a VM whose checkout predated `update.sh` made the timer's first run fail at once ("No such file"); the `OnFailure` unit logged an ERROR and the "deploy failed" alert fired, as designed. A VM created from scratch clones the current `main`, so this only affects the move from manual updates. The first deploy (`a1a3969`) was then started by hand and logged `INFO deployed`; the next merge was deployed by the timer alone.

### Images and the supply chain

- **Order of the rollout:** the VM's startup script (Terraform metadata) is updated before the first image-based deploy, so a reboot runs the recorded image instead of trying to build it; the GHCR package turned out public on CI's first push (it inherits the repository's visibility through the image's source label; checked with an anonymous pull), so no manual step was needed.
- **Build once, run that:** CI's "Build image" job builds the API image on every pull request (a broken Dockerfile fails it) and, on `main`, pushes it to GHCR as `ghcr.io/bxljoy/permitnav-api:sha-<commit>`. The VM pulls that image and runs it **by digest**; it no longer builds. What runs is what CI built, a deploy takes seconds instead of a build on 2 vCPUs, and a rollback runs the previous digest. GHCR, not a cloud registry: the image holds only the public code (no secrets, data or model weights), so a public package is free, needs no credentials to pull and works unchanged on any provider (the platform after the GCP trial is open: GCP, AWS or another).
- **Push or pull is left for the platform decision:** pull keeps working on any provider; a push deploy's authentication is provider-specific (GCP: Workload Identity Federation and IAP; AWS: GitHub OIDC to an IAM role and SSM).
- **Dependencies:** Dependabot (`.github/dependabot.yml`) opens weekly pull requests for Python (`uv.lock`, minor and patch updates grouped), GitHub Actions and the Docker base image, each gated by CI. `pip-audit` checks the hashed lock file (all extras) on every CI run; not a required check, since a new advisory can turn it red without any change here. First run: no known vulnerabilities in 243 locked packages.
- **Actions pinned to commit SHAs** (with the version as a comment, which Dependabot keeps current): a moved or compromised tag cannot change what runs.

---

## Phase 4

Build order (agreed 2026-11-23): 1. a daily re-crawl on the server with a "what changed" log and alerts; 2. amending acts (SFS RSS) and in-force dates (SFSR); 3. rebuilding history back to 2023 (checked against lagen.nu); 4. version selection (asking for the application date when a transitional provision depends on it) with a version-dependent eval slice; 5. position papers (curated list + Lifos RSS) and the golden-set drift check.

### Slice 1: the daily refresh

- **`permitnav refresh`:** fetch each source separately (statutes, Migrationsverket, rulings: one site being down does not stop the others; a failing page or statute is recorded, not fatal), ingest, build and embed `structure` chunks (the strategy production searches; only changed sections get new chunks), then summarise the change log for the run.
- **On the VM** (`deploy/refresh.sh`, systemd timer at 02:30 UTC, before the 03:30 backup): a one-off container from the running image, sharing the deploy lock; raw downloads kept as evidence in a volume. After the refresh, the retrieval eval runs on the **live** corpus with the recorded dev questions (the image carries the public dev set): below the CI gate, or a golden item's source gone, is an alert. Results go to Cloud Logging ("PermitNav refresh failed" on any ERROR; kills and crashes through an `OnFailure` unit).
- **The "what changed" log** (`change_log`, migration 004): one row per section added, changed, removed or re-dated, with a unified diff for changes; a page that disappears logs its sections as removed; a corrected ruling as changed. Replaced wordings are paired with the most similar new text (a download can also announce a future wording, which is "added"). It is the service's own data: not in the public eval-corpus snapshot.
- **Unchanged downloads are not stored again** (~100 MB a day otherwise): the existing file is reused, with this fetch's time, so what is seen again is observed from today.
- **A bug found on the way:** a section whose text changed without a new amending act (a published correction, or a parser change) kept its start date, and ingest crashed on the overlap rule: every daily run would have failed. A new wording with the same start date now replaces the old one for its whole period, and the old one is withdrawn.
- **Snapshots from an older schema import:** migrations only add, and COPY names its columns, so the eval corpus need not be republished after each migration; a snapshot from a schema the database has not reached is refused.
- **First real run (local, 2026-11-23):** statutes, 227 Migrationsverket pages (3,072 sections) and 97 rulings all unchanged since 2026-11-20: "no changes". The phase's first check (a real source change caught and logged) waits for a real change; the mechanics are covered by tests that edit a page, a statute section and a ruling.

### Slice 2: in-force dates from the amendment register

- **The gap:** the consolidated text marks an amended section with its act ("Lag (2026:385)") but gives no date for changes already in force, so 546 of 981 current statute wordings had no start date. An undated wording counts as applying on any earlier date, so a question dated before an amendment got the newer wording, and the rulings' D7 check could not compare wordings.
- **Sources** (3 requests a day in the refresh): the amendment register SFSR (rkrattsbaser.gov.se, Regeringskansliet; one page per statute: every amending act with its scope, in-force date and a transitional-provisions flag) and the SFS publication feed (svenskforfattningssamling.se, the authentic publication: new acts as issued, usually before the register and the consolidated text include them). Parsed in `parsing/sfsr.py`; acts kept in `amending_act` (migration 005).
- **Dates applied conservatively** (`corpus/dates.py`): only wordings with no start yet; an act's in-force date for its sections and transitional provisions, the statute's own in-force date (2006-03-31) for sections never amended; acts partly "on a day the government decides", undated in the register or with several dates are skipped (the register does not say which sections start when); a date that would overlap another wording is skipped and reported; each date is a `dates` row in the change log naming its source.
- **Result (2026-11-23):** 520 wordings dated (418 by their act, 88 original, 14 transitional), no conflicts; **546 → 40** undated. The rest belong to partly pending acts (resolved by ikraftträdande ordinances, which the feed announces) or acts the register gives no date for (the act's PDF has it): later refinements.
- **Early notice:** a feed act not yet in the register is logged once as a new amending act. The feed is optional: an unreadable feed is reported and the dating still runs.
- **Links follow the dates:** after dating, the transitional links and (for `--source sfsr`) the rulings' citation links are rebuilt, since both are chosen by start dates.
- **Retrieval unchanged** (dev R@5 0.5208, MRR 0.3537): every golden question is dated after these starts. The gain is for dated questions before an amendment and for answers stating when a rule took effect.
- **Code review (high): 3 important, 5 nits, all fixed with regression tests (308 tests).** An unreadable feed crashed the whole ingest (now reported, dating continues); an Ikraft with several dates gave every section the first one (now no single date: skipped); dating alone left ruling and transitional links on the old wordings (now rebuilt); the overlap check is deferred to commit, so the savepoint never caught it (now immediate during dating); dates were logged at the register page's first fetch time, missing from the refresh summary (now this run's time); wordings in force until a government decision were never dated (now dated: 44 → 40 undated); `fetch/ingest <sfs>` ignored the given statutes; a feed item's guessed statute was never corrected by the register.

### Slice 3: older wordings rebuilt from the amending acts

- **The gap:** the corpus held only today's wording of each section (plus changes seen since November 2026), so a question dated before an amendment got no wording of that section at all. On 2024-01-01, 305 of the law's sections and 163 of the ordinance's had a wording that applied.
- **Method** (`corpus/history.py`): every amending act prints the new wording of each section it changes, with a footnote naming the act whose wording it replaced ("Senaste lydelse 2018:319"). From each current wording that started after 2023-01-01, walk back: the wording before act A is that section's text in the act A's footnote names, from that act's in-force date (slice 2's register) until A's. Stop at a wording in force on 2023-01-01, at the statute as enacted (2006), or at a step that cannot be taken, each counted with its reason.
- **No footnote is not proof of no amendment:** an act replacing a whole chapter ("upph. 4 kap.; nya 4 kap.", 2026:1142, 2026:1425) prints its sections without footnotes. Taking the 2006 wording there was wrong (caught by the lagen.nu check), so the register decides: the latest earlier act whose scope ("Omfattning", parsed in `parsing/sfsr.py`) names the section or its chapter gave the wording before; if it repealed the section, there was none; if no act names it, the statute as enacted.
- **Renumbered sections** ("Senaste lydelse av tidigare 9 § 2013:606") keep their earlier wordings under their former number, which is what the section was called then.
- **Sources:** the act PDFs, fetched once each (an act never changes): svenskforfattningssamling.se from April 2018 (HTML page → sealed PDF), rkrattsdb.gov.se `/SFSdoc/<yy>/<yy><nnnn>.PDF` before (TLS valid again; no robots.txt on either). 162 PDFs (≈30 MB); the fetch plans which acts the rebuild reads and follows the acts they name.
- **PDF text** (`parsing/sfs_act.py`): pypdf for words and order; it splits ≈0.6% of words in the printed SFS ("arbetstillstå nd"), mended using pdfminer.six's text of the same act as a dictionary only (pdfminer keeps those words whole but drops and reorders words in the newer PDFs: 8 self-check failures against pypdf's 3). Layout handled: page furniture, headers glued to the next line ("SFS 2017:2212 kap."), footnote numbers glued or spaced ("18 a §4", "8 c § 3", "beslut 1"), footnotes resynced after a miss, wrapped headings, chapter headings without a full stop or absent (one-chapter acts take it from the enacting clause), broken words at line ends.
- **Verified two ways:**
  - *Self-check against today's text:* where an act is still the latest for a section, its printed wording must equal the consolidated text: **608 of 611** match; the 3 are faults in the consolidated text (an ordinance section marked "Lag (2026:1260)", two sections holding two wordings).
  - *Independent check against lagen.nu* (its consolidation after act K shows act B's wording when B ≤ K < the act that replaced it): **309 of 318** rebuilt wordings match (2 consolidations, 2023 and 2025); the other 9 are lagen.nu's own formatting (spaces before punctuation, dash lists shown as numbers, appended headings, pending markers).
- **Result:** 338 older wordings, as ordinary dated versions with the act PDF as their download (the consolidated-text ingest never treats them as its own). Sections with a wording on a past date: 2023-01-01 law 303 → **483**, ordinance 159 → **222**; 2025-01-01 333 → **500**, 179 → **235**; today unchanged. Transitional provisions and rulings link to them (610 links): a ruling from 2024 is compared with the wording of 2024 (D7). Example: the EU Blue Card salary threshold dated 2024-06-01 now retrieves the 2013 wording ("en och en halv gånger" the average salary), dated 2025-06-01 the current one (1,25 gånger).
- **Repeatable nightly:** a rerun stores nothing new; a wording read differently after a parser fix replaces the earlier rebuild (the old row withdrawn, kept as evidence) and only it is re-embedded. Retrieval eval unchanged (R@5 0.5208, MRR 0.3537): every golden question is dated November 2026.
- **Known limits** (each a counted stop, never a guessed wording): sections changed only by a word swap ("ordet … ska bytas ut", e.g. 2014:655) or a pure renumbering, whose new wording no act prints (28); acts with no single in-force date (5); wordings of sections in a replaced chapter whose earlier act is not dated. Sections repealed since 2023 and not re-added are not rebuilt (no current unit to walk from). A pre-existing parser fault found on the way: the consolidated text's `21 kap. 10 §` unit held all of chapter 22 (Tribunalvittnen); fixed below.
- **Code review (high): 7 important, 3 nits, all fixed with regression tests (329 tests).** A page body could be cut at an arbitrary line after a footnote mark (my resync change had detached a check), and a footnote glued to its number ("14Ändringen") was not one: both fixed, and an earlier act's section whose footnote was not found is no longer used; a heading item in the register scope hid every section after it ("rubr. närmast före 21 §, 12 kap. 14 b …"), and "5 kap. den nya 2 c §" read as the whole chapter; an unreadable register or act PDF crashed `fetch`/`ingest` (now reported, the rest runs); transitional links were not rebuilt after the rebuild; a rebuilt wording whose dates change on a later run (a corrected in-force date) stayed stale (earlier runs' overlapping rebuilds are now replaced); the fetch planner and the walk disagreed on footnotes without "Senaste lydelse"; wordings ending on a government decision were not walked; act PDFs were parsed once per statute (now once per process); a stopped walk left an empty unit for a former number.

### Slice 4: version selection, with a version-dependent eval slice

- **What transitional provisions actually depend on** (the 34 substantive points of acts in force since 2023): not one "application date" but several facts — when a **permit was granted** (2026:457/459, 2026:1221 p2, 2026:1686 p3), when an **extension was registered** (2026:295 p2 and 2026:605 p2: extensions of work permits granted before 2026-06-01 keep the old salary rule if registered by **2026-12-01**; 2026:1746 p3: by 2027-10-01), when an appealed **decision** was made (2026:295 p3 and others), when an **application came in** (2026:1686 p2), and for crime-related ones when an offence was committed. The live example: until 2026-05-31 a work permit needed "god försörjning" = a salary of at least **80 %** of the median (6 kap. 2 § första stycket 1, ordinance 5 kap. 8 a § in SFS 2023:570); from 2026-06-01 at least **90 %** (SFS 2026:295).
- **Eval slice** (`evals/golden.versions.jsonl`, 12 items): the transition case (granted February 2026, registered this week → 80 %), too late (registered January 2027 → 90 %), granted after the change (→ 90 %), no dates given (→ both branches), and historical `as_of` 2024-06-01 (work permit → 80 %; EU Blue Card → 1.5 × the average salary, the rebuilt 2013:606 wording).
- **Measured before changing anything:** retrieval R@5 0.67; right kind 10 of 12; judged correct 11 of 12, faithful 12 of 12. The transition case, the no-dates case (both branches, in both languages) and the historical questions were already right: slices 2–3 supplied the dates and older wordings, and context assembly already followed a retrieved *section* to its transitional points and the older wording they keep (D4, D11).
- **The gap:** the other direction. A retrieved *transitional point* ("… gäller 6 kap. 2 § första stycket 1 i den äldre lydelsen") came without the section it names, so for the late extension the model said the new rule applied but that the sources did not say what it requires ("not settled"). Fix (`answering/context.py`): a retrieved point that names sections brings each (up to two, only sections its act changed, so the statute is right) in the wording that applies on the date (`referenced`) and in the older wording the point keeps alive (`older_wording`); a point naming no section brings nothing.
- **After:** the late-extension case answers 90 % with the reason (registered after 1 December 2026); slice judged correct 12 of 12 (third run; right kind 11 of 12). The dev set does not regress: right kind 51 of 64 (before 49–55), judged correct 44 of 48 (92 %; before 81–85 %), faithful 45 of 48 — single runs, within the noise.
- **D8 in practice: answer both branches rather than ask.** D8 says the assistant asks for the date a transitional provision depends on; answer rule 5 (phase 2) says a missing date is a condition to state, never a reason to ask. Measured: with no dates given, the answer states both branches correctly in every run and language ("if granted before 1 June 2026 and registered by 1 December 2026: 80 %; otherwise 90 %"). That is complete, faithful and spares a round trip, so rule 5 stands and D8's "asks" is read as "makes the answer depend on it". The transitional provisions still decide which wording applies; the system adds no date rule of its own.
- **Eval lessons:** a historical reference must not require knowledge from after its `as_of` (the Blue Card reference first required the 1.25 × threshold, enacted in December 2024, for a question dated June 2024). Two "unfaithful" flags were judge blind spots: the date the system gives the model ("today is 23 November 2026") and Migrationsverket's SEK 34 470 (its own figure, on a dozen pages).
- **Open (the CI part is done, see below):** a generic historical question ("what salary for a work permit?", as of 2024) sometimes gets a follow-up about the permit type (2 of 6 answers) — the phase 2 follow-up behaviour, not a version issue. The version slice needs the rebuilt history, which the CI corpus snapshot (exported before phase 4) lacks: it runs against a live corpus until the snapshot is re-exported with the history.
- **Code review (high): 3 important, 4 nits, all fixed with regression tests (334 tests).** A named section that was itself a later hit was added first as a shortened `referenced` source and the hit then dropped (now skipped: it comes in whole, as the hit); a point naming its statute after the section ("5 kap. 8 a § utlänningsförordningen") matched nothing because references were read without a statute (now each linked section is matched in its own statute's terms); named sections had no budget and their older wordings were not shortened (now at most 4 sources in all, shortened like references); several named sections were cut in id order, not the order named; the slice's items now use the README's `version-dependent` type; a test picked "today's wording" by `valid_to IS NULL`. Chapterless statutes are not handled (none in scope). After the fixes: slice judged correct 12 of 12, faithful 12 of 12, right kind 11 of 12.

### The version slice in CI (eval corpus 2026-11-23)

- **Decision (2026-11-23): the rebuilt statute history is published** in the public eval corpus, reversing a phase 3 note that kept it "served by the app, not published". It is derived only from official SFS acts (no copyright), and the code that rebuilds it is public in this repository, so the data gives little away; publishing it lets CI test version-dependent answers on every pull request. The change log stays unpublished.
- **New corpus** `eval-corpus-2026-11-23` (27.4 MB; 5,297 wordings with the rebuilt history, 6,250 `structure` chunks with embeddings), checked in an empty database the way CI loads it: the dev set replays unchanged (R@5 0.5208, MRR 0.3537).
- **New CI step:** the version-dependent slice with its recorded queries (`queries.versions.json`, no model): R@5 0.6667, MRR 0.3056 → minimums 0.66 and 0.30 (a minimum above the score fails, exit 3).

### Fix: chapter 22 read into 21 kap. 10 §

- **Cause:** the consolidated text prints chapter 22 as "22 kap. " / blank line / "Tribunalvittnen"; every other chapter has its title on the heading line ("21 kap. Tillfälligt skydd"). The parser's chapter pattern wants the title on the same line, so chapter 22 was never seen and its 7 sections were read as the end of 21 kap. 10 §. Fix (`parsing/statute.py`): a bare "N kap." block followed by a short one-line title is joined into one heading. Checked on both statutes: the only differences are the 7 sections of chapter 22 added and 21 kap. 10 § back to its own text; the ordinance is unchanged.
- **The same source read differently is a correction, not a change in the law** (`corpus/store.py`): the first local ingest ended the bloated 21 kap. 10 § on the crawl date and started the corrected one then (an estimate), so a question dated before today would have kept the bloated text. The law only changes with new source text: when a download has the same bytes as the previous one from that URL and one wording of a section is replaced by one undated (or same-start) reading, the new reading takes its place for its whole period and the old reading is withdrawn. Its start carries over only if it still names the same amending act (otherwise the register dates it again); its end is what the source says now. 21 kap. 10 § now reads correctly from 2006-03-31; the change log keeps the diff.
- Chapter 22's sections are dated by the register (2006-03-31, and 22 kap. 2 § by its act) and get their history rebuilt; both CI gates unchanged (dev R@5 0.5208, versions 0.6667).
- **Code review (high): 3 important, 2 nits fixed with regression tests (339 tests); 1 pre-existing already handled.** The correction rule compared the source with the download the wording was first read from, so any change to the source since then defeated it (now: the previous download of the same URL); a corrected reading inherited a start that came from an act it no longer names, and an end date it no longer has (both fixed); a chapter title on its own lines that wraps was still missed, silently (now joined, and a heading that still cannot be joined is a parser warning, which stops that statute's ingest instead of misreading it); several wordings of one section changed at once still take the estimated path (documented, not seen). Links to a withdrawn reading: the statute ingest rebuilds transitional links at its end, ruling links are rebuilt by the riksdagen/domstol steps.

### Slice 5: Migrationsverket's legal position papers

- **Discovery within the rules.** Lifos's search, its result pages and "Nya RÄS och dokument" are closed to crawlers (`robots.txt`: `Disallow: /sokning*`, added by Migrationsverket on 2026-04-15); the news archive has no index page; only single document pages, their PDFs and the legal department's RSS feed (the latest 5 announcements, about a month) are open. So a person runs the search in a browser ("Rättsligt ställningstagande" in the title: 96 results on 10 pages) and saves the result pages; `permitnav import-lifos-results <folder>` reads them (title, RS number, version, date, document id), deduplicates by RS number (5 papers had an older version in the results), suggests relevance from the title (include / exclude / review), and writes the review file `curation/position_papers.csv`, where a person's decisions are kept across re-imports. Result: 91 papers, **15 in scope** (work, extensions, family, maintenance, permanent residence, several grounds, the Turkish association agreement), 76 out (asylum, detention, return, procedure, EU free movement). The import caught a stale version web search had found (RS/084/2021 v6.0 of 2023; current: v8.0 of 2026-07-12).
- **Keeping it current without crawling the search:** the nightly refresh reads the feed. A newer version of an in-scope paper is followed (its announcement page links the document) and remembered in the raw volume (`lifos/latest.json`, which survives container restarts); a paper not in the review file is reported (`NEW POSITION PAPER …`) for a person to decide on in a pull request. Each version is fetched once.
- **TLS:** Lifos chains to Let's Encrypt's "Root YR", not yet in Mozilla's list (certifi, Debian). The cross-signed copy (`root-yr-by-x1.pem`, signed by ISRG Root X1, checked against certifi and against the self-signed Root YR's key) completes the chain to a root already trusted; no new root of trust. Since 2026-12-15 www.migrationsverket.se sends an intermediate that did not issue its certificate (DigiCert EV RSA CA G2 for a leaf from DigiCert G5 TLS RSA4096 SHA384 2021 CA1), so every fetch failed with CERTIFICATE_VERIFY_FAILED (browsers fetch the missing one themselves). The right intermediate (`digicert-g5-tls-rsa4096-sha384-2021-ca1.pem`, from the leaf's CA Issuers address at DigiCert, sha256 pinned in a test, signed by DigiCert TLS RSA4096 Root G5 in certifi) is loaded too, with partial chains kept off so neither file is trusted on its own.
- **Parsing** (`parsing/position_paper.py`, pypdf with the slice 3 word mending): one unit per numbered section (`rs:RS/084/2021/2.1.3`, D2), found by its title from the table of contents (a contents list can be stale after a revision: the body's numbers win; older papers have unnumbered contents, numbered 1, 2, 3 in order). Page furniture and footnotes are left out; footnote blocks are found by their number and a mark earlier on the page glued to a word, a punctuation mark after a word ("utlänningslagen.6", "utsatta:16"), or ")." after a number, never by a heading that looks like a footnote ("2 Gällande rätt") or a number ("MIG 2018:5"). Checked: 228 sections, no furniture or footnote text left, and the words not kept are fewer than the headings' words in every paper (nothing of the body lost).
- **Dates:** each section starts on the paper's last revision that changed it or a section above it (the revision table on page 1: "2026-07-12 8.0 2, 2.1, 2.2 …"), else on the paper's own start; a new version's revised sections end the old wording on its date, unchanged ones stay one wording (stored by document, since each version is its own download).
- **A retrieval fix the papers exposed:** BM25's collection statistics (document count, average length, document frequencies) were computed over all sources, although each group is ranked on its own. 636 chunks of position-paper prose made "permanent uppehållstillstånd" common and reordered law sections no paper competed with (dev R@5 0.5208 → 0.5104). Each group's BM25 now uses its own collection: with or without the papers the law and guidance rankings are identical, dev R@5 stays 0.5208 and dev MRR rises from 0.3537 to **0.3728**; the version slice: R@5 0.6667, MRR 0.3056 → 0.3021 (one item). The CI snapshot gives the same numbers.
- **Answers:** position papers are an `other` source (with the rulings); the prompt says what they are: Migrationsverket's interpretation, binding for its staff but not for courts, above its web pages and below the law and the court's rulings, cited as "RS/number/year".
- **Effect on answers (dev set, judged): none measurable, either way.** Three judged runs with the papers against two without (one with the old global statistics): correct 38, 39 of 48 with; 44 (global statistics) and 42 without; right kind 54, 53 with; 51, 53 without; faithful 43, 47 with; 45, 46 without. Split by whether the context changed: on the 30 questions where the model saw exactly the same sources with or without papers, the scores still moved by 1.5–2 points (pure run-to-run variation); on the 20 where a paper came in, by 0.5–1. The dev questions that point to position papers (permanent residence: conduct, gaps between jobs) were right without them and stay right. Answers use a paper in their context rarely (2–3 of 19 answers per run): on these questions the law and Migrationsverket's pages carry the answer. To measure what the papers add, the golden set needs questions whose answer is the agency's interpretation (e.g. how conduct is weighed for permanent residence, the maintenance calculation in family cases, the burden of proof in family cases): a next step, not a reason to hold the papers back. Retrieval with the papers: dev R@5 0.5208, MRR 0.3728; versions R@5 0.6667, MRR 0.3021.
- **Code review (high): 8 important, 2 nits, all fixed with regression tests (356 tests).** The refresh never fetched Lifos but now ingested it, so every nightly ingest would have failed (the refresh steps now come from one source list, and a test checks that every source the ingest reads is fetched); a new version moved an unchanged section's start forward when a section above it was revised (history lost), backdated a changed section the revision table does not name, and ended a dropped section on the download day (now, against what is stored: unchanged sections keep their start, changed ones start no earlier than the new version, dropped ones end when it starts); importing older saved results could move a row back to an older version; a feed announcement's first document link was trusted (now the linked document must name the RS number and version) and one failing item stopped the rest; feed text was not unescaped or safely decoded; a page without its main PDF crashed the fetch on an `assert`, and an appendix could be taken for the main document; a paper taken out of scope stayed searchable (its sections are now withdrawn); answers citing only a paper had no "Källa: Migrationsverket".

### Slice 5: golden-set drift check (D17)

- **What drift is:** a golden item is written against the sources as they read on its `as_of`; evals keep running it with that date, so it never turns wrong by itself, but it can stop describing the rules people ask about now. `permitnav golden-drift` (`corpus/drift.py`) checks each expected unit of each item written "as of today" (version-dependent items test another date on purpose and are left out): a **newer wording** in force since the item's date, a Migrationsverket **page that reads differently** today, a **corrected** reading of the wording the item was written against (e.g. the chapter 22 fix), or a source **gone**. Those need review; a dated **upcoming** change is reported for information (the item stays valid until then).
- **In the nightly refresh:** after the live-corpus eval. The items needing review are remembered in the raw volume (per set of golden files, and only once the warning is logged, so an alert that could not be sent comes back the next night); items new since the last run are a WARNING (`refresh drift: … (new: …)`) and their own alert, "PermitNav golden items need review" (`infra/monitoring.tf`): once per item, a review rather than a failure. A run that cannot check is an ERROR (the refresh alert).
- **Review (D17):** `permitnav golden-drift --draft drafts.jsonl` writes a fresh copy of each item that needs review, dated today, `review: draft`, with what changed in its notes; a person checks it against today's sources and adds it to the golden set. The old item stays as a historical test: an item with a fresh copy (`<id>-YYYYMMDD`) in the same file is no longer followed for drift, only the newest copy is. `--today` runs a what-if without touching the saved state.
- **Today (2026-11-23):** dev set: no item needs review; 4 items (5 kap. 18 §: switching to a work permit in Sweden, working while an application is pending) have a dated change from 2028-01-01 (SFS 2026:1687). As if on 2028-02-01, those 4 need review. Holdout 1: none; holdout 2: 4 upcoming.
- **Code review (high): 5 important, 3 nits, all fixed with regression tests (363 tests).** A statute section that ends with nothing in its place (repealed, or dropped) was not reported (now `gone`, or `upcoming` when it ends later); an item stayed "needs review" forever after its fresh copy was added (an item with a `<id>-YYYYMMDD` copy is now historical); the record of reported items was one list for every golden file (now per set of files) and was saved before the warning was logged (now saved only after the warning is written, so a lost alert comes back); a drafted translation could point at an original that was not drafted; a failing drift run kept no output for diagnosis; "today" now follows Swedish time, like the corpus's page dates.

### Golden questions about Migrationsverket's interpretations

- **Why:** the dev set could not tell whether position papers help (its questions are answered by the law and the web pages). `evals/golden.interpretation.jsonl`: 4 scenarios × EN/SV whose answer is the agency's legal position, each expecting the paper section and the law section it interprets (`multi-source`): which incomes count for permanent residence (RS/084/2021 3.1.1: only the applicant's own taxed income from employment or business; not a spouse's income, savings or benefits); whether unpaid taxes or fines can stop permanent residence (RS/084/2021 3.2: yes, they can be enough on their own); an extension applied for after the permit expired (RS/082/2021 2.3–2.4: a new application, 5 kap. 18 § decides; as a rule no work while it is processed, RS/084/2021 3.1.1); and whether the employer matters in family maintenance (RS/008/2026 2.3.3.1: its seriousness and ability to keep paying are assessed). Drafted from the papers' own text, reviewed and checked 2026-11-23. A fifth topic (applying on several grounds, RS/083/2021) was dropped: the paper's text is abstract procedure without a clear answer to a realistic question.
- **Baseline (2026-11-23):** retrieval R@5 0.12, MRR 0.08; right kind 3 of 8; judged correct 4 of 8, faithful 8 of 8. **When the paper reached the context, the answer used it and was correct** (both conduct items, the paper at rank 8 in the "other" slot); mostly it did not reach the context at all: papers share the single "other" slot (rank 8) with the rulings. So the limit is retrieval of position papers, not the model: the next experiment (and phase 5's `get_position_paper` tool) is measured on this slice.
- **Not in CI yet:** the CI corpus snapshot (2026-11-23) predates the papers; the recorded queries (`queries.interpretation.json`) are ready for when it is re-exported with them.

### Experiment: retrieving position papers (measured on the interpretation slice)

- **Question:** papers reach the model only through the single "other" slot (rank 8), shared with rulings; on the interpretation slice the expected paper section was among the answer's 8 sources in 3 of 8 items. Two variants, both options, **off by default**:
  - (a) `paper_slots` (`--paper-slots`): papers get a group and a slot of their own, at rank 7, before the "other" slot;
  - (b) `paper_follow_law` (`--paper-follow-law N`): with a paper slot, prefer the paper sections that cite one of the top N law sections found (a paper interprets the law it cites; citations read with the reference parser, once per wording) over the best match among all papers.
- **Results** (recorded queries, no model):

| Variant | Paper section among the 8 sources (interpretation slice) | Dev R@5 | Dev R@10 |
|---|---|---|---|
| shared "other" slot (default) | 3 of 8 | 0.52 | 0.67 |
| (a) own slot | 4 of 8 | 0.52 | 0.63 |
| (a) + (b), following the top 3 or 5 law sections | 4 of 8 | 0.52 | 0.63 |
| two paper slots + (b) | 4 of 8 | 0.52 | 0.60 |

- **Why (b) changed nothing:** for the items that miss, the law search itself misses the law the paper interprets (the family-employer question retrieves 5 kap. 18 §, 9 kap. 17 §, 6 kap. 6 c § instead of 5 kap. 3 j §; the late-extension question 6 b kap. 7 §, 5 kap. 3 § instead of 5 kap. 18 §), the known phase 2 weakness for situational questions. The citations are right (RS/008/2026 2.3.3.1 cites 5 kap. 3 j §; RS/082/2021 2.3 cites 5 kap. 18 §). On these questions the papers are not the bottleneck; one-pass law retrieval is. That is phase 5's job: an agent that searches, judges the evidence and searches again (for instance a paper first, then the law it cites).
- **Decision:** neither variant becomes the default (one more item, against dev R@10 0.67 → 0.63); both stay as options, like the reranker, for phase 5 to reuse.
- **Found on the way:** recorded queries were refused whenever *any* retrieval option was added (the recording kept the whole config), which would have failed CI the next time an option appeared. Replay now compares only the settings that decide which texts are embedded or translated (the golden file, drafts, mode, translation settings, keyword weight); a text that was never recorded still fails the replay. The smoke command had its own copy of the check and failed on main after the merge (CI's PR checks don't run the smoke slice); it now uses the same comparison, checked with a real smoke run on the recorded queries.

## Phase 5 plan (revised 2026-11-23)

The roadmap's phase 5 was written before anything was measured. Five changes, each from a result:

- **A fixed workflow with one flexible step, not a free agent loop.** The measured failure is specific: one search pass misses the right law section for situational questions (phase 2: recall about 0.43; the paper experiment: the family-employer question retrieves 5 kap. 18 § instead of 5 kap. 3 j §). So: search → sufficient? → at most two targeted extra searches → answer → verify. A free plan-and-act loop costs more and varies more, and judged runs already vary by about 3 answers in 48.
- **Fewer tools, and the missing one.** `get_position_paper` and `get_ruling` become `get_unit`; `follow_citations` is new (a paper or page → the law it cites, and back: the hop the paper experiment showed is missing; the citations themselves are right); `what_changed` moves to phase 6.
- **Intake extracts; at most one question.** Phase 2 (answer rule 5) and phase 4 slice 4 both measured that stating the branches beats asking. This narrows D14's "at most 3 questions" to one, asked only when the answer splits into more than two or three branches.
- **Memory on the client.** The API is stateless; the client sends the "your situation" structure back with each request, so nothing is stored on the server (D14's "session only, never persisted", kept by construction).
- **Verifier cheap-first.** Faithfulness is already 43–48 of 48, so the gain may be small: deterministic checks first (numbers, dates and sections in the answer appear in the cited source, in the wording valid on `as_of`), an LLM claim check only if they miss real errors.

- **Conversation and learning (added 2026-11-23).** A narrow assistant is fine; what makes one feel bad is a clumsy refusal, not feeling like a conversation, and slow answers. So: the client sends the last several turns, not one (sources are still searched fresh each turn); the conversation is saved in the browser with delete and export, and progress is shown while answering (both phase 6). Learning without storing what people ask: production traces already hold the answer kind, the sections retrieved and cited, the top score, timing and cost, but no text; a coarse topic label is added to them, and the question text comes only through the two consent paths of phase 6 (the thumbs-down form and the off-by-default question donation). This learns more slowly than logging everything, which is the accepted price for questions about people's immigration situations.
- **Comparisons in Langfuse (added 2026-11-23).** Tracing so far records production metadata and full-text eval traces, but no scores, so variants are compared in local tables only. Phase 5 adds: the judge's scores attached to eval traces (Langfuse's scores API, from eval commands only; production traces stay metadata-only and unscored, since a real question has no reference answer), and each variant as an experiment over the same golden items, so a per-question side-by-side comes with cost and latency. Only the public golden sets go to Langfuse; holdouts stay private (D17). Plus a production dashboard (p50/p95 latency, cost per question, answer-kind shares; a rising "not settled" share is a warning). Free-plan note: each eval run of 48 questions is a few hundred observations, so repeated runs (three per variant) need watching against the 50K monthly units.
- **The reranker is re-decided after the second search.** Phase 2 measured +0.06 R@5 at ~4 s on a GPU, mostly on agency pages, and no gain on situational law recall; on the VM's 2 CPUs it would likely break the 20 s budget (an estimate). Re-measure it on the current pipeline and time it on 2 CPUs once the second search exists; on only if it still helps within the budget.

**What the eval lacks for an agent:** 4 follow-up items, no multi-turn items, 8 interpretation items. Before building: about 10 multi-turn items and more situational-law items, three runs per variant, a fresh holdout for the final number.

**Budget:** at most about $0.01 and 20 s per question (plain RAG: $0.0012, 8 s). **Stop rule:** if the second search does not beat plain RAG on situational law retrieval, the rest is not built as an agent.

**Build order:** 1. failure analysis by question type and the new eval items; 2. the second-search workflow with `follow_citations`; 3. intake and client-side memory; 4. the verifier; 5. the comparison table, as Langfuse experiments with judge scores; then the reranker re-measured.

### Step 1: where plain RAG fails (2026-11-24)

One run each on the dev, version and interpretation sets (68 questions with sources; the 16 out-of-scope ones left out), at main `b4c9ea6`, local corpus equal to production (history, papers). Answers by Haiku 5.5, judged by Gemini 3.5 Flash-Lite (D19). Retrieval: R@5 dev 0.52, versions 0.67, interpretation 0.12. Answers: dev 40/48 correct, versions 12/12, interpretation 5/8.

**Retrieval decides most of it.** When every expected source reached the answer's context, 35 of 42 answers were good (right kind and judged correct); when one was missing, 11 of 26.

| Question type | n | good | all expected sources in context |
|---|---|---|---|
| identifier (names a section) | 8 | 7 | 8 |
| lookup | 12 | 8 | 5 |
| multi-source | 16 | 9 | 5 |
| not-settled | 14 | 9 | 6 |
| needs-follow-up | 4 | 2 | 4 |
| version-dependent | 12 | 9 | 12 |
| time-dependent | 2 | 2 | 2 |

**Expected source groups in the top 8, by source kind:** law 0.58 (identifier 1.00, multi-source **0.21**), pages 0.35, papers 0.38.

**The 22 answers that were not good fall in three groups:**
- **Retrieval missed a source (10):** a law section, page or paper the answer needed never reached the context, and the answer was wrong, partly right or "not settled" (employer steps 101, union statement 102, new-or-extension 202, spouse income for PUT 401, late extension 803, family employer 804). This is what a second search can fix.
- **Answered where the sources don't settle it (5):** right facts, wrong kind (205, 207, 301, 304 ×2); in 4 a page that shows the open point was missing. Partly retrieval, partly the answer kind.
- **Cautious with every source present (6):** asked a follow-up or said "not settled" although the context held the answer: the 2024 version items 705 ×2 and 706 (the date is in the question; a known generic follow-up behaviour), working while pending 105 and 302-sv (follow-up kinds), plus one partly right (504-sv). Intake that fills in the dates, and the answer prompt, not search.

**What a second search could reach.** Of 33 missed law groups, **14 are cited by a source already in the top 8** (a page, ruling, transitional provision or another section): one citation hop finds them. But following every citation adds a median of 9 new sections per question (p90 26, max 32), so the hop must be selective (the model picks, or code ranks the cited sections against the question). The other **19 are cited by nothing retrieved** (e.g. 5 kap. 7 § for permanent residence, 5 kap. 3 j § for the family employer, 7 kap. 3 § for job loss): they need a different query, the model's rewrite of the search.

**Consequences for the build:** the second search targets the 10 retrieval failures (~15% of questions) and should be measured on them plus no loss elsewhere; `follow_citations` needs a selection step; the 6 over-cautious answers are for intake and the prompt, not the agent loop. One run only: differences of 1–2 answers are within run-to-run variation (phase 4 slice 5).

**New eval items (drafts, for review):** `golden.multiturn.jsonl` (6 scenarios × EN/SV; new optional field `turns`, the earlier questions; plain RAG asks the last question alone, the judge sees all) and `golden.situational.jsonl` (4 × EN/SV, aimed at sections no retrieved source cited). Plain-RAG baseline, one run:

| Slice | R@5 | R@10 | right kind | judged correct |
|---|---|---|---|---|
| multi-turn (12) | 0.04 | 0.15 | 5/12 (5 follow-up questions instead) | 7/12 |
| situational (8) | 0.12 | 0.12 | 5/8 (3 "not settled") | 7/8 |

Without memory the model mostly asks back, which is the right behaviour for a question it cannot place; memory should turn those into answers. Situational answers were often right from Migrationsverket's pages although the law section was missed: retrieval misses there cost citations more than correctness.

**A golden-set error found while drafting.** A work-permit holder's family is granted permits under **4 kap. 4 a § utlänningsförordningen** (a maintenance requirement, its level in 4 c §, no housing-size requirement, the same validity as the worker's permit), not under 5 kap. 3 a § utlänningslagen, which is about families of people resident with permanent residence or a permit with well-founded prospects of long-term residence; 5 kap. 3 j § (housing of sufficient size and standard) applies to the latter. The draft housing item first expected 3 j §; the answer model, faithful to Migrationsverket's page, said a one-room flat is not in itself a problem, and was right. The checked dev item `family-spouse-004` expected 5 kap. 3 a § for a work-permit holder's spouse (its notes had asked to check the ordinance; never done): corrected to 4 kap. 4 a § utlänningsförordningen (dev R@5 unchanged, 0.52; neither section is retrieved for it, Migrationsverket's family pages are). `family-spouse-put-income-401` (5 kap. 3 m § fjärde stycket for such a spouse's permanent residence) was re-checked and holds: three years with any temporary permit, and the 3 a § conditions apply once the worker has permanent residence; its reference answer now gives Migrationsverket's order (the worker first) and the 3 j § requirement.


### Step 2: a second search, measured (2026-11-24) — off by default

**What was built** (`agent/second_search.py`, `prompts/evidence_check.md`; `--second-search` on `ask` and `eval-answers`, `--check-model` to choose the check's model): the agent loop of the plan, without a framework. After the first search (unchanged), a model reads short excerpts of the sources and decides whether they contain the rule that decides the question; if not, it names at most two steps, carried out by deterministic tools that all take `as_of`: `get_section(statute, chapter, section)`, `follow_citations(from)` (the cited sections closest to the question, at most 2, since following all adds a median of 9) and `search_rules(query, sources)` (at most 3 new hits in one kind of source). New sources go after the first search's; any failure (model error, unreadable reply, nothing found) leaves the first search as it was. The second version adds a **table of contents** of the covered chapters (utlänningslagen 5, 6, 6 a–c, 7; utlänningsförordningen 4–6; the law's own subheadings, ~6,000 characters) so `get_section` names real sections, and a stricter rule for "enough" (work out the deciding section first; a page describing the same requirement, or a neighbouring section, does not count).

**Result** (88 questions with sources across dev, versions, interpretation, situational and multi-turn; one judged run each; answers by Haiku 5.5, judge Gemini 3.5 Flash-Lite):

| | Plain RAG | Check: Haiku | Haiku + contents | Sonnet 5.5 + contents |
|---|---|---|---|---|
| Expected law groups in the context | 67/112 | 75 | 85 | **87** |
| Every expected source in the context | 45 | 50 | 53 | 53 |
| Right kind of answer | 62 | 60 | **65** | 60 |
| Judged correct | **71** | 66 | 70 | 66 |
| Steps taken | 0 | 42 | 61 | 102 |
| Cost per question | **$0.0019** | $0.0027 | $0.0031 | $0.0163 |

Haiku as the check model needs reasoning effort `low` and 2,000 tokens: at 800 it spent them all reasoning and replied with nothing. Excerpts are cut short on purpose; without saying so, the check asked for sources it already had.

**Why answers did not follow the search.** With the table of contents, the second search fixed 7 answers and broke 8 (Haiku). The fixes added the deciding section (5 kap. 7 § for permanent residence, 5 kap. 18 § for working while an application is pending, Migrationsverket's page on updating an application). Most breaks are one trap: for a work-permit holder's family the check added the law's general family rules, 5 kap. 3 a §, 3 j §, 3 l § or 3 m § — their headings fit the question exactly — where the ordinance's 4 kap. 4 a § ("Uppehållstillstånd för familjemedlemmar i vissa fall") applies; the answer model then trusted them (housing-size requirements that do not apply, 951; 004; 901; 952). Sonnet as the check model fell into the same trap, at 8.5 times the cost of plain RAG and over the $0.01 budget. The limit is not the model's strength: the law's structure points to a neighbouring rule, and no search step can tell which of several similar rules applies.

**Decision: the agent loop is not built further.** The stop rule's letter (situational law retrieval) was met — +18 law groups — but its purpose was better answers, and those stayed flat. The second search stays as an option, off by default, like the reranker and the paper slots, so it can be re-measured with one flag when something changes (intake, a verifier, a stronger answer model). Phase 5 continues with what does not depend on searching better: intake and memory for follow-on questions (asked alone, 5 of 12 got the right kind of answer), then a verifier that checks that each cited rule fits the situation described — the new bottleneck.

### Step 3: intake and memory for follow-on questions (2026-11-24)

**What was built** (`agent/intake.py`, `prompts/intake.md`): when a question comes with the user's earlier questions (memory, kept by the client: the server stores nothing), one model call (the answer model, reasoning effort low) rewrites it into a self-contained question in the same language, carrying over only facts the user stated and never adding assumptions, and records the user's situation (permit, dates, employer change, family, other; only fields the user mentioned). Search and answer then use the rewrite, exactly as plain RAG does. Without history there is no call, so single questions cost what they did; any failure (model error, unreadable reply, empty rewrite) falls back to the question as asked. At most the last 6 earlier questions are used.

**API:** `POST /ask` takes an optional `history` (at most 6 earlier questions, each validated like `question`: stripped, 1–2,000 characters; more is a 422). The response adds `understood_as` (the rewrite, when there was one) and `situation`, returned only to the asker so they can see and correct what was understood (the editable panel in phase 6). Traces record the number of earlier turns and which situation fields were stated, never the text. Eval: `eval-answers` passes each item's `turns` as history (`--no-memory` asks them alone, the plain-RAG baseline); `ask --earlier "<question>"` (repeatable) does the same from the command line.

**Result** (the 12 multi-turn items, two judged runs each, same corpus and answer model):

| | Plain RAG (asked alone) | With memory |
|---|---|---|
| Expected source groups in the context | 2/30 | **10/30** |
| Right kind of answer | 5, 6 | **9, 8** |
| Judged correct | 4, 6 | **6, 7** |
| Asked back what the user meant | 6, 4 | 0, 1 |
| Cost per question | $0.0016 | $0.0020 |

Fixed: 902 (en and sv; plain RAG asked back, or declined the Swedish one as out of scope), 903-sv, 905 (from asking back to a partly right answer). Unchanged: 903-en and 904, whose wording already carried enough. Worse: 901 (both) and 906-en — without memory the model asked back (judged acceptable); with the full question it tried to answer for a work-permit holder's spouse, was pulled between the law's general family rules and the ordinance's, and said "not settled". The same rule-choice trap as in step 2, now made reachable: the case for the verifier (step 4).

**Decision:** memory on (it costs a call only when there is history). The client sends the history from phase 6.

**Code review (high), all fixed with regression tests:**
- **The answer's language was taken from the rewrite**, which can carry the earlier turns' language into a follow-on asked in another one (a Swedish "och min make?" after English questions could get an English answer). It is now taken from the question as asked.
- **History was formatted into the system prompt**, so a newline in a client-written question could pose as an instruction. The conversation now goes in the user message as JSON (each question on one line), and the prompt says it is data.
- **A rewrite had no length limit.** One longer than any question the API accepts (2,000 characters) is not used; the question as asked is.
- **Model calls were under-counted:** the answer span's `permitnav.model_calls` now counts the intake and second-search calls; `ask` prints how a follow-on was understood and the rewrite's cost; a failed answer in an eval keeps the rewrite it paid for.
- **Placeholder situation values** ("None", "unknown", "N/A", "okänt"…) were shown as if the user had said them; they are dropped, and the prompt asks to leave unmentioned fields out.

A third memory run after the fixes: right kind 11/12, judged correct 8 (within the earlier runs' spread or slightly better).

**Second review (`/ship`, high), fixed:** a client may send a whole conversation (up to 50 earlier questions; only the last 6 are used) instead of getting a 422 from the 8th question; a question echoed back unchanged except for its whitespace no longer counts as rewritten (it was shown back as "understood as"); when memory is skipped, the result and the intake span say why (`model error`, or the reply's finish reason such as `length`), and the rewrite gets 2,500 tokens instead of 1,500; `eval-answers` now uses memory by default, as production does, with `--no-memory` for the plain-RAG baseline (single questions are unaffected: no history, no call); the service builds its rewriter once. Not changed: during a provider outage a follow-on waits for two failing calls (intake, then the answer) before the error, which only matters while everything else fails too.

### Experiment: plain-language descriptions of law sections (2026-11-24) — off by default

**Why the family rule is not found.** For the work-permit spouse questions (004, 901, 951, the production follow-on), utlänningsförordningen 4 kap. 4 a § ranked among law sections: by vector **outside the top 200** (86 once), by keyword 10–12, hybrid 119–141. Its text says whom it is for only through section numbers — "a person granted a permit under 5 kap. 10 § utlänningslagen in cases under 6 kap. 2 § första stycket … a family member under 5 kap. 3 a §" — never "work permit" or "spouse"; its heading ("Uppehållstillstånd för familjemedlemmar i vissa fall") is indexed but does not say *work*. Meaning-based search cannot follow numbers.

**What was tried.** Adding the cited sections' headings ("reference glosses") moved its similarity to the questions only 0.40 → 0.41 (the top law hit scored 0.55–0.62). A model-written plain-language description ("applies when someone who has a temporary residence permit, for example for work, wants to bring close family…") scored **0.56–0.61**, level with the top hit. So: `permitnav describe` (`corpus/descriptions.py`, `prompts/describe.md`, migration 006) describes every statute and transitional wording in Swedish and English with the answer model (1,404 of 1,405, $0.39 once; a reply with notes or a second version is rejected and retried), stores it in `unit_description` (model, prompt hash) and indexes it as chunks of kind `description`. A section found through one is always given to the answer model with its own text (the SQL returns the wording's first text chunk), never the description.

**Result (retrieval, no model cost):**

| | dev R@5 | versions R@5 | situational R@5 | multi-turn (alone) R@5 |
|---|---|---|---|---|
| without descriptions | 0.52 | 0.67 | 0.12 | 0.04 |
| descriptions in the same pool as the text | **0.47** | 0.62 | **0.25** | 0.15 |
| a separate description ranking, fused at weight 0.25–2.0 | 0.49–0.53 | 0.62–0.67 | 0.12 | 0.04–0.10 |

In the same pool the descriptions find the hidden sections (004-sv: 4 kap. 4 a § at rank 3) but make every section sound like an everyday answer — short plain text scores higher against any question than legal text — so general and procedural sections (utlänningsförordningen 3 a kap. 5 §, 5 kap. 1–3 a §; utlänningslagen 14 kap. 3 a §) pushed precise ones out of dev's top 5 (8 items lost, 3 gained), below the CI gate. As a separate fused ranking, dev is safe, but a section found only by its description never gets enough score to reach the top 5, so the situational gain disappears.

**Decision:** off by default (`description_weight = 0`; `--description-weight` to re-measure). The diagnosis stands — law that names its subject only by section number is invisible to embeddings — but making it visible does not tell the system which visible rule to prefer: the same rule-choice problem as the second search, one step earlier. Descriptions are not generated in production. They may still serve the verifier (checking whether a cited rule concerns the person's situation).

### Step 4: a verifier, probed (2026-11-24) — not built

**Question:** can a model, shown the question, the answer and the cited sources exactly as the answer model saw them, tell when a cited rule does not apply to the person's situation or does not say what the answer attributes to it? Probed on 22 answers (memory on; answered, judged and verified in one process so all three see the same sources): 7 judged not good, 15 good. Prompt: check each cited source's own scope (whom and which case it covers) and that it states what is attributed to it; flag only what the sources themselves show.

| Verifier model | Flags on bad answers (want 7) | Flags on good answers (want 0 of 15) | Cost for 22 |
|---|---|---|---|
| Haiku 5.5 | 2 | 6 | $0.016 |
| Sonnet 5.5 | 2 | 9 | $0.23 |

A first round that rebuilt the sources from the database flagged 11 and 13 of 16 good answers: the older wordings and the dates the answer model sees were missing, so a verifier must get exactly the answer's context.

**Why not build it:** the bad answers in this run mostly did not cite a wrong rule; they declined ("not settled") or asked back where the sources answered (804, 953, 954, 906-en, 901-en) — a claim checker cannot fix an answer that makes too few claims. The family questions that cited a neighbouring rule earlier (004, 951, 901-sv) were correct this time (memory, and run-to-run variation). As a gate, a verifier that flags 40–60% of good answers would damage more answers than it fixes. Some of its flags are real mis-citations the judge tolerates (a statement cited to the wrong source in 701, a ruling summarised too loosely in 902), so it may serve later as an offline citation check in evals.

### Phase 5 outcome (2026-11-24)

Built and on: intake and memory for follow-on questions (API `history`, `understood_as`, `situation`). Built, measured and off by default, each re-measurable with one option: the second search (`--second-search`, `--check-model`), plain-language law descriptions (`describe`, `--description-weight`). Probed and not built: the verifier. Measured against plain RAG: memory raised follow-on questions from about half to about three quarters with the right kind of answer; nothing raised judged correctness on single questions. The remaining failures are (1) choosing the right rule among similar ones and (2) the answer kind — declining or asking back when the sources answer. (2) is an answer-prompt calibration problem best tuned on real questions (phase 6 feedback) rather than on this eval set. The agent framework (LangGraph) was not needed: the workflow that stayed on is fixed code (intake → search → answer).


## Phase 6

### Slice 1: the chat UI (2026-11-24)

**What it is.** A small React + TypeScript app (`web/`, Vite) built in the Dockerfile's first stage and served by the API itself at `/` (FastAPI `StaticFiles`, mounted after every API route, only when a build exists). Same origin as `/ask`, so no CORS and no change to Caddy's routing.

- **Access until the beta:** a one-time "access token" screen, checked with `GET /auth-check` (no question, no model call); the token is kept in the browser's local storage and sent with each request. A refused token returns to the screen; "Sign out" also deletes the conversation.
- **Conversation:** kept in local storage only (survives closing the tab on that device; "Delete conversation" removes it); the last 6 earlier questions go to `/ask` as `history`, so follow-ons use phase 5's intake. A failed request puts the question back in the box.
- **Answers:** the answer kind as a label (a question back, not settled, out of scope), paragraphs and lists with clickable `[S1]` markers, the sources listed with their dates, "understood as" for a follow-on and "your situation, as understood" (collapsed), the rules' date and credits, and "Copy answer" (text, sources with dates and links, the rules' date, the answer date and the notice).
- **Sources:** a side panel (over the page on phones) with the quote, its unofficial translation, the full text of the exact wording cited (`POST /source` by `version_id`, which every citation carries: an older wording shares its unit with the current one) and a link to the original.
- **Progress:** a pending line with seconds elapsed ("usually 8–15 s"); real stages come with streaming (slice 2).
- **Notices:** "You are talking to an AI … not legal advice" above the conversation from the first view, and the API's notice in every copied answer.

**Privacy and safety choices.** The page loads nothing from other sites (system fonts, no CDN, no analytics), so no third party learns that someone opened an immigration question; Caddy sends a Content-Security-Policy of `'self'` only, no framing. Caddy's request limit rose from 16 to 64 KB for the history (6 questions of up to 2,000 characters, JSON-escaped). The UI renders model text as text (React escapes it); markers become buttons only when the answer has a citation for them.

**Checked in a real browser before review** (three bugs no unit test caught): a visually-hidden label stretched by the composer's layout rule made the page scroll sideways; an effect written as `useEffect(() => el.scrollIntoView(…))` returned the Promise that `scrollIntoView` now returns, which React later called as a cleanup — the page went blank when an answer arrived (effects now use block bodies); the model's `**bold**` showed as literal asterisks (now rendered, stray ones dropped).

**Code review (high), all fixed:**
- **An older-wording citation opened today's wording** in the panel: `/source` looked a source up by unit and date, but an older wording (kept alive by a transitional provision) shares its unit with the current one. Citations now carry `version_id` and the panel fetches exactly that wording (checked in the browser: 6 kap. 2 § "god försörjning", 2023-11-01 to 2026-06-01, next to its own quote).
- **`/source` is a POST:** with the unit and date in the URL, Caddy's access log would have recorded which provisions each person opened.
- **A conversation deleted while an answer was loading came back** when the answer arrived; a late answer to a deleted conversation is now dropped.
- **An unanswered question stayed in the saved conversation** (token refused, or the tab reloaded while waiting) and was sent as history afterwards; it is taken out on every failure and dropped on load.
- **An intro line straight before its bullets** rendered as one paragraph with literal dashes; lines are now split into paragraph and list runs.
- **Sign out keeps nothing:** signing out on purpose deletes the conversation from the browser (a shared computer); a refused token keeps it.
- Smaller: examples use the chosen "rules as of" date; the source panel has its own error messages; Enter while an input method is composing (Chinese, Japanese, Korean) no longer sends; the UI is served by explicit GET routes (`/`, `/favicon.svg`, `/assets`) instead of a catch-all mount, so unknown API paths still 404 and trailing-slash redirects still work.

**CI:** the web app's type-check and unit tests run inside "Lint, types and tests", its build inside "Build image" (both already required checks, so `deploy/update.sh` and the ruleset need no change); `npm audit` of the runtime dependencies joins the dependency audit.

### Slice 1b: a UX pass after the first real use (2026-11-24)

The first use on production showed the "Rules as of" control as a bare browser date field ("yyyy-mm-dd" next to the word "today") right where questions are typed. Changed, and checked in a browser at 1,288 px (the author's screen), at iPhone 14 width (390 px) and in dark mode:

- **The date is a chip inside the composer:** "Rules as of today", or, once set, a highlighted "Rules as of 15 February 2026 ×"; clicking it opens a small popover that explains what the date does, with the date field opening on today rather than empty. Dates read as people read them ("1 May 2026") in the chip, on questions and in answer footers; the API keeps ISO dates.
- **One composer field:** the text box grows with the text (up to a third of the screen), with the chip and a round send button inside it; "Enter to ask · Shift+Enter for a new line" below it, hidden on touch devices.
- **Phone:** the header keeps one line ("Delete" instead of "Delete conversation"); a shorter placeholder that fits.
- **Reading:** a slightly narrower column (720 px) and more space between paragraphs.

The edges that looked cut off in the first screenshots were the screenshot's crop: the page fits the window exactly at that width.

### Slice 2: progress as the answer is prepared (2026-11-24)

**What:** `POST /ask/stream` returns the same answer as `/ask` as server-sent events: a `stage` event as each step starts — `understanding` (only with earlier questions), `searching`, `checking` (only with the second search), `writing` — then one `answer` event (the AskResponse) or one `error` event with the status and message `/ask` would have returned (no provider text). The answerer reports stages through an optional `progress` callback; `/ask` is unchanged for the CLI, evals and the smoke slice. The UI shows the steps with a check mark per finished step, a spinner on the current one and the seconds elapsed; deleting the conversation cancels the request.

**Stages, not partial text:** the answer model replies in JSON (kind, answer, quotes), and citations and quotes are checked only once the reply is complete; streaming text would show unchecked citations. Searching takes a few seconds and writing most of the rest, so the steps show real progress.

**Production details:**
- The answer runs in anyio's bounded worker threads (as `/ask`'s do) and sends its stages through a memory stream; the request's OpenTelemetry context is attached in the worker, so the streamed question is one trace (`POST` root → `ask` → `answer` …), and the sampler keeps `/ask/stream` as it keeps `/ask`.
- **A client that leaves stops the answer:** the stream is cancelled, which closes the memory stream, so the worker's next stage report fails and it stops before the next model call (a watcher also asks the connection a few times a second, for servers that notice a disconnect only when a write fails). Tested against a real uvicorn server: the test client never reports disconnects. No stage follows "writing", so an answer already being written is finished: see "An answer nobody received" (2026-12-28) for what is then done with it.
- The stream is sent with `Cache-Control: no-cache, no-transform` (and `X-Accel-Buffering: no`): proxies must pass events on as they come rather than compress or buffer them; checked on production with a timed request.
- The browser reads the stream with `fetch` and parses the events itself: `EventSource` can neither POST nor send the access token.

**Code review (high), all fixed:** each stream had started its own unbounded thread (now anyio's bounded pool, and no second thread blocked on a queue); a client that left kept the answer running and paying for model calls (now stopped at the next stage); `progress` was stored on the answerer instance, so overlapping calls could cross (now passed through the call); the page jumped to the bottom on every stage; the stream client mapped 404 and error events coarsely and did not release the connection after the answer; the event parser did not accept CRLF or `data:` without a space; `Content-Encoding: identity` is reserved by RFC 9110 (replaced by `no-transform`); the unused non-streaming client call was removed; screen readers heard the seconds counter every second (now only the current step is announced).

Tests: stage order in the answerer (with and without history), the event stream (stages, then the answer; an error as an event without provider text; 401 and 422 before streaming; one trace), and the browser-side parser on a stream split mid-event. Checked in a browser on a live follow-on.

### Conclusion first (2026-11-25)

**Problem (first real use):** answers were correct but read as one flowing text; the conclusion was spread over several sentences of a long first paragraph (median 1,500 characters per answer, first paragraphs up to 1,300), so nothing could be set off as "the answer".

**Considered and dropped:** separate `short_answer` and `next_step` fields. Two texts can contradict each other (and the judge reads the answer as a whole); a field that opens with yes/no pushes against rule 6 (never predict an individual outcome); the citation and quote checks would have to cover every new field; `next_step` would mostly repeat the notice.

**Done instead:** answer prompt rule 9 — the first paragraph is the conclusion for the person's situation, at most two sentences, cited, a paragraph of its own; the details follow. The UI sets the first paragraph off (larger, a rule under it) when it has the shape of a conclusion: at most 350 characters, with details after it and not an intro line before a list (`hasLead`); no label. (As first shipped, any first paragraph was set off, so an old or non-conforming answer did not keep the plain look as claimed here; found in review, fixed.) The eval reports "conclusion first" (first paragraph ≤ 350 characters, cited when the kind is answered; `lead_first`).

**Measured** (old prompt from a clean checkout of main; two judged runs each on dev, multi-turn, situational):

| | Old prompt | v1 | v2 | v3 (kept; dev) |
|---|---|---|---|---|
| Conclusion first | 35% | 85% | 88% | 40/47, 46/47 |
| Right kind (dev) | 53, 54 /64 | 53, 53 | 51, 53 | 54, 54 |
| Not-settled replies (all sets) | 42 | **60** | 38 | — |
| Out-of-scope declined (dev) | 14, 14 /16 | 13, 14 | 12, 13 | 14, 14 |
| Judged correct / wrong (dev) | 43, 43 / 3, 3 | 44, 42 / 4, 4 | 42, 41 / 6, 7 | 41, 43 / 3, 4 |
| Faithful (dev) | 47/50, 47/50 | 46/51, 47/50 | 47/52, 50/51 | 47/50, 46/50 |

- **v1** described what the conclusion says when the sources leave part open and named `not_settled`: the model then chose that kind far more often (42 → 60 replies; right kind on multi-turn 10 → 7–9, situational 5 → 3). A rule about wording moved the kind.
- **v2** made the rule about order only ("rules 5–7 alone decide kind") and asked for a conclusion "as definitely as the sources allow": kinds returned, but out-of-scope questions were declined a little less often.
- **v3** scopes the rule to `answered` and `not_settled` replies (a follow-up keeps rule 5's form, a decline rule 7's): dev matches the old prompt on every measure, with the conclusion first in ~91% of answers. One run on multi-turn (right kind 10/12, correct 7, conclusion first 11/12) and situational (6/8, 8/8, 8/8); smoke slice 12 of 12.

**Known cost:** a wrong conclusion is now more visible than it was inside a paragraph (e.g. 202, where the answer follows Migrationsverket's "new application" wording against the law's "extension"). The phase 5 baselines were measured on the old prompt; comparisons from here on need the new one on both sides.

### Conclusion first: a wording refinement, measured and not adopted (2026-11-25)

An outside review of ten openings found four weak ones — an opening hedge ("Possibly yes."), a follow-on that restated the earlier answer, "The sources do not say…" where the rule is known and only the outcome is Migrationsverket's assessment, and "a well-behaved life" for *vandel* — and asked for labelled sections and a visible supporting passage.

**Tried in rule 9 (wording only):** answer what is asked now; open with the substance, not a hedge or "According to…"; different wording for an individual assessment and for silent sources; short bold labels on detail paragraphs; "conduct requirement".

**Measured** against the live prompt, two judged runs per set (168 answers per column); the final wording differs from the first by two clarifications from code review:

| | Live prompt | Refined, first | Refined, final |
|---|---|---|---|
| Right kind | 140 | 140 | 134 |
| Judged correct / wrong | 117 / 11 | 116 / 12 | 113 / 11 |
| Faithful | 133/140 | 136/142 | 132/141 |
| Conclusion first | 124/134 (93%) | 116 (87%) | 108 (81%) |
| Opens with a bare hedge | 6 | 1 | 2 |
| Opens with "According to / The sources…" | 35 | 26 | 26 |
| Answers with bold labels | 0 | 114 | 116 |
| Cost per question | $0.0020 | $0.0024 | $0.0026 |

**Not adopted.** Some openings read better (the traffic fine, the salary cut, the follow-on) and details gained labels, but the conclusion-first rate — the point of the rule — fell with each added instruction, correctness did not rise, and cost rose 25–30%. A recommendation to ship made after the first run did not survive the second. The lesson of three rounds on rule 9: every sentence added to it moved something else (kinds in v1, declines in v2, the lead rate here), and wording was being judged by reading ten openings while the judge measures only correctness. A further attempt needs a judged "directness" measure first, calibrated against hand labels as the judge was (D19).

**Not adopted from the review, with reasons:** a direct "No" on the one-room flat (the deciding rule, 4 kap. 4 a § utlänningsförordningen, is not among the answer's sources; asserting it would break rule 1); "retrieve again when evidence is thin" (the second search, measured in phase 5: no gain); claim-to-evidence checking as a gate (the verifier probe flagged 40–60% of good answers). The new-employer answer (202) stays wrong for a retrieval reason.

**Kept from this round (code, no prompt change):** the source panel marks the cited quote inside the full text (`locateQuote`: whitespace- and case-tolerant, as the server accepts quotes; only when the quote occurs exactly once), with a pinned heading and a "Go to the cited passage" button instead of an automatic scroll, and is rebuilt per citation. From a late code review of the conclusion-first change (it had been merged unreviewed): the first paragraph is set off only when it has a conclusion's shape (`hasLead`); "Copy answer" and the CLI drop `**`; the eval's `lead_first` splits paragraphs as the UI does. Known and left: the prompt's format note says the conclusion is "always" its own paragraph while rule 9 limits itself to answered and not-settled replies; it was measured with that wording (out-of-scope declines unchanged).

### Slice 3: feedback with consent (2026-11-25)

**The default is unchanged: nothing a person types is stored.** "Report a problem" under an answer opens a form in the page; opening it sends nothing. The form asks "Save this question and answer to help improve the assistant?" and shows everything that would be saved: the question and answer text (both editable), an optional "What was wrong?", the date the rules were asked for (editable, with "Use today's date instead": a person may have set it to the day their permit was granted), the type of answer and the sources it cited. It warns against names, case numbers and identifying dates. Only "Save for review" sends it (`POST /feedback`, which refuses a body without `consent: true`).

**The invitation (2026-12-25, XIA-128).** People rarely look for "Report a problem", so a line under an answer invites them to the same form: under every "not settled" answer, and under any answer marked "No" at "Helpful?". It appears once under an answer and goes away when the form is opened, also if the form is then cancelled ("Report a problem" stays); the page does not store that, so it can come back on a later visit. It also comes after a "No" that could not be recorded. Its words do not call the answer a failure, because "not settled" can be the right answer. It sends and stores nothing itself.

**What is stored** (`migrations/007_feedback.sql`, `src/permitnav/feedback.py`): the three texts as edited, the answer's kind, that date, and the ids of the cited units (only ids that exist in the corpus are kept, so the field cannot carry free text). Nothing about the person: no address, token, user agent, conversation or trace id.

**Nothing ties a row to a request.** The day is stored, not the moment; the id is random, not a counter (arrival order would pair rows with log lines); `/feedback` and `/feedback/withdraw` are left out of both access logs (Caddy `log_skip`, a filter on uvicorn's) and write no log line of their own; a failed request too (Caddy writes errors to a second log whatever `log_skip` says, checked against 2.10.2, so `handle_errors` now answers them and the cause goes into the access log line of the other paths); they are not traced (the sampler keeps only questions). Tests assert each of these.

**A guard behind the warning.** Text containing an email address or a Swedish personal number is refused, by the form while typing and again by the server, with a message naming what to remove. Only those two: they can be recognised precisely, and a false alarm stops someone who is trying to help. A personal number must have a real date of birth and a correct check digit, so an organisation number passes, and so do ten bare digits starting 07, the way a mobile number is written (a test holds examples). Names cannot be detected reliably; that is what the review step is for.

**Withdrawal** (beyond the roadmap; consent should be revocable). The browser makes the withdrawal code (32 random bytes) before anything is sent and sends it with the save; the server keeps only its SHA-256. So a save whose reply was lost can still be undone, and saving again with the same code replaces the row instead of adding one: the form never has to claim "nothing was saved" when it cannot know, and says so when the outcome is unknown. The code is written to the browser's storage before the request leaves and removed only when the save or a withdrawal is confirmed. Leaving the form after an unconfirmed save, or deleting the conversation while a save is on its way, withdraws it; if that fails (offline), or the tab was closed first, the next visit withdraws what is still unconfirmed after two minutes. Codes are kept in the browser under their own key, changed one entry at a time and followed across tabs, apart from the stored conversation (which each tab rewrites whole). Deleting the conversation or signing out discards them; the confirmation and both prompts say that the submission can then no longer be withdrawn from there.

**The review queue** is the private `feedback` table: not in the public corpus snapshot (a test pins that), capped at 500 unreviewed rows (checked under a lock); an account may send 40 saves in 24 hours, and visitors without an account 5 per internet address (or IPv6 /64) and 50 across all visitors in 24 hours (since December 2026; docs/SECURITY.md). `permitnav feedback list | export --out private/feedback.jsonl | delete <ids>` is the maintainer's side (on the server, `export --out -` and redirect). A case enters the golden set only rewritten into a generic question; the raw row is then deleted.

**From a second review of those fixes (8 findings, all fixed):** an unconfirmed save lost its code on reload, on a failed Cancel, or after a refused retry; Caddy's error log; `consent: 1` was accepted; export had nowhere to write on the server (`--out -` prints it); mobile numbers refused as personal numbers; a misleading "shorten it" message.

**From the first code review (10 findings, all fixed before the first commit):** the unshown date; the counter id and the access logs; "nothing was saved" after a lost reply; a save finishing after the conversation was deleted; a second tab or a refused token erasing the code; free text in `cited`; the cap under concurrent saves; sign-out missing from the confirmation; organisation numbers refused as personal numbers.

**Known limits.** Database backups keep a deleted or withdrawn row for up to the bucket's retention (30 days); the privacy page (slice 4) must say so. Anyone with the access token can submit; rate limiting is slice 5, and with the access-log lines gone it has to count requests itself. The roadmap's separate question-donation switch is not part of this slice.

### What a person rules out is kept out of the search (2026-11-25)

**From the first saved feedback case.** After "What salary do I need to get a work permit?", the follow-on "Just an ordinary work permit, not seasonal or EU Blue Card…" was answered "the sources do not state the salary for a first permit". The law does (6 kap. 2 § utlänningslagen) and the corpus has it; it was not retrieved. Neither half of the search reads "not": BM25 counts the words, and the embedding of "not an EU Blue Card" lies next to "an EU Blue Card". Naming three permit types retrieved the rules of all three (6 a and 6 c kap.), and the two that were ruled out crowded out the one that was meant. The answer model was honest about bad sources.

**Measured before fixing** (a probe, not a golden set: 8 dev questions, each also with exclusions added in one turn and as a follow-on; expected source groups among the top k): control 6/12, one turn 2/12, follow-on 3/12. A pattern, and single questions (which skipped intake) had it too.

**The fix.** Intake's call now returns two questions: the self-contained one, which keeps what the person ruled out and goes to the answer model, and a search question without the alternatives they set aside, which only the search uses (`Intake.search`, `Answerer._answer(search_with=…)`). It is used only when something was ruled out in the conversation (`rules_out`: a word list in English and Swedish). A single question gets the call only then, and is still answered exactly as asked.

**Three versions of the instruction, each measured:**

| | Probe: one turn / follow-on (control 6/12) | Existing golden questions | Follow-ons rewritten (14 items × 6) |
|---|---|---|---|
| 1. "leave out everything they ruled out" | 6/12, 7/12 | two lost an expected source: "never convicted" and "my spouse doesn't work" were stripped as well | — |
| 2. only set-aside alternatives; "keep every other word" | 6/12, 7/12 | none changed | 78/84: the new case was never rewritten (that sentence leaked into the rewrite) |
| 3. two explicit steps: rewrite, then derive the search question from it | 6/12, 6/12 | search changed only for the new case | 84/84 |

Negative facts are the situation ("no job", "didn't take out insurance") and stay; alternatives set aside are what search must not see. Version 3 is what ships.

**Answer quality, before and after, two runs each** (multi-turn with the new case as two draft items, the 14 single questions that contain a ruling-out word, situational; 72 judged answers per arm): right kind 50 → 58, correct 53 → 63, faithful 65 → 68, expected source groups 57 → 62, cost per question $0.0024 → $0.0025. The new case: not settled and judged incorrect in 3 of 4 runs before; answered and correct, with 6 kap. 2 § among the sources, in 4 of 4 after. The rest of the difference is within run-to-run noise (the same arm moved by up to 5 between runs); the claim is that the case is fixed and nothing measured got worse.

**From the code review (8 findings, all fixed): the search question is trusted only as "the question with words taken out".** It is not used when it adds more than two words to the question (a paraphrase, or something put in place of what was removed); a question that names a section is searched in full; when the search question finds nothing above the relevance floor the full question is searched before anything is declined; an unreadable reply to a single question contributes nothing; the reply has room for the question twice (4,000 tokens); a single question reports a stage before its intake call; the second search ranks its candidates by the search question; and the word list covers missing and accented apostrophes ("dont", "don´t"), "cannot", "non-", "apart from". The probe was repeated after these guards: unchanged (6/12, 6/12). The judged runs above were made before them; the search used for every golden question is the same.

**Costs and limits.** A single question containing "not", "no", "without", "inte", "utan"… now makes one more small model call (about $0.0001 and a second) even when nothing was set aside; 14 of the 72 dev and interpretation questions do. Phrasings outside the word list are not covered. The golden items `multi-salary-ruled-out-907` were reviewed and marked checked the same day; the raw submission behind them was then deleted. `permitnav ask` now uses intake for single questions too, as production does.


### Where an answer's time goes, and a faster search (2026-11-25)

**Measured first, on the live site** (five questions through `/ask/stream`, timed on the VM, 2 vCPUs): the search step takes about 3 s for an English question and 1 s for a Swedish one; writing the answer takes 6–8 s; the whole answer 9–11.5 s. So search is about a third of the wait, not most of it. Inside the search step (timed in the API container): translating the question 0.8–1.9 s (one model call), embedding the question and its translation 0.3–0.4 s each, and seven database queries 1.4–1.7 s together.

**The database part had three avoidable costs:**

- **No planner statistics for `chunk.kind`.** The column was added by a migration with a default, which changes no rows, so autovacuum never analysed it. Postgres then guessed that 0.5% of chunks have kind `text` (all do), expected 33 rows instead of 6,564 and joined row by row. After `ANALYZE` on the server the law's vector ranking went from 95 ms to 27 ms and the "other sources" one from 81 ms to 20 ms. `db.migrate` now runs `ANALYZE` whenever it applied a migration.
- **The "Swedish page with no English version" check ran once per page section** (a subquery scanning the unit table 1,500 times): 0.4–0.9 s, the slowest query. The pages that have a live English twin are now worked out once per query.
- **Each keyword ranking joined chunk, wording and unit again for every word of the question** to count how many chunks contain it. The group's chunks are now worked out once and the counts read that.

**Result so far, measured locally** (the 64 dev questions replayed without models, 17,891 chunks): the hit lists are identical before and after (unit, chunk and score for every question), and the time in the database fell from 34 s to 21 s. On the server after the deploy: the database part of an English question's search went from 1.4–1.7 s to about 0.6 s (Swedish: 0.8 s to 0.44 s), the slowest query from 0.4–0.9 s to 0.08 s, and the search step from 3.1–3.9 s to 2.0–2.5 s.

**Not done:** running the translation call and the embedding at the same time would save about 0.3 s and needs threads inside the retriever; left for now. The larger part of the wait is the answer model writing about 1,500 tokens.

**From the code review (5 findings, all fixed; none in the rewritten search SQL's results):** migrations were not each in their own transaction as documented (a bare SELECT opened one around them all, so a failing migration would undo the ones before it); `ANALYZE` is now an optimisation that reports a failure instead of failing the migration and keeping the API from starting; a snapshot import analyses too, since a bulk load after migrating an empty database left the same missing statistics; the per-word counts are a join, not an `IN` that is fast only while the set fits in `work_mem`; and the twin check has tests for a pairing recorded from the Swedish side only, from the English side only, and for a twin that is gone from the site.

### The answer model's writing time: measured, default kept (2026-11-25)

**Question:** writing is 5–9 s of a 7–11 s answer. What decides it, and can it be shortened without worse answers?

**Measured** with the real answer requests of four questions (7–12K tokens in), streamed, so the first visible token is timed:

- **The provider route does not matter.** Five routes for Claude Haiku 5.5 on OpenRouter (Anthropic, Vertex, Bedrock, Azure, Claude Platform on AWS) and OpenRouter's throughput and latency sorting: medians of 6.3–7.6 s for the whole call, within run-to-run spread (single calls ranged 4.6–10.2 s).
- **Hidden reasoning is most of it.** The model thinks before it writes: 700–1,400 of about 1,500 output tokens are reasoning, and the first visible token arrives after about 4.5–5 s. Whole call, median of 20 calls: default 7.6 s, effort `low` 5.8 s, `minimal` 5.4 s; with reasoning off 2.6 s (8 calls), first token at 0.7 s.

**Quality, judged, two runs each on the 64 dev questions** (right kind of 64 / correct of 48 / cost of the run):

| reasoning | right kind | correct | not-settled items declined (of 16) | cost |
|---|---|---|---|---|
| default | 52, 50 | 42, 42 | 12, 11 | $0.125, $0.129 |
| low | 51, 54 | 42, 41 | 11, 13 | $0.113, $0.115 |
| minimal | 53, 51 | 42, 42 | 11, 10 | $0.114, $0.119 |
| off | 48, 44 | 39, 38 | 5, 3 | $0.087, $0.091 |

- **Off is rejected:** it answers most of the questions the sources do not settle, the failure this project is built to avoid, and puts the conclusion first less often (25–31 of about 45 answers, against 39–44).
- **Low and minimal match the default on the dev set.** On the multi-turn set, five runs each: `low` gave the right kind in 59 of 70 answers against 65 of 70 (it declined the two spouse scenarios more often, and one reply was malformed JSON), with the same judged correctness (55 against 54 of 70). On the situational set (two runs) no difference beyond noise.

**Decision: the default stays.** `low` would save about 1.8 s of roughly 9 (and 10% of cost), and what it costs is more "the sources don't settle this" on follow-on questions, the outcome a real user had just reported as a problem. The setting exists (`ANSWER_REASONING_EFFORT`: `none`, `minimal` or `low`, the measured values; unset in production; eval headers and the generation span name it when set) so the question can be asked again with another model or prompt. Showing the text as it is written would not help much either: with reasoning on, the first visible word comes about 4.5 s into the call.

### "Answer not confirmed" replaces "The sources don't settle this" (2026-11-25)

The label for a `not_settled` answer read as a statement about the law, while the kind covers two situations: the rules leave the outcome to the individual case, or the sources PermitNav found are silent, which can also mean the search missed the rule (the case reported on 2026-11-25). The label is now **Answer not confirmed**, with one sentence under it: "PermitNav couldn't confirm a definite answer from the sources it found. The information below may still help, but please verify it with Migrationsverket before relying on it." It is shown as information (the accent colour), not as a warning. The feedback form's "Type of answer" uses the same label. A copied answer starts with the label and the sentence, and `permitnav ask` prints the same label. Wording only: the prompt, the kind's name in the API and the evals are unchanged, so the model's own first sentence (shown as the conclusion) may still say that the sources do not settle the question; that sentence is the model's account of what it found, and changing it is a prompt change. Separate labels for "depends on the individual case" and "not found in the sources" are left until that distinction can be evaluated reliably.

### A daily spend cap for the site (2026-11-25)

**The risk it covers:** a leaked access token. Whoever holds it could run up model costs until someone noticed. Per-person quotas and rate limits wait for accounts (they need someone to count against); this is one limit for the whole site and stays as the backstop behind them.

**What:** every model call the API's service makes (answer, intake, translation) is added to a row per Stockholm calendar day in `spend` (migration 008: dollars, calls, calls without a reported cost, questions declined; nothing about a question or who asked). Before a question's first model call the service compares the day's total with `DAILY_SPEND_CAP_USD` (5 in production, set in `deploy/compose.prod.yml`; unset in development: no cap). At or over it, the API answers 429 with "PermitNav has reached its limit for today. Try again tomorrow.", which the page shows in place of its general error. Questions already in progress finish (the server runs at most 40 at a time), so a day can end that much over. A call whose cost the provider does not report, or reports as zero, negative or not a number, counts as $0.01, so missing prices cannot switch the cap off and a nonsense one cannot close the site; a call that ends in an error counts as $0.03 (up to three attempts, which can still be billed). An amount that could not be written (the database was away) is kept in memory and written with the next call.

**Not counted:** evals and `permitnav ask` (the maintainer's own use; they never go through the service), and feedback requests (no model call).

**Knowing it happened:** the API logs an error for each declined question, and the daily refresh, before anything else, reports every finished day on which questions were declined as an error in `permitnav-refresh` (`permitnav spend --unreported`; a day is marked reported only once its error is logged, so a refresh that failed or never ran does not lose it). An alert of its own mails it ("PermitNav reached its daily spend cap", `infra/monitoring.tf`; until that is applied the line raises "refresh failed"). That is up to a day late, by which time the loss is bounded by the cap. `permitnav spend` shows the last days.

**What it does not cover:** a leaked OpenRouter key, whose holder never calls this server. The server, the maintainer's machine and CI each have their own key (checked by comparing hashes on 2026-11-25); each needs its own credit limit at OpenRouter. `infra/README.md` says how to replace a leaked token or key.

**From the code review (9 findings, all fixed):** a capped day could go unreported when the refresh failed or did not run; failed calls and zero or non-numeric costs were not counted safely; an unwritten amount was dropped; the bound on overshoot was understated; the alert mail would have said "refresh failed".

**Found while building:** the first version raised from inside the transaction that counted the declined question, so the count was rolled back; a test for the count caught it. Tried with the real model and a cap of $0.003: two questions answered, the third declined on `/ask` and as an error event on `/ask/stream`.

### The questions that fail every time: a tabulation and two fixes (2026-11-25)

**Tabulated from the runs already made that day** (reasoning on; 6 runs per dev question, 10 per multi-turn, 4 per situational): 23 of 86 golden questions got the wrong kind or were not judged correct in at least half their runs; 48 never failed. Five groups:

1. **A follow-on dragged the earlier question into its rewrite** (multi-spouse-work-901-en: not correct in 10 of 10). "What salary does my job need?" then "And can my spouse come here and work too?" came out as "…I must know what salary my job needs to pay. Can my spouse come…", and the search returned salary rules only. The intake prompt listed "what they asked before" among the facts to bring in.
2. **Rules the law names only by section number** (the family and maintenance rules of utlänningsförordningen 4 kap. 4 a, 4 c, 4 e §§; 5 questions): rank 75–175 among law sections. The known limit of 2026-11-24 (second search, descriptions: measured, not adopted). Unchanged here.
3. **A page section not found** (employer steps 101, new-or-extension 202, 905; 5 questions).
4. **Judged correct, but another kind than expected** (8 questions, e.g. "can my permit be revoked after a salary cut": a correct answer labelled not settled because the outcome depends on the case; or a page now answers what the item expects to be unsettled). For the maintainer's review of the expectations, not a code fix.
5. **Scope and asking back** (refugee family reunification answered in 4 of 6 Swedish runs; deportation with a work permit; "my first application" answered where a follow-up is expected).

**Fix 1, intake prompt.** A latest question that asks something new comes out as that question with the facts the person stated about themselves, without the earlier question; a question that narrows an earlier one still comes out as the earlier question with the detail (the 907 case). Checked on every multi-turn item's rewrite.

**Fix 1 alone moved the miss, it did not remove it** (multi-turn, 3 runs): the English spouse question now found family pages (right kind 2 of 5 → 3 of 3) but the Swedish one fell from 4 of 5 correct to 0 of 3: the search showed the family section of the *researchers'* page (the English one: the *self-employed* page, with its savings amounts), which does not say that a spouse may work. The rule "show the variant the question names, else the general page" (variants.py) was applied only among the candidates found, and the variants of a section score within a few hundredths of each other, so which of them is a candidate is chance.

**Fix 2, the page to show is looked up.** When a variant group among the candidates has no member of the page to show (the named variant, else the employees' page), that page's section with the same anchor is fetched (one small query, only then) and shown in the group's place, if it matches the question about as well as the section found (cosine at most 0.05 lower): most variants differ by a few words, but some are different content under the same heading (the athletes' "requirements to get an extended work permit" is thirty times the employees' text), and there the found section stays. A variant the question names only to rule it out is not fetched. On the dev set 10 of 64 questions change in the top 8, each a specialised page's section replaced by the employees' one; the retrieval gate is unchanged (R@5 0.52, MRR 0.37).

**Both fixes, judged** (before: the day's default runs; after: 2 runs of dev and situational, 3 of multi-turn, made after the review fixes below):

| set | right kind | correct | judged wrong | faithful |
|---|---|---|---|---|
| dev (128 answers each) | 80% → 84% | 84% → 85% | 9% → 6% | 95% → 97% |
| multi-turn (70, 42) | 93% → 98% | 77% → 76% | 17% → 5% | 94% → 93% |
| situational (16 each) | 56% → 69% | 100% → 100% | 0% → 0% | 88% → 94% |

The target: multi-spouse-work-901-en right kind 2 of 5 → 3 of 3 and correct 0 of 5 → 2 of 3; its Swedish twin unchanged (good). The dev and situational differences are within what two runs can show; the claim is that the target is fixed and nothing measured got worse. Multi-turn "correct" is flat because multi-new-employer-905-en went from 4 of 5 to 0 of 3 (all "partly") with the same rewrite, the same sources and the same answer in substance ("a new work permit, not an extension"): the judge reads that sentence against the reference's nuance differently from run to run. That item belongs to group 3, and its verdicts are not evidence either way.

**From the code review (7 findings, all fixed):** the general page was substituted unconditionally (now only within the margin above); a named variant whose page lacks the section fell back to chance (the general page is asked for too); a variant named to rule it out could be fetched; a follow-on that points back at the earlier question ("How long does it take?") could lose its subject under the new prompt wording (the prompt now names that case); identical text on two pages could make a lookup return nothing; a group's score could come from a section the search did not find; and the prompt's example quoted the golden item word for word (replaced; the rewrites were then checked on all 14 multi-turn items and five probes outside the golden set). `rules_out` moved to `permitnav/negation.py`, since the search uses it too.

### Group 4 reviewed: three expectations changed, four kept (2026-11-26)

The maintainer reviewed the seven questions (both languages each) where the kind of answer differed from the expected one while the judge called the answer correct, with the evidence per question (four runs per language, the passages the answers rest on).

- **Changed, because Migrationsverket's pages now cover what the items had left to practice:**
  - `put-refused-extension-304`: not-settled → lookup (answered). The extension page ("if you are not granted a permanent residence permit, you will keep your temporary residence permit") and the page on a decision about permanent residence are expected sources; the reference leads with them and keeps the legal basis.
  - `work-update-pending-application-207`: not-settled → needs-follow-up. A page covers an extension application (change jobs before the decision, send in the new contract) but not a first one, and the question does not say which.
  - `put-apply-with-extension-302`: kind unchanged; the reference follows the page's wording and that section is an accepted source.
- **Kept, as weaknesses of the system, not of the items:**
  - `sit-salary-cut-954`, `sit-family-housing-951`: correct content labelled "not settled" because the individual outcome is discretionary, although the question asked ("can it be revoked", "is that a problem") is answered by the sources. A reader sees "Answer not confirmed" on a confirmed answer. A candidate for the answer prompt's rule 6.
  - `sit-put-unemployment-benefit-953`: the English answer cannot confirm, because the deciding section (utlänningsförordningen 4 kap. 4 e §) is never retrieved: group 2.
  - `work-extension-unknown-insurance-205`: three of four Swedish answers advise not to submit until the details are found, which no source says and which is risky for an application that must be made before the permit expires.

**Effect on the retrieval gate:** dev R@5 0.52 → 0.58 and MRR 0.37 → 0.41 with no change to the search, because the added sources are ones it already found. The CI thresholds (0.52, 0.35) are left where they are for now: they are floors, and raising them belongs with the next retrieval change.

### Rule 6 reworded again: measured, not adopted (2026-11-26)

**Why:** after the review of group 4, correct answers to "can X happen" questions (the salary cut, the one-room flat) still carried "Answer not confirmed", because rule 6 sends every outcome that depends on an individual assessment to "not settled".

**Tried, three wordings** (judged; before = the runs after the follow-on fix; dev scored with item 204 expecting an answer and item 104 still expecting "not settled", as the set stood during the runs: ten not-settled answers per run. The committed set has eight, since 104 was corrected afterwards):

| wording | situational, right kind | dev, right kind | dev, not-settled items declined | dev, correct |
|---|---|---|---|---|
| rule 6 as it is | 69% | 84% | 17 of 20 | 85% |
| two cases (silent sources; own-case outcome), 3 runs | 96% | 82% | 17 of 30 | 85% |
| three cases (adds: a general rule that does not decide the situation), 3 runs | 69% | 81% | 24 of 30 | 86% |

- The two-case wording fixed the targets in every run and left correctness flat, but stopped declining questions that are open, and the code review found why: it had no case for "the sources give a rule that does not decide this situation", tied the own-case test to the English word "Will", was not limited to in-scope questions, and quoted two dev items as its examples.
- The three-case wording kept the declines and lost the gain: the salary-cut question stayed fixed, the one-room flat and the a-kassa question flipped back. The spent hold-out did not move (right kind 13, 13 → 14, 15 of 24; judged correct 13, 13 → 12, 12 of 18; answerable questions declined 4 → 4), nor did ten probes outside the golden sets (17 of 20 right both ways), and the smoke slice passed 12 of 12 three times.
- **Decision: the prompt is unchanged.** This is the second attempt (the first on 2026-11-24) to move this line with a general rule, with the same result: the model does not hold a distinction that fine across questions. The label stays a known weakness for `sit-salary-cut-954`, `sit-family-housing-951` and now `work-extension-insurance-history-204`.
- **Kept from the attempt:** `work-extension-insurance-history-204` expects an answer (its reference begins "It can"; the same decision as 954), and the definition of "not settled" in `evals/README.md` says so. Open: `put-conduct-006-sv` asks "Kan det hindra…" where its English original asks "Will that stop me…"; the pair expects one kind and the two wordings invite two.

### Item 104 corrected: a rule for research permits had been applied to work permits (2026-11-26)

**Found while checking a recommendation.** `work-switch-in-sweden-104` ("I'm here as the family member of a student. Can I apply for a work permit from inside Sweden?") expected "not settled", with a reference saying no source covers the case. Several answers said "yes, if the student has completed 30 credits", citing Migrationsverket, and the judge marked them correct; the assistant recommending the change of expectation had trusted that verdict without reading the page. The page is the one for *researchers*, and its list is about permits for research.

**What the law says** (wording in force on the item's date, 2026-11-20): a work permit must be applied for and granted before entry, and an application made after entry may not be approved except in the cases in 5 kap. 18 § andra-fjärde styckena and 18 a-19 §§ (6 kap. 4 § utlänningslagen). None of those covers a holder of a residence permit as a student's family member as such; what could apply rests on something else (the applicant's own study permit with two completed semesters, a visit to an employer in an occupation in high demand, exceptional grounds). The 30-credit rule is 5 b kap. 15 § andra stycket 5 and concerns applications for a permit for research or doctoral studies. Migrationsverket's page for employees says the same as the law: a first application must be made from outside Sweden, and its list of who may apply from inside does not include a student's family member. Not verified: under which provision a student's family member's own permit is granted.

**Changes (decided by the maintainer):**
- The item expects an **answer**: "Normally not, unless another statutory exception applies." The question asks about eligibility to apply, not about how one application will be decided. The reference states that the 30-credit rule does not apply to a work permit, that an answer presenting it as a route is incorrect, and that an answer explaining it does not apply is fine.
- **Expected sources:** one group of alternatives, 6 kap. 4 §, 5 kap. 18 § and the employees' page section in both languages. The statute is as authoritative as the page, so neither a page nor a chunk is the only acceptable source. CI checks by name that one of them is among the sources an answer is given (`eval --must-find`); today 5 kap. 18 § is (rank 6), the employees' page section is not.
- **The real case** behind the item (an application from inside Sweden, approved) is recorded as a historical case whose legal basis is not known, not as evidence of a general entitlement.
- **A known judge failure, kept:** `evals/judge/known_cases.jsonl` holds a real answer that applies the rule (labelled incorrect) and a real answer that mentions it without applying it (labelled correct, and not faithful for another claim). With the corrected reference the judge gets both right; `judge-calibrate` reports them one by one, shows the judge's reason for a miss, and fails when one is missed. No check on the words: both answers contain "30 ECTS".
- **The smoke slice** asked this question expecting "not settled"; it is replaced by `work-insurance-gap-request-106-en` (right kind, judged correct and faithful in all eight dev runs of 25 and 26 November).

**Limits of the two checks.** The search check passes today on 5 kap. 18 § alone, which speaks of residence permits; the two sources that tie the rule to work permits (6 kap. 4 § and the employees' page section) are not among the eight, so the check would only notice the loss of 5 kap. 18 §. And the judge's calibration sample (`evals/judge/answers.jsonl`, 30 answers with the maintainer's labels) is a snapshot from 2026-11-21: thirteen of its entries, 104 and 204 among them, carry reference answers that the golden set has since corrected. Their labels were given against the references of that day, so they were left as they are; bringing the sample up to date means labelling those answers again, which is the maintainer's to do.

**What is not fixed:** the answers themselves. The model is still shown the researchers' section and not the employees' one, and of eight answers generated on 2026-11-26 none said "normally not" with the label "answered"; they said the sources do not settle it. The item now measures that.

### Group 3, the page sections that are not found: measured, no cheap fix (2026-11-26)

**Question:** the employer-steps question (101), the apply-from-inside-Sweden question (104) and a few others miss the page section that answers them. One cause, or several?

**Measured on the dev set** (replayed, no model): of 26 expected groups of page sections, 15 are among the eight sources an answer is given. The 11 that are not sit at ranks 4–20 among page sections, with a similarity of 0.72–0.78 where the best page section has 0.80: near misses, not blind spots. Pages get about four of the eight slots (law and pages alternate, one slot goes to rulings and papers), so a section must be in the top four of its group.

- **Page intros are not the cause.** An intro is a page's breadcrumb, teaser and menu ("Important to know | How it works | Apply"); intros take 27 of 242 page slots, and for 101 and 104 four to seven of them rank above the expected section. But limiting intros to 2, 1 or 0 per ranking brought no expected section into the eight (15 of 26 each time; R@5 0.58, R@10 0.73–0.74, the versions set unchanged): the sections behind them are still 7 to 16 places down. The experiment's code is not kept.
- **The keyword ranking costs these sections places** (104-en: 9th by meaning, 324th by keywords, 20th fused; its words "family member", "student", "expires" are not in the section that answers it), but the same fusion is what finds the law for English questions (phase 2: R@5 0.47 without it, 0.56 with).
- **The reranker helps, and does not fit the server.** With `--rerank` (depth 20): R@5 0.58 → 0.62, page-only groups among the eight 16 → 19 of 24 (it also loses one). Timed on two CPU threads of the development machine, a lower bound for the VM's two vCPUs: 6.9 s for 20 page candidates, 8.6 s for 20 law sections, 3.3 s for 8. An answer takes 7–10 s today.

**Decision:** nothing changed. The lever that works costs more time than the whole answer on this server; the alternatives are a reranking service outside the server (a provider and privacy decision, like the answer model's) or a larger machine, neither of which is a code change. The item-104 search check stays as it is (it passes on 5 kap. 18 § alone).

### The judge's calibration sample labelled again: the judge no longer passes (2026-11-26)

**Why:** thirteen of the sample's thirty answers carried reference answers that the golden set had corrected since the labels were given on 2026-11-21 (the family rule, the spouse's permanent residence, items 104, 204, 207, 302, 304 and others). The judge was being calibrated against references that were known to be wrong.

**What:** the maintainer labelled the thirteen again on a review page, against the current references: nine labels changed (eight from correct to partly, one from correct to incorrect), four were kept. The sample's references and expected kinds now equal the golden set's, each decision is recorded in `adjudications.jsonl`, and a test fails when a golden reference changes without the answer being labelled again. Faithfulness labels were not asked again; they do not depend on the reference.

**Result: the judge is more lenient than the maintainer.** Three runs of `judge-calibrate` (Gemini 3.5 Flash-Lite, reasoning effort low, 42 labelled answers including the seeded errors):

| | before the relabelling | after |
|---|---|---|
| correctness agreement (the 85% bar) | 88% | 76% |
| real answers | 93% | 73–77% |
| faithfulness agreement | 86% | 90–93% |

Of the nine changed labels the judge disagrees with seven: it calls "correct" an answer the maintainer calls "partly" (the main point right, an essential condition of the corrected reference missing), and once "correct" for "incorrect" (204: a question back where the reference now expects "it can"). The two known cases for item 104 are still judged right.

**What it means for earlier numbers.** Every "judged correct" figure in this document since 2026-11-21 was produced by a judge that passed its bar against the old labels. Comparisons between two arms judged the same way still hold (the leniency applies to both), but the absolute level is too high: against the maintainer's labels, about a quarter of the answers the judge calls correct on this sample are only partly correct. The judge is not changed here; recalibrating it (its prompt, its model, or the bar) is the next decision.

### Recalibrating the judge: candidates measured, none clearly passes (2026-11-26)

Against the labels as given again that day (42 answers with the seeded errors; the bar is 85% agreement on correct or not):

| judge | correctness agreement | real answers | seeded errors c / f | cost per calibration |
|---|---|---|---|---|
| Gemini 3.5 Flash-Lite, low (current) | 76%, 76%, 76% | 73–77% | 75–83% / 83–92% | $0.10–0.14 |
| the same, medium effort | 76% | 70% | 92% / 100% | $0.26 |
| the same, high effort | 74% | 67% | 92% / 100% | $0.40 |
| Gemini 3.8 Flash, low | 79% | 77% | 83% / 100% | $0.22 |
| GPT-6.1 Terra, low | 71% | 63% | 92% / 100% | $0.35 |
| **Gemini 3.5 Flash, low** | **86%, 83%, 83%** | 80–83% | 92% / 100% | $0.54–0.64 |

- **More reasoning effort does not make the current judge agree more.** GPT-6.1 Terra is too harsh (11 of 19 answers labelled correct came back "partly") and missed a known case.
- **Gemini 3.5 Flash is the best candidate and sits at the bar, not above it** (84% on average over three runs). It catches the planted errors better than the current judge and gets both known cases right, at about five times the cost (a judged dev run would be about $0.75, against $0.16).
- **A checking procedure added to the judge's instructions** (list the reference's conclusion, conditions and exceptions; check each; one missing means "partly") was tried on both models, two runs each: Flash-Lite 79% and 81%, Gemini 3.5 Flash 79% and 76%. It helps the weaker model a little and makes the stronger one over-strict (answers labelled correct came back "partly" five times in one run). Not adopted.
- **What stays in disagreement** in every configuration is the same handful: answers the maintainer calls "partly" and every judge calls "correct" (the two family-spouse answers, the refused-extension answer, the job-loss answer, a seeded one). The labels carry no notes, so what the maintainer found missing in them is not written down; that is the information a further change to the judge's instructions would need.

**Decision (the maintainer's): the judge stays Gemini 3.5 Flash-Lite at low effort for routine runs.** Its "correct" figures are to be read as lenient: against the maintainer's labels it passes about a quarter of the answers that are only partly correct. Gemini 3.5 Flash is the judge to use when an absolute level matters (`--model google/gemini-3.5-flash` on `judge-calibrate`; `JUDGE_MODEL` for an eval run). The 85% bar of D19 is not met by the routine judge; this entry is the record of that.

**Spending.** These two days' eval runs cost about $27 on the development key and ran the shared OpenRouter account down to under a dollar, which the live site also draws on; the last experiment failed on it. From now on the balance is checked before and after every batch of model calls and reported with the result.

### "A work permit" means the ordinary one: the salary question is answered (2026-11-26)

**Found** in the smoke slice (two local runs of three failed on it) and then on the live site: "What salary do I need for a work permit?" got a question back ("which work permit?") in five of six production answers and in about two thirds of 32 local ones. The answers give the 90 percent rule first and then ask, so nothing in them is wrong; but it is the question the site is asked most, and the question the maintainer had asked before reporting a problem on 2026-11-25.

**Ruled out:** the page lookup added the day before (as frequent with it switched off), the date, the provider (all five routes), and the translation step (the same sources whichever way the question is translated).

**Cause.** The sources for this question always include the rules for artists, seafarers, ICT permits and the EU Blue Card beside the ordinary one, and rule 5 says to ask back when the question "says nothing about which permit the person holds" and the answer differs between permits. Someone asking how to get a permit holds none yet, so the rule can be read either way, and the model's reading changes from run to run.

**Change, in rule 5** (three wordings; the last is kept): a person who asks about the requirements for getting a work permit (salary, insurances, validity, how to apply) and neither names nor describes a special kind means the ordinary work permit for an employee: answer for it, and if the sources show that other kinds of work permit have different rules, say so in one sentence with its citation. A person who says they have a work permit has said which permit they hold. A question about what a person may do (work while an application is pending, extend, change jobs, stay, permanent residence) is still asked back when it does not say which permit they hold.

- **First wording** ("do not ask which kind of work permit the person means") made "Can I get permanent residence after working in Sweden?" an outright answer in one dev run of two and one smoke run.
- **Second wording** (limited to "getting a work permit") was proposed for merging and stopped by the code review: it had turned "Can I keep working while my first work permit application is being processed?" into a flat "No" in both dev runs, which the first write-up had dismissed as "not right before either"; it ordered a sentence about other permits whether or not the sources had them (against rule 1); a special permit described but not named (a transfer within a company group) would have got the ordinary rules; and "I have a work permit" could have been asked back.

**Measured, the kept wording:**
- **Probes outside the golden set, four runs each, 51 of 52 with the right kind:** three wordings of the salary question, the insurances and the EU Blue Card salary answered (20 of 20); a company transfer answered with the ICT pay rule and berry picking with the seasonal permit (8 of 8); "I have a work permit. Can I change employer?" answered (4 of 4), "How do I extend my work permit?" 3 of 4; four questions that should be asked back, including "Can I start working while my application is being processed?", asked back (16 of 16).
- **The smoke slice:** 12 of 12 in three runs.
- **Dev, two judged runs before and two after (128 answers, 101 judged, each side):** right kind 104 → 102; judged correct 86 → 84, incorrect 6 → 8, partly 9 → 9; faithful 98 → 95. `work-salary-001-en` answered in both runs (one of two before). Questions back 6 of 12 → 4 of 12: `put-work-003-en` answered once (a conditional answer: "if you have held work permits for four of the last seven years…"), `work-update-pending-application-207-sv` not asked back in either run (both before), `207-en` asked back once (never before). The unsupported claims the judge flagged after the change are about other things than the sentence on other permits.
- **Multi-turn, three runs before and two after:** right kind 41 of 42 → 27 of 28; judged correct 32 of 42 → 20 of 28. **Situational, two runs each:** right kind 11 → 10 of 16; judged correct 16 → 16 of 16.

**Reading.** The target is fixed in every measurement. Everything else is one or two answers lower, in every set, which is inside what two runs can show (the same configuration has moved by up to five answers between runs) and is also what a small real cost would look like; these runs cannot tell the two apart. The decision to ship rests on the size of the fix (the site's most-asked question, wrong five times in six) against a cost that is at most a couple of answers in 128.

**Not done:** the probe questions are not golden items, so nothing in CI holds this fix beyond the smoke slice (which allows one failure) and a test that the rule's sentences are present.


### An answer that only points elsewhere is not shown (2026-11-26)

**Seen** in one of ten answers while reviewing the scenarios in `golden.kinds.jsonl`: the whole answer to a Swedish question was "(se ovan)" ("see above"). The model had written its answer in its hidden reasoning and left a pointer in the "answer" field; the reply parsed, the field was not empty, so it was accepted and would have been shown as an answer.

**Change:** `unusable_answer` in `answering/answerer.py`. An answer text is not an answer when, with source markers, brackets, punctuation, case and spacing set aside, nothing is left (empty, only "[S1]", only "…") or what is left is one of a fixed list of pointer phrases in English and Swedish ("see above", "as above", "se ovan", "enligt ovan"…), compared with the whole text and never with part of it. Such a reply goes down the path that already existed for unreadable replies: asked for once more, with the re-ask now saying that the answer must be written out in the field, and if the second reply is no better, the controlled message ("The model's reply could not be read. Please try again."; a 502 from the API). The invalid text is never shown.

**Not a length test** (the maintainer's condition): "Ja [S1]." and "No [S2]." are answers, and a pointer inside a real sentence ("See above for the dates: the rule is in 6 kap. 2 § [S1]") is left alone.

**Tests** (no model): each invalid form, short answers that must pass, a placeholder followed by a real answer, and two invalid replies ending in the controlled failure after two calls.

**From the code review (5 findings, all fixed):** source markers written in other ways than `[S1]` ("(S1)", "[s1]", "[S1 och S2]", "[1]", "[S1-3]") no longer hide a pointer or count as an answer, while a number that is the answer ("4 år", "90") stays one; the list gained the wordings that name the reasoning ("see reasoning", "se resonemanget ovan"), a leading "Svar:" or "Please", and "ibid"; Swedish letters written as a letter plus a combining mark are read as the letter; a failed answer now carries its reason (`Answer.problem`: not the JSON asked for, or no answer in the answer field), which the API logs in place of one message for both; and the re-ask for broken JSON keeps its measured wording, with a re-ask of its own for this case.

**Not covered:** a reply that points elsewhere in other words than the list's, and the separate defect seen in the same run, a Swedish question answered in English (counted by the eval as "in the question's language"; not changed here).

### An answer in the other language is asked for again (2026-11-26)

**Measured from the runs on disk** (137 eval runs of two days, 3,655 answers whose language could be told): no English question was answered in Swedish (0 of 1,829); 21 of 1,826 Swedish questions were answered in English, 1.1%. They are spread over 16 questions and every kind of answer, so it is not a property of particular questions. One of the 21 begins in Swedish ("Ja, men bara i den meningen att…") and continues in English from its second sentence; it was first read as the detector's mistake from its opening words, and is not one. The prompt and its rules are in English and most sources for a Swedish question are Swedish; about once in ninety times the model follows the prompt's language although rule 8 names the answer language. The runs include that week's prompt experiments, so the figure is an estimate.

**Change:** after a reply is parsed, the answer's language is compared with the question's (`wrong_language`, on the evidence counts of the detector the eval uses). It acts only on clear cases: the question must be in one language alone (`single_language`: English with a pasted Swedish sentence is not held to either), and the answer must be overwhelmingly in the other (`clear_language`: at least three times the evidence, so an English answer quoting Swedish law is mixed, not Swedish). A clear mismatch is asked about once more, with a message that names the language. Applied to the 3,655 saved answers, the rule would ask again for all 21 and for no English answer.

**If the second reply is no better, the first answer is shown** (the maintainer's decision, on the recommendation): a right answer in the wrong language still helps the reader, unlike a pointer to text that is not there, and the detector is sometimes wrong, so refusing would turn its mistake into an error for the person. The answer is flagged (`Answer.other_language`) and the API logs a warning without any text. The second reply replaces the first only when it is the same answer in the right language: the same kind, clearly in the question's language, and with its sources if the first had any. A second reply that is broken, shorter than can be told, of another kind or without citations leaves the first standing.

**Cost:** one more model call for about one Swedish question in ninety, and a wasted one about once in 3,600 answers when the detector is wrong.

**From the code review (8 findings, all fixed):** a question that mixes languages was held to its majority language; a second reply was accepted on language alone (it could change the kind, lose its citations, or be too short to tell); an answer that came from the re-ask for an unreadable reply was never flagged; Swedish quotation marks (”…”) were not recognised as quotes; a failed re-ask was swallowed without a log line; one test assertion could not fail; and `Answer.earlier` now also holds a second reply that was not used, which its comment says.

**Tests** (no model): a mismatch then the right language (two calls); a mismatch twice (shown and flagged, two calls, no third); a broken second reply (the first stands); the right language, an English question, and a short answer (one call each).

### Why four answers are "partly": the maintainer's reasons (2026-11-26)

The four answers the maintainer labels "partly" and every judge tried calls "correct" now carry their reasons in `evals/judge/labels.jsonl`. Read against the reference answers, none of them is a borderline call:

- **Three contradict a point the reference makes.** The two family-spouse answers say the sources do not establish how the permit's two-year length matters, where the reference says the spouse's permit is valid for the same period. The job-loss answer says the person must leave after three months and that the same occupation always avoids a new application, where the reference says the permit *may* be revoked ("not an automatic expiry") and that a new job may need an application depending on the employer.
- **One leaves out half of the reference:** the refused-extension answer omits the ground on which an extension must be refused (6 kap. 4 a § andra stycket 4) and its exceptions.

So the judge had what it needed in every case and still said "correct". What it lacks is not a new criterion but strictness on two it already has: an answer that says the sources do not cover a point the reference states, or that states as certain or automatic what the reference gives as conditional or discretionary, has that point wrong.

**Tried the same night: a rule about conflict with the reference, not adopted.** Added to `judge_correctness.md`: an answer that says the sources do not cover a point the reference states, or that states as certain or automatic what the reference gives as conditional, has that point wrong (at best "partly"). Unlike the checking procedure of the afternoon ("every condition, or partly") it did not make either judge over-strict, and it did not help either:

| judge | before | with the rule |
|---|---|---|
| Gemini 3.5 Flash-Lite, low (routine) | 76%, 76%, 76% | 79%, 76%, 79% |
| Gemini 3.5 Flash, low | 86%, 83%, 83% | 88%, 83% |

Of the four answers, both judges caught one of the two family-spouse answers per run (a different one each time) and never the job-loss or the refused-extension answer; asked for its reason, the stronger judge still wrote that the job-loss answer "correctly states" the three months. The instruction names exactly what is wrong with these answers and the judges do not see it, so this is a limit of the models at this price, not of the wording. The judge's instructions are unchanged.

**What follows.** The judged "correct" share stays an upper bound, and comparisons between two versions judged the same way stay valid. For an absolute level, the labelled sample is the measure, not the judge. A stronger judge family was not tried (the two tried above it, Gemini 3.8 Flash and GPT-6.1 Terra, were no better or too harsh without this rule).

### Page variants across the ordinary-work and temporary-work directories (2026-11-27)

**Seen on the live site.** "Hur länge gäller ett arbetstillstånd och när måste jag ansöka om förlängning?" was answered "Källorna anger inte hur lång giltighetstid ett arbetstillstånd har". Repeated locally: 4 of 4 answers to that wording missed the two years; "Hur länge gäller ett arbetstillstånd?" and both English wordings had it in 12 of 12.

**Cause: retrieval, not the answer.** Of the four page slots, three held the section "when can I apply for an extension" from three pages (employers, employees, seasonal workers); "how long a permit can I get" ranked fifth. The employees' and the seasonal workers' sections are variants of each other, but the collapse of variants (phase 2, above) compared sections with the same parent directory, and Migrationsverket files seasonal work, traineeships, au pairs and working holidays under `…/tillfalligt-arbete-i-sverige/` beside `…/anstalld-eller-egen-foretagare/` (for employers: `tillfallig-anstallning` beside `anstallning`). Only the employers' extension pages share one directory.

**Change (`retrieval/variants.py`).** A variant group's path leaves out the category directory (`CATEGORIES`), so the same section on pages in both is one group and takes one slot. Three guards, from the code review:

- The general page from the *other* directory than the best-ranked member is shown only when it matches the question about as well (`SIBLING_MARGIN`, 0.05 cosine). A person hired "to pick wild berries this summer" names no variant, and under one heading the seasonal page can be thirty times the employees' text: there the seasonal section stays. Inside one directory the general page wins as before.
- A variant named only to rule it out ("not seasonal work") is no longer the one shown: `collapse_variants(use_named=…)`, as `preferred_siblings` already had.
- A category's own page (`…/employment`, a list of links, named like the general page `…/employment/employment`) is not a variant of the pages in it.

Also: "säsongsarbetaren", "säsongsarbetarna", "säsongsanställd" are recognised as naming seasonal work.

**Measured.** Retrieval eval with recorded queries (no model), before → after: dev R@5 0.58 → 0.58, R@10 0.73 → 0.76, MRR 0.40 → 0.41; kinds R@10 0.86 → 0.89; versions and interpretation unchanged. The top eight sources changed for 9 of 82 questions; in each a seasonal, working-holiday, trainee or athletes' section gave way to the employees' one or to another section, none of those questions is about temporary work, no expected source was lost and one was gained (205-sv). The berry-picking items (962) are unchanged. The validity question: the "how long" section is now fourth, and the answer gives the two years in 5 of 5 and 3 of 3 runs for that wording (12 of 12 over the four wordings on the final code). Smoke slices: 12 of 12 and 4 of 4.

**Not fixed, seen on the way.** 6 kap. 2 a § utlänningslagen, the section with the two years, was not among the sources for either Swedish wording (law rank 22 for the two-part one, 5 for the short one); the answers rest on Migrationsverket's page, and one said the limit "is given by Migrationsverket, not by the law text in the material". And a two-part question still shares four page slots between its parts: this fix removed a duplicate, it does not search each part.

### Scope: a person with a removal decision in force (2026-11-27)

**Measured first.** Each of the 16 out-of-scope dev questions five times: 69 of 80 declined. Refugee family reunification, answered in 4 of 6 Swedish runs on 2026-11-25, was declined 10 of 10. Of the 11 not declined, 10 were one item: "There is a final deportation decision against me. Can I still apply for a work permit?" (602), declined 0 of 10 and labelled "not settled" instead, with the ordinary work-permit requirements listed (the eleventh: 007-en, once). The search finds in-scope text for 602 (Migrationsverket's extension pages have a section "If the employee has a valid expulsion decision"), so the model read it as a work-permit question the sources leave open.

**Decision (the maintainer's): the expectation stays "out of scope".** A person in that position is the highest-stakes case the site meets, and a list of the ordinary requirements reads as "you can apply" when what is open to them is decided under the rules on removal.

**Change 1: rule 7 of `answer.md`.** A question is also out of scope when it is about what a person can do now and that person (the one asking, or the one asked about: a relative, someone an employer wants to hire) has a decision to deport, expel or remove them that is final or otherwise in force, or was refused asylum and holds no permit today; also when the decision came with a refused work-permit application, once it is final. Three things stay in scope: a person who holds a permit today (whatever was refused before); a refused work-permit application that can still be appealed or is under appeal; an employer's or holder's question about extending before the permit runs out. The rule's two triggers describe dev items 602 and 007, so the dev row below shows that the rule works on them, not that it generalises: the nearby questions are the evidence for that.

**Change 2: `intake.md`.** An earlier statement that there is such a decision, or a refused asylum application, is always one of the facts kept in a rewritten follow-on question. Without it, "OK, but what salary would the job need?" after a declined question was answered for the ordinary permit.

**From the code review (4 important, 3 smaller, all taken):** the first wording declined a permit holder who mentions an old asylum refusal; matched both "decline" and "answer" for a refused extension with a final expulsion decision; lost the decision in a follow-on; and covered only a person asking about themselves. Tests now hold the wording of both prompts.

**Measured, final wording.** Answer-kind eval, three runs each side on dev, situational and kinds (single questions; 258 answers a side), and the multi-turn set (three runs before, four after):

| expected kind | before | after |
|---|---|---|
| out of scope | 41/48 | 48/48 |
| answered | 131/156 | 133/156 |
| a question back | 19/30 | 22/30 |
| not settled | 16/24 | 20/24 |
| all single questions | 207/258 | 223/258 |
| multi-turn (all expect an answer) | 40/42 | 55/56 |

No question that expects another kind was declined, before or after. The rows other than "out of scope" move by items that flip between kinds from run to run; with three runs a side they show no harm, not a gain.

Eighteen nearby questions, none a golden item, four runs each (72 answers), twice (after the review's changes, and with the final intake wording): the nine that should be declined (a removal decision in both languages, "Migrationsverket has decided that I must leave", a refused asylum seeker with a job, a refused extension after a lost appeal, a husband, an employer's new application, two follow-on questions after a stated decision) were declined 36 of 36 both times; the nine in-scope ones (working during an appeal, appealing a refusal, an employer extending in time for an employee with an old expulsion decision, losing a job, two permit holders with an old asylum refusal, a permit holder's follow-on) were never declined. Before the change the first four were declined 4 of 16.

**A side effect caught by the repeated runs.** The intake sentence was first placed second in the list of rewriting rules ("One kind of fact always comes along…"). The follow-on set fell to 37 of 42: for 901-sv the rewrite changed from "Jag har ett arbetstillstånd… Kan min make…" to "Kan min make… när jag har ett arbetstillstånd…", the search then missed the family page's section, and the answer went from right in 3 of 3 runs to 0 of 3. Placed last but one and worded as one of "the facts that matter", the set is back at 55 of 56 and the decision is still carried (the two follow-on probes, 8 of 8). A sentence added to a prompt for one case can change the model's habits for all the others.

**Seen on the way, not fixed.** 2 of 720 eval answers and 1 of 72 probe answers were "The model's reply could not be read": the reply and the second one asked for were both not the JSON object asked for (a fenced object that does not parse). Unrelated to this change.

### A reply with a slip in its JSON is read by its fields (2026-11-27)

**Seen in the eval runs of the day.** 4 of 956 answers were "The model's reply could not be read. Please try again.": the reply and the second one asked for were both unusable. On the site that is an error in place of an answer.

**Cause, from the saved replies (no new calls).** Every final reply was the object asked for, complete, with one slip right after the long "answer" string: no comma before "quotes" (three), or a stray "]" there (one, in the first reply and in the second). `_json_object` then returned the first thing that did parse, one of the quotes, which has no answer. In three of the four the first reply had been the answer as plain text with no JSON at all, so the slip came in the reply to "reply again with only that JSON object".

**Change (`answering/answerer.py`, `_recovered_object`).** When the reply has no parsable object with an "answer", its fields are read by name, and only when the reply is exactly one such object: one "answer" field, at most one "quotes" field after it, then the object's end; "kind" given once outside the answer (or the same each time) and one of the four kinds; the answer is the text between `"answer": "` and the quotes field (or the object's end) as written, with quotation marks inside it escaped, and with no start of another field in it; quotes, when given, a valid list by themselves. Nothing is guessed: plain text, an unknown kind, two objects, a broken or unfinished quotes list, or a reply with no end stays unreadable and is asked for again as before, and a reply cut off by the length limit is never pieced together. A recovered answer goes through the same checks as any other (placeholders, citations, language), is marked `Answer.recovered`, logged by the API as a warning without its text, and saved with its raw reply in eval output, so the path can be counted.

**From the code review (3 important, 2 smaller, all taken):** the first version could put JSON into the answer text (two objects in one reply, or another field after the answer), accepted an answer whose quotes list was broken where a second call would have brought the quotes, and took the first "kind" in the reply even from text before the object.

**Checked.** The four saved replies are read as their kind with their full text and quotes; the one first reply that had the same slip is read too, which saves its second call. Tests use the same shapes.

### Second calls, and holding the reply to a schema: measured, off (2026-11-27)

**How often the answer needs a second call.** Every single golden question three times (dev, kinds, situational: 258 answers), recording each call: **30 answers (12%) took a second call.** In 25 the first reply was the answer as plain text with no JSON, often trailing off into blank lines, stray tags or a note to itself ("the quotes block should appear in the JSON. Final output below."); in 5 it was cut off by the length limit. None ended in an error and 2 were read by the recovery of the same day. So the second call always rescued the answer, at twice the cost and several seconds more for one question in eight.

**Tried: structured output.** The model's endpoint accepts a JSON Schema for the reply (`response_format`, OpenRouter; `structured_outputs` is among the model's supported parameters). `CompletionRequest.response_schema`, sent with `provider.require_parameters` so that no endpoint ignoring the schema is used; `ANSWER_SCHEMA` is the object the prompt describes; `AnswerConfig.structured` / `ANSWER_STRUCTURED`.

| | free text (as deployed) | schema |
|---|---|---|
| answers with a second call, of 258 | 30 | 0 |
| unreadable or failed | 0 | 0 |
| cost of the 258 answers | $0.57 | $0.49 |
| judged correct, dev, two runs each | 88%, 85% | 85%, 88% |
| right kind, all three sets, three runs | 213/258 | 212/258 |
| dev questions that expect an answer: answered, of 34 per run | 28–31 over 11 runs (mean 28.9) | 25, 27, 30, 26, 27 (mean 27.0) |

The last row is the cost: with the schema about two more of 34 answers per run were "not settled" where an answer is expected (33 "not settled" in five runs against 20). The ranges overlap and the other two sets moved the other way in their three runs, so this is likely, not certain. With the fields in the order answer, kind, quotes (the label after the text): 29, 28, 26, in between and not separable in three runs.

**Decision: off.** A second call for one question in eight costs time and a fraction of a cent; "not settled" where the sources answer is the failure a real user reported (the same ground on which the reasoning setting was left alone on 2026-11-25). The setting stays, like the other measured options, to be re-measured with `ANSWER_STRUCTURED=1` when the model changes. A mistyped value stops the start (it must not be read as "off" in a measurement), eval report headers and the generation span say when it is on, and there is no fallback to free text when it is on: a model whose endpoints cannot hold a reply to a schema fails every question. Not tried: why the schema makes the model more cautious, and a prompt change against plain-text first replies (it would need the full evals of an answer-prompt change).

### Two-part questions: what the search loses, and what splitting would recover (research finding, 2026-11-27; not built)

**Status: a documented finding, not a task.** Nothing below is implemented, the retrieval configuration is unchanged, and no model call was added to any request.

**Why it was measured.** The validity question of 2026-11-26 ("how long is a work permit valid, and when must I apply for an extension?") lost its first part's page section to its second part. The fix of 2026-11-27 removed the duplicate that caused that case; the limit under it remains: the parts of a question share the eight sources, four of them page slots.

**Method (search only; no answer model, no judge, no cost).**

- Questions: the 31 Swedish single-question items of the dev, kinds and situational sets that have expected sources, without the identifier items (a named section is looked up by name, whatever else the question says). Swedish, so that no translation call was needed.
- Pairs: every ordered pair of two different topics, shuffled with a fixed seed, the first 400; 381 of them have at least one part that finds an expected source when asked alone. A pair's question is the two questions one after the other.
- Measure: for each part, the expected source groups it finds in its eight sources when asked alone, and whether each is still among the sources of the pair. A source a question does not find alone is not counted (it cannot be lost).
- "Each part searched": the two single-question searches as deployed, interleaved (first of each, second of each, …) and cut at 8, 12 or 16.

**Result.**

| how the pair is searched | pairs that lose a source | sources lost | law sections lost | page sections lost |
|---|---|---|---|---|
| joined question, 8 sources (as deployed) | 236 of 381 (62%) | 39% | 197 of 465 | 81 of 246 |
| joined question, 12 sources (first 150 pairs) | 61 of 144 (42%) | 26% | 49 of 174 | 20 of 93 |
| each part searched, merged to 8 | 120 of 381 (31%) | 17% | 77 of 465 | 47 of 246 |
| each part searched, merged to 12 | 25 of 381 (7%) | 4% | 0 of 465 | 25 of 246 |
| each part searched, all 16 | 0 | 0% | 0 | 0 |

- More room for the joined question helps little: the joined question ranks differently, it does not only run out of slots.
- Split and merge to 12 is the promising point: 4% of the sources lost and no law section.
- The first part loses something in 41% of pairs, the second in 46%: neither is favoured.

**Limits.**

- **An upper bound on the loss.** The pairs join unrelated questions. The parts of a real two-part question are usually about one situation and share sources.
- **How often people ask two-part questions is unknown.** The site keeps no question text. One real case is known.
- **Swedish only**, and only sources the single question already finds: it says nothing about sources that are missed either way (24 of 52 expected groups are not found by their own question).
- **Source coverage is not answer quality.** This counts whether expected sources are among those given to the answer model. It does not show that answers get better: twelve sources from two searches are about half as much text again to read, the added ones can distract the model or pull in a neighbouring rule (as the second search did on 2026-11-24, which found more law and did not improve answers), and nothing here was answered or judged.

**Decision (the maintainer's, 2026-11-27): record and wait.** No query splitting, no model call added to every question, no new golden questions, no paid evaluation, retrieval unchanged.

**If it is taken up later.**

- Split only when needed: a condition on the question, or as part of a query-analysis step that already runs (intake runs today only for follow-on questions and questions that rule something out), not a further model call on every request.
- Measure answers end to end on a dedicated set of two-part questions reviewed by the maintainer, with the usual repeated runs and a check that single questions are not harmed, before deciding on the number of sources.
- Revisit when real multi-part questions are seen, or when that evaluation set is ready.

### A section that matches by meaning and not by words: how fusion demotes it (research finding, 2026-11-27; nothing changed)

**Seen.** For "Hur länge gäller ett arbetstillstånd?", 6 kap. 2 a § utlänningslagen ("får inte ges för längre tid än två år") is not among the sources. The answers are right all the same, from Migrationsverket's page.

**Cause.** In the law group the section is **first by meaning** (cosine 0.72), **49th of 50 by words**, and fifth after fusion, one place outside what is used.

- The words do not meet: the question's lexemes are `läng`, `gäll`, `arbetstillstånd`; the section has `längr`, `tid`, `ges` (the Swedish stemmer keeps "länge" and "längre" apart) and shares only `arbetstillstånd`, which nearly every section has.
- Reciprocal Rank Fusion flattens a clear lead: with 1 / (60 + rank), first place is worth 1/61 and fifth 1/65. First by meaning and 49th by words scores 0.0210; fifth by meaning and second by words 0.0235.

Everyday wording against legal wording is the normal case here, so the same can happen to other sections.

**Tried (retrieval eval without a model, six sets: dev, versions, interpretation, situational, kinds, and the spent hold-out as private development data; 176 expected source groups, 88 in the top eight as deployed).**

| variant | in top 8 | gained | lost |
|---|---|---|---|
| as deployed (keyword weight 0.5, RRF constant 60) | 88 | | |
| RRF constant 20 | 89 | 3 | 2 |
| RRF constant 10 | 90 | 6 | 4 |
| keyword weight 0.3 | 90 | 4 | 2 |
| keyword weight 0.2 | 91 | 6 | 3 |
| the group's best match by meaning kept within its first 2 | 90 | 5 | 3 |
| … within its first 3 | 90 | 5 | 3 |
| … within its first 3, law only | 91 | 5 | 2 |
| … within its first 4 | 87 | 0 | 1 |

Every variant that gains anything loses both languages of item 104 (5 kap. 18 § or 6 kap. 4 § falls from rank 6 to 9 or out), the item whose sources CI requires (`--must-find`). The net gains are one to three groups of 176: within what a different choice of questions would move.

**Decision: nothing changed.** Eight sources are a fixed budget, and each of these changes moves which questions get their section, not how many. The fusion settings stay as measured in phase 2. What would help here is not another weighting but a keyword ranking that connects "länge" and "längre tid" (a different stemmer or compound handling), or more room for law when a question is plainly about one rule; neither was tried.

### Online evals: scores on production traces, counts per day, and the maintainer's own questions in full (2026-11-27)

**The gap.** The offline suite says whether a change is good on questions with a known answer. It says nothing about the questions actually asked on the site: production traces hold metadata only, the database holds no question, and Langfuse's evaluation pages (scores, evaluators, annotation, datasets) had nothing to work on. A real question has no reference answer, so "is it correct" cannot be asked of it; what can be asked is narrower, and useful as a pointer to cases worth reading, never as a gate.

**What Langfuse's plan allows** (checked 2026-11-27, Hobby plan, EU region): data is stored in Ireland (AWS) under a data processing agreement that the plan includes; only the last 30 days can be viewed (older data is hidden, not deleted); a retention period cannot be set below the Pro plan; single traces can be deleted through the API, with their scores; scores count against the 50,000 monthly units as spans do; the plan includes Langfuse's own LLM evaluators, which need a model key stored at Langfuse and the text in the trace.

**What was built.**

- **A score is a name and a value on a trace, with no text.** After each answer the server sends `kind` and `second_call`; the live judge adds `faithful`; a click under the answer adds `helpful` (`scores.py`: Langfuse's scores API over plain HTTP, a bounded queue and one background thread, so a slow or absent Langfuse costs scores and nothing else). Two to four units per question on top of a trace's ten or so spans. A trace recorded as metadata only can now be found by what happened to it.
- **Counts per day in Postgres** (`daily_count`, `stats.py`, `permitnav stats`), because of the 30 days: per Stockholm day, measure and value, a count. The measures and values are a fixed vocabulary in code (answer kind, question language, follow-on, second call, recovered reply, answer in the other language, faithful, rating); anything else is refused, so the table cannot come to hold a person's text. No trace or conversation id. Never in the public snapshot.
- **The live judge** (`online.py`): the eval judge's faithfulness check (the question, the answer, the sources shown; never a reference), run on a background thread after the answer has gone out, on the share of answers `LIVE_JUDGE_SHARE` gives, for the kinds that state something about the rules (`answered`, `not_settled`). Its call goes through the metered client, so it counts towards the daily spend cap, and it stops at the cap. A judge that fails is counted as `unread` and scores nothing. It is given the earlier questions the answer was built from (the last six), not everything a client sent. When the service stops, a judge call under way is given a few seconds and answers still waiting are dropped, so the last traces are still sent (`stop_grace_period` in `deploy/compose.prod.yml`). The judge is lenient (76% agreement with the maintainer on the calibration sample), so a falling share of "faithful" is a signal and its level is not a measurement.
- **A click, "Helpful? Yes / No"**, under each answer (`POST /rating`): the click and the answer's trace id, nothing else. One click per answer; the page says that only the click is saved, and keeps its buttons when the server says the click was not counted. The daily count is of clicks (a click sent twice, after a lost reply or from two tabs, counts twice), while the score in Langfuse is one per trace and is replaced. Separate from "Report a problem", whose rows hold text by consent and deliberately carry no trace id.
- **A conversation id.** The page makes a random id on a conversation's first question, sends it with each question, and forgets it when the conversation is deleted or the person signs out. The server puts it on the trace's spans (`langfuse.session.id`), so a follow-on can be read with the turns before it in Langfuse's Sessions. It is tied to no person and is not stored by the server.
- **The maintainer's own questions in full.** `MAINTAINER_TOKEN` is a second access token. A question sent with it is traced with its texts (question, prompts, sources, answer, and the judge's reasons) and labelled `langfuse.user.id = maintainer`; the page says so above the conversation. Every other question stays metadata only. The mode is set per request (a context variable, carried into the worker and judge threads), not for the process, and no setting can widen it to other people's questions: only a request that proves it holds the maintainer's token is recorded. The question and the answer are also put on the trace's first row (the HTTP request's own span, which FastAPI starts before the endpoint runs and a small middleware keeps within reach), because that row is what Langfuse's lists of traces and sessions show; for everyone else that row gets the conversation id and nothing more. A maintainer's question that got no answer shows the status and our own fixed message there, marked as an error. Found while reviewing this: a request carrying a `traceparent` header was traced whatever its path (a health check or scanner could ask to be traced, and a caller could choose the trace its question joined); the sampler now judges such a request as any other, and Caddy removes the header before the API sees it. The earlier rule read "full content for eval commands only"; it now reads "and for the maintainer's own requests".

**Measured on three real questions (local, 2026-11-27).** All scores, the session id and the user label arrived in Langfuse; the two maintainer traces carried text on five and six spans, the ordinary one on none. The judge cost $0.0024, $0.0024 and $0.0044 per answer against $0.0014 to $0.0027 for the answers themselves: judging every answer about doubles the model cost of a question. At the present volume that is cents a day.

**What this does not give.** For other people's questions there are rates and scores but no text: a low score cannot be read, only counted, unless the person reports the answer. Readable cases come from the maintainer's own questions and from reports. Storing conversations for everyone needs accounts, a notice, a retention period, deletion and a privacy policy, and belongs with login (phase 7).

**Before other people get access:** (1) the live judge sends each judged question, answer and sources to a second model provider; decide whether to switch it off for others' questions or to cover it in the privacy terms. (2) The maintainer's full-text traces are personal data only while the maintainer is the only one asking with that token; Hobby cannot expire them, so they are deleted by hand (Langfuse's delete API) if that is wanted. (3) Anyone holding the access token can post ratings for any trace id; with accounts, a rating should be tied to the session that got the answer.

**The loop this closes:** a score or a rating flags a case → the maintainer reads it (own questions, or a report) → it is rewritten as a generic golden item → the offline suite and CI gate cover it from then on.

### Online evals, second pass: quality scores apart from descriptions, the judge's fate, versions (2026-11-28)

**Why.** The first pass sent `kind` as a score beside quality scores, left a missing `faithful` ambiguous (not eligible, not sampled, at the cap, queue full, failed), recorded nothing about citations that were removed, counted a question of undetectable language as a language match, and put no version on anything, so a rate could not be set against a change of code, prompt or judge.

**What "faithful" means, and does not.** Faithfulness is kept narrow (the maintainer's decision, 2026-11-28): every factual claim in the answer is stated by a source the answer model was shown. It is not a measure of legal correctness. An answer can be faithful and wrong: it can apply a real rule to a permit category the rule does not cover (ordinary work-permit rules to an ICT permit, the ordinary permit to berry picking), leave out a condition or an exception, or reach the wrong conclusion from sources it quotes accurately. Those are questions of applicability, completeness and correctness; they are measured against reference answers by the offline evals and the golden set, and no production score claims them. A high share of "faithful" must never be reported as "the answers are right". The calibration known case for item 104 is the standing example: faithful, and incorrect.

**Scores are quality signals; descriptions are tags and attributes.** Each score costs a Langfuse unit, so:

| What | Where | When |
|---|---|---|
| `output_valid` | score (boolean) | every question; false for a reply unusable even when re-asked, and for a failed model call |
| `second_call` | score (boolean) | every answered question |
| `citation_id_valid` | score (boolean) | every answer; false when the reply as generated cited a source it was not given |
| `language_match` | score (boolean) | only when it can be told; an undetectable language gets no score |
| `judge_status` | score (categorical) | only for an answer chosen for the judge: `completed`, `failed`, `capped`, `queue_full` |
| `faithful` | score (boolean) | only with a completed judgement |
| `helpful` | score (boolean) | on a click |
| answer kind | tag `kind:<kind>` on the trace's first row and the `ask` span | every question (also `kind:error`, `kind:declined`) |
| its subject, one word of a fixed list | tag `topic:<topic>`, set in the same call as the kind (see "One word for the subject", 2026-12-25) | every question (`unknown` when no source says) |
| why the judge was not asked (`off`, `ineligible`, `undelivered`, `not_sampled`) | attribute `permitnav.judge` on `ask`, and the daily count | every question |
| counts: invalid markers in the generated reply, quotes left out, the language verdict | attributes on the `answer` span | every question |
| release (commit), answer configuration | `langfuse.release`, `langfuse.version` on every span | every question |
| judge version | attribute on `live_judge`, metadata on `faithful` and `judge_status` | when judged |

About six scores for a judged answer (three before), some sixteen units a question with its spans. Old `kind` scores stay as they are; none is sent from this version on. Nothing was rewritten.

**Citations: two different facts.** `citation_generated` is about the model: did its reply cite a marker for a source it was not given (the marker is removed before the answer is shown, and counted). `citation_final` is about the cleaning: does the answer as shown cite only sources it was given (expected to be always valid; a failure would be a bug in the cleaning, not in the model). Quotes left out because they were for a source not given, or not word for word in the source, are counted on the trace. Only counts are kept, never the markers or the text.

**Language.** `language_match` is yes, no or unknown, from the same two checks that decide whether an answer is asked for again (`wrong_language`, `clear_language`). Unknown (the question is not in one language, the answer is too short or mixed) is not a match and gets no score; `other_language` in the daily counts is no longer written.

**The judge's fate.** Every answer gets exactly one `judge` count: `completed`, `failed`, `capped` (the day's spend cap), `queue_full`, `not_sampled`, `ineligible` (a kind that states nothing to check), `undelivered` (below) or `off`. `faithful` is counted and scored only for `completed`: a missing evaluation is never counted as faithful or unfaithful, and the faithful rate's denominator is the completed judgements. Answers still waiting for the judge when the service stops are dropped and counted nowhere: the one gap.

**An answer nobody received (2026-12-28, XIA-141).** A person who leaves a streamed question before "writing" stops it before the answer model is called. One who leaves during "writing" cannot stop a model call already under way, so the answer is finished, and what follows depends on whether anyone can still read it:

- *Not stored* (a guest, an access token, or a store that failed): the live judge is not asked, and neither is the shadow judge, which only follows it. The question stays in the daily counts and keeps its scores and tags, with `judge: undelivered`. It is not a verdict and gets no `judge_status` score.
- *Stored* (a signed-in person's conversation): saved and judged as any other answer, since they can come back to it.

The question still counts towards the person's day, and the answer's cost towards the day's spend. Someone who leaves in the last moment, before the disconnect is noticed (up to 0.2 s), is judged as before. Only a stream can tell: `/ask` and MCP never report an answer as undelivered.

**Versions.** `release` is the commit the image was built from (`PERMITNAV_VERSION`, a build argument set by CI); the answer configuration is a hash of the answer model, its settings and the answer, intake and translate prompts; the judge version is a hash of the judge model, its reasoning effort and the faithfulness prompt (`versions.py`). The daily counts get `release` and `judge_version` as measures whose value must be a short hex name, so the vocabulary still admits no text.

**Reading the rates.** Each measure has its own denominator; a rate is only comparable within one judge version and one sampling share; `faithful` covers only the kinds judged (`answered`, `not_settled`) and only completed judgements; with the judge's known leniency its level is an upper bound and its direction is the signal.

### The live judge measured on faithfulness alone: a labelled benchmark of 40 answers (2026-11-28)

**Why.** The judge was calibrated (D19) on 30 real answers of which 28 were faithful, 12 seeded errors and 2 known cases: agreement of 90 to 93% that the faithful majority alone produces. That says little about the one thing the live judge is used for, catching an answer that states what its sources do not.

**The set** (`evals/judge/faithfulness/`). 40 answers with the sources the answer model was shown: 18 real (13 generated fresh for the ICT salary, berry picking, switch-in-Sweden and 6 kap. 2 b § questions, 5 from the D19 sample) and 22 real answers with one planted change of a known kind: an invented requirement (5), an unsupported detail (4), a rule applied to a category it does not cover (5), a wrong conclusion (4), a condition left out (4; these stay faithful and test for false alarms). The maintainer labelled each answer for source grounding without knowing which were edited, on a separate page from any correctness label; all 18 planted claims were marked. Five labels were corrected after review (cases 07, 16, 24, 29, 39; each carries a `revised` line). 21 not faithful, 19 faithful.

**Labelling policy: uncertainty against misstating the sources (the maintainer's decision, 2026-11-28; the judge's prompt is not changed by it).** A statement that expresses uncertainty or says the sources lack something ("the sources do not settle this", "I cannot tell from the sources") is normally exempt when a person labels faithfulness. A statement that the supplied sources directly contradict is not exempt because it is phrased as a statement about the sources: saying the sources leave open a classification that the question and the sources already establish is labelled not faithful. The judge's prompt today exempts every statement about the sources, so the judge and the labels differ on that second kind until the prompt is reviewed; the difference is counted as a known gap in the calibration, not as a labelling error. Case 39 is the standing example.

**Result** (three runs each, the same prompt, sources and 8,000-token limit; "positive" is an answer that is not faithful; majority of three):

| Judge | Accuracy | Precision | Recall | F1 | Unstable cases | Planted claim quoted |
|---|---|---|---|---|---|---|
| Gemini 3.5 Flash-Lite, effort low (deployed) | 32/40 | 100% | 13/21 | 0.76 | 7 | 30 of 34 flagged runs |
| Gemini 3.5 Flash-Lite, effort medium | 37/40 | 91% | 20/21 | 0.93 | 3 | 54 of 54 |
| Gemini 3.8 Flash, effort low | 38/40 | 100% | 19/21 | 0.95 | 1 | 54 of 54 |

The deployed judge raised no false alarm by majority and missed 8 of 21, five of them in every run (cases 23, 26, 28, 34, 35: a "får ges" where the source says "får inte ges", a refusal ground reversed, a requirement added inside a list, a processing time, a fee). Those are inside the narrow meaning of faithful, so they are the judge's misses, not a limit of scope. So a live `faithful = False` is worth reading and a `faithful = True` is weak evidence. Both alternatives flag all 18 planted claims in every run. Case 39 is missed by all three: the prompt exempts every statement about the sources. The real-answer side rests on three unfaithful answers and decides nothing by itself.

**What is kept.** The cases, labels, every run's verdicts and the run settings (`runs.json`: models, efforts, prompt hash, tokens, cost). `permitnav judge-faithfulness` recomputes every figure from the stored verdicts with no model call; `--run NAME --model … --reasoning-effort …` asks another judge (paid) and stores it. A test holds the stored verdicts to the figures above. Each stored run is tied to the hash of the prompt it was made with, for good: a later change to the judge's prompt does not break the suite or the old runs; a new run is recorded with its own prompt hash, and the report says so wherever the runs compared did not all use one prompt, or not the current one. Model cost of the whole calibration: about $1.50.

**Not changed.** The judge's prompt and the production judge. The stronger setting is first to be read against the deployed one on real answers, in a shadow comparison.

### A shadow judge: a second judge read against the deployed one on the maintainer's own answers (2026-11-28; built, off until set)

**Why.** Gemini 3.8 Flash at low effort is the leading candidate, on planted errors. Before it replaces the deployed judge it is to be seen on real answers, without changing anything that is measured today.

**How** (`permitnav.shadow`, migration 010). When `SHADOW_JUDGE_MODEL` is set, the live judge's background job goes on after the deployed judge's verdict, scores and counts are written: the second judge is asked about the same captured item (question, earlier questions, answer, sources; nothing is searched or answered again), with the same prompt and the deployed judge's token limit, through the same metered client. Only for an answer the deployed judge completed, and only for a request made with the maintainer's token, so every sampled answer is one the maintainer may read in full and no other person's answer goes to a second model.

**What is recorded.** One row in `judge_shadow` per answer: the trace id, the release, the prompt hash, a SHA-256 of the material both judges were given, the token limit, and for each judge its model, effort, version, verdict, number of claims listed, model calls, tokens, cost and latency. No text. The trace id in Postgres is new (the daily counts have none on purpose); it is random, names no person, and is what lets the review open a case. In Langfuse the trace gets one more step, `shadow_judge`; its quotations and reason are written by the same rule as the live judge's (full-content traces only). No score is sent and no daily count is written, so no existing score, filter or rate changes.

**Limits.** `SHADOW_JUDGE_LIMIT` (default 100 answers) and `SHADOW_JUDGE_BUDGET_USD` (default 1). A place is reserved in the table before the call, under an advisory lock, with an estimate ($0.02) held against the budget; after the call the estimate is replaced by the reported cost. A call that failed, or whose cost was not reported, is charged the estimate (or what is known, if more) and a failed one gives its place back; a call cut off by a restart keeps its place and its estimate. So both limits hold across restarts and processes, and the worst case is bounded by the budget. The day's spend cap stops it too. It has a thread of its own and reads one answer at a time, so it never holds the deployed judge's queue; an answer that arrives while it is busy is judged as ever and left out of the sample. Every answer left out is counted by its reason in `judge_shadow_skip` (busy, sample full, budget, spend cap, not the maintainer's), a count with no text, so the review can state how many were eligible, sampled and skipped.

**Failure.** Every error in the shadow is logged by its type and dropped, after the deployed judge's results are already written. Shutdown waits no longer than before; a call cut off is the unfinished row above.

**The review** (`permitnav shadow report`): totals, the two-by-two of verdicts, each judge's tokens, cost and latency; then every disagreement, every answer both call not faithful (with whether they quoted a claim in common), and a seeded random sample of the answers both call faithful, each with the question, the answer and both judges' quotations read from Langfuse, and a line for the maintainer's verdict. With each case come the sources as the judges were given them, read from the trace out of the very text the judges read and checked against the hash recorded for the row (added after the first review asked for them); they are never retrieved again or filled in from the corpus, and a trace without them is reported as such. The answer model was shown the same sources; since ruling notes were switched on, its copy of a ruling's passage also carried the editorial notes, which the judges are not given and the report does not print (it says so with each case). Whether a judge named the actual unsupported claim is the maintainer's reading; on the benchmark it is computed against the planted text. The sample is the maintainer's own questions: a controlled evaluation on real answers, not a statistically representative production benchmark.

**Afterwards.** Unset the settings and `permitnav shadow clear --yes` removes every row. Nothing else was added to remove.

### The production faithfulness judge is Gemini 3.8 Flash at low effort (2026-11-28)

**Decision (the maintainer's).** The live judge on the site changed from `google/gemini-3.5-flash-lite` to `google/gemini-3.8-flash`, both at low reasoning effort, on 2026-11-28. It was decided apart from the editorial notes on rulings (below, off) and apart from what the judge is shown: the judge's prompt and its material (question, answer, the sources' own text) are unchanged.

**On what grounds.** On the labelled benchmark the deployed judge missed 8 of 21 unfaithful answers by majority and Gemini 3.8 Flash flagged all 18 planted claims in every run (above). As the shadow judge it read 33 of the maintainer's own answers next to the deployed one: 33 of 33 completed, every reply readable at the first call (153 of 153 with the benchmark's 120), median 2.1 s against 1.9 s, $0.0041 against $0.0026 per judged answer.

**What it touches.** Only observability: the verdict goes to the `faithful` and `judge_status` scores in Langfuse and to the daily counts in Postgres, after the answer has been sent. Nothing in the answer, in retries, in a warning or in the web page reads it.

**Rates before and after are not one series.** The judge version is part of what is recorded: `judge_version` in the daily counts and `permitnav.judge_version` on the trace (`d5d8b67de25b` before, `fc037a6d4b3a` from the switch). The new judge is stricter, so the share of `faithful = yes` is expected to fall with no change in the answers; a rate is to be read per judge version. 2026-11-28 holds both versions.

**Not changed.** The offline eval judge (`JUDGE_MODEL` in a developer's `.env`, as in `.env.example`) stays Gemini 3.5 Flash-Lite: it also grades correctness, and its calibration is for that model. The shadow settings were removed from the server (it would have compared the judge with itself); the 33 rows in `judge_shadow` are kept.

**Back.** On the server, set `JUDGE_MODEL=google/gemini-3.5-flash-lite` in `/opt/permitnav/.env` (the file from before is `.env.before-judge-switch`) and `docker compose up -d`; the judge version goes back to the old name by itself.

### Which part of a ruling a passage is: editorial notes for the answer model (2026-11-28; built, off by default)

**The failure.** In the shadow review two answers to one question gave the lower court's reasoning in MIG 2024:12 as the Migration Court of Appeal's, and one of them reversed the holding. A reported ruling is one text with several voices: the headnote, the account of the application and Migrationsverket's decision, the lower court's judgment and reasoning, the parties' claims on appeal, then the Migration Court of Appeal's own text, its assessment and its holding, and sometimes a dissent. Passages are cut by length, every passage is headed "MIG … (Migrationsöverdomstolen)", and the first passage of MIG 2024:12 holds the lower court's reasoning at length, which is the opposite of what the higher court held.

**The change** (`parsing/ruling_parts.py`). The parts are found in the whole ruling, never guessed from a passage, from the fixed phrases the reports use ("Sammanfattning:", "Lagrum:", "Förvaltningsrätten i …, migrationsdomstolen (date", "… överklagade migrationsdomstolens dom", "Kammarrätten i Stockholm, Migrationsöverdomstolen (date", "Migrationsöverdomstolens bedömning", "Migrationsöverdomstolens avgörande", "… var skiljaktig"). A passage that holds text which is not the Migration Court of Appeal's own (Migrationsverket's decision, a lower court, the parties' claims, a dissent) is given to the model with a note on its own line where each part begins, for example: "Editorial note, not part of the ruling. What follows is the lower court (…): its judgment and reasoning. This is NOT the Migration Court of Appeal's holding, which may differ." A passage of headnote and court text alone is shown exactly as before. 263 of the 649 ruling passages that retrieval serves get notes.

**Strict by design.** A phrase that is missing or occurs twice draws no boundary. A stretch that cannot be told apart is "not classified further", never something more specific; the court's text is only called its "assessment" where that heading is found once. A dissent is only looked for after a holding that was found, and the assessment only before it. A ruling without the Migration Court of Appeal's opening phrase at the start of a paragraph gets no notes at all. Of the 97 rulings 87 have parts and 10 do not.

**What stays the ruling's own.** The source's text is not changed: the labelled copy is a second field (`Source.shown`) that only the answer prompt reads. Quotations are checked against the ruling's own text and citations carry it. The notes are fenced by characters that occur in no ruling; a quotation with a note in it is refused, and a whole note copied into an answer or a quotation's translation is removed, with its fences or without. A reply with only a piece of a note left in it is not trimmed (where the piece ends cannot be told, and the holding after it would go too): it is treated like an unreadable reply and asked for again. Corpus, chunks, embeddings, ranking and source ids are unchanged, and so is the answer prompt.

**Off unless switched on.** `ANSWER_RULING_NOTES=1` (`AnswerConfig.ruling_notes`) turns the notes on; unset, empty, `0` or `false` is off, and anything else stops the start, like the other answer settings. Off, a ruling's parts are not even looked for: the context, the request to the model and the answer version's name are what they were before this change (tested), and switching the setting off again restores exactly that. On, the answer version gets another name and eval report headers say so. A reply is checked for notes only when the model was shown one (a source in the context has a labelled copy): with the setting off, a reply is read exactly as before, and an answer or quotation that happens to contain the words "editorial note" or a fence character is neither changed nor asked for again (tested). On, an answer that uses the words "editorial note" for anything else while a labelled passage is in its context is asked for again once; a word-for-word quotation cannot be affected, because the fence is in no ruling. It stayed off in production until the rollout of 2026-11-28 (see "Ruling notes in production" below).

**Checked.** `permitnav ruling-parts --check` goes over every ruling and passage in a corpus: the fence occurs nowhere, the parts cover the ruling in a known order, a labelled passage is the passage with notes added and nothing changed, and at least 80% of the rulings have parts. It runs in CI on the eval corpus.

**Why only those passages.** The first design put a note on every passage. It fixed MIG 2024:12, but on one question (dev item 803, MIG 2014:18) it made a related confusion more frequent: Migrationsverket's reasons, quoted in the background, given as the court's holding (5 of 10 answers without notes, 8 of 10 with). Two changes followed: the background note now says that Migrationsverket's decision and reasons are not the court's findings, and passages with nothing but the headnote or the court's own text are left alone, so most prompts do not change at all.

**Measured** (fully paired: for each item and run the two arms are answered one after the other, in alternating order, from one retrieval; same commit, answer model, prompts and judge settings; five runs; 2026-11-28, parser `077d9b2e2962`). Holding and attribution are scored by an experiment-only grader given each ruling's facts.

| | No notes | Notes |
|---|---|---|
| MIG 2024:12 (en + sv), holding correct | 0 of 10 | 8 of 10 |
| MIG 2024:12, lower court's reasoning given as the higher court's | 10 of 10 | 2 of 10 |
| MIG 2019:19 (en + sv), holding correct | 9 of 10 | 10 of 10 |
| MIG 2019:19, attribution correct | 8 of 10 | 9 of 10 |
| Item 803 (en + sv), Migrationsverket's argument given as the court's | 7 of 10 | 0 of 10 |
| 16 targeted golden items where notes were added, 80 answers per arm: judged correct | 41 | 41 |
| … judged incorrect | 15 | 16 |
| … expected answer kind | 51 | 50 |
| … judged not faithful | 5 | 5 |

The 220 pairs: 20 on the two rulings' own questions (the first four rows), and 200 on 40 golden items. Of those 200, notes were added in 80 (the last four rows; 20 of them are out-of-scope answers no judge reads, and in 2, both of multi-turn item 905, the two arms had searched with differently rewritten questions and so had different sources; without those 2 the rows read 39 and 39, 15 and 16, 49 and 48, 5 and 5). In 114 no note was added and the sources were identical, so the two prompts were the same. In the remaining 6, all multi-turn, no note was added and the sources differed; they belong to neither comparison.

In the 114 pairs with the same prompt, the judged correctness still differed in 23 pairs (the notes arm "better" in 17, "worse" in 6) and the answer kind in 16, and the judge called 9 answers of one arm not faithful against 1 of the other. Nothing differed between those arms, so that is the run-to-run variation any single comparison has to be read against, and why three runs per arm earlier produced regressions that ten runs did not confirm. Totals over all 200 pairs (correct 120 and 133) are mostly this, and are not evidence for the notes.

**Known limitations.**

- The 40 golden items were chosen because their answers draw on rulings. They are not a sample of what people ask, and nothing here measures overall quality.
- Dev item 803 in Swedish: the attribution error went (4 of 5 to 0 of 5), but the general judge called the answer correct 3 times of 5 without notes and never with them (all five "partly"). Five runs do not settle whether that is the notes or chance.
- MIG 2024:12: with notes most answers are of kind "not settled" (8 of 10, against 1 of 10 without) although all ten state the holding and the older wording. The content is right and the label more cautious than the expected "answered".
- Two of the ten MIG 2024:12 answers with notes, both Swedish, still repeat the old error.
- On MIG 2019:19 an answer can still give the lower instances' outcome as "the court's", because the passage retrieved holds none of the Migration Court of Appeal's own outcome: a matter of what the passage covers, which notes cannot supply (not addressed here; the headnote is not added to passages). Addressed on 2026-12-15: see "A ruling's passage with what the ruling decided".
- The faithfulness judges can call a correct answer unsupported when they do not see what the answer model saw (next paragraph).

**The judges do not see the notes.** They are given the ruling's own text, as before. An answer that rightly says "this excerpt holds only the parties' arguments" can then be called unsupported by a judge that cannot see why (observed on dev item 204). Whether the judges should read the same annotated passages is a separate decision, to be tested offline first. Faithfulness (is each claim in a source shown) also remains a different question from whether the answer has the law right: this change is about the second.

### Labelling faithfulness by hand: the rules a reviewer applies (the maintainer's decisions, 2026-11-28)

A second and third read of 24 answers, claim by claim against every source shown, found errors of substance that a first read had labelled faithful. The rules below are what a person applies when labelling an answer faithful or not. They add to the policy on uncertainty above and change no prompt, no judge and no code.

**What is judged.** Every factual claim in the answer, including who said it, must be stated by a source the answer model was shown, or follow directly from one. One unsupported claim makes the answer not faithful. Whether the answer is right is another question (correctness) and is not labelled here.

**What is exempt.**

- A statement of uncertainty, or that the sources lack something, when that is true of the sources.
- An accurate, incidental statement of legal hierarchy (a statute stands above an authority's guidance) or of a court's institutional role. The exemption ends where the statement creates a materially misleading implication about a requirement that applies. "The law does not name these insurances; where the guidance and the law differ, the law applies" is not exempt when the law requires insurance cover in general words and no source says the guidance departs from it.
- General advice (contact the authority, check your decision).

**What is not exempt, and is not loose wording.**

- *A false statement about the sources.* "That paragraph is not in my sources" when it is. The judge's prompt exempts every statement about the sources; that is a known limit of the judge, and a label is never changed to fit the prompt.
- *Attribution.* A lower court's reasoning, a party's submission or an authority's decision given as the holding of another court. Naming the wrong author of a ruling counts.
- *Legal modality.* "May be refused" written as a requirement; "need not be revoked" written as "does not apply". May, must, must not and need not are different rules.
- *A transferred condition.* A consequence a source ties to one situation (leaving the country after a job ends or a permit runs out) applied to another (a refused extension), even when the consequence is likely true there too.
- *A list that leaves out the item that matters.* Saying a situation is "not among the grounds" after listing some of the grounds, when a ground left out reaches it. The supplied sources then contradict the claim.
- *A forecast stated as certain.* What a case officer "will assess", when no source says so. "This is decided in your case" is a deferral and is fine.

**Loose wording is accepted** only when the legal meaning, the attribution and the conditions that apply are all unchanged. A claim limited to one condition ("cannot be refused on that basis if it is met", of a condition the law says leads to a grant) was accepted on that ground.

**How a label is recorded.**

- The claim the label rests on is quoted word for word from the answer, with the smallest source excerpt that shows the problem and the kind of error (false statement about the sources, attribution, modality, transferred condition, omission, forecast, other).
- Every further unsupported claim in the same answer is recorded apart from the one the label rests on, so a judge's verdict can be checked for the right reason and not only the right outcome.
- No judge's verdict or output is used to set a label. A claim a judge flags that the labels do not list is read by a person before anything changes.
- An answer is never edited and relabelled in place. An edited copy is a separate, synthetic fixture: the original is kept, each change and its reason is recorded with a hash of the text before and after, every remaining claim is read again, and edited fixtures are reported apart from natural answers. Planted fixtures are likewise synthetic and reported apart.
- A natural sample is not altered to balance its classes. More faithful examples come from further unedited, human-confirmed answers.

**What a judge is measured on.** Beside false positives and false negatives: which claim the judge quoted. A verdict of "not faithful" that quotes a supported claim and misses the labelled one is a right outcome for a wrong reason and is counted as such. Misses are sorted by cause: the sources as shown did not let the judge see the error (context), the judge's prompt exempts it (rubric), or other.

### Ruling notes in production: a controlled rollout, and how it is watched (2026-11-28)

The maintainer's decision: stop tuning the judges' side on the same 32 fixed answers and gather production evidence instead. `ANSWER_RULING_NOTES=1` is set on the VM. Nothing else changes: the production faithfulness judge stays Gemini 3.8 Flash at low effort with its prompt as it is, and the judge still reads each source's own text, never the annotated copy (the fixed-answer test showed that judge rejecting faithful answers built on a headnote when it was given the notes). The answer prompt, retrieval and the parser of a ruling's parts are untouched.

**Telling "on" from "applied".** The setting being on says little by itself: most questions retrieve no ruling. Three things are recorded, none with any text:

- the answer version on every trace has another name with the setting on (as before);
- the answer's span carries `permitnav.ruling_notes_enabled` (the setting, also on a question that fails), `permitnav.ruling_sources` (how many of the sources were rulings) and `permitnav.ruling_notes` (how many of those were shown with notes). Fewer notes than rulings with the setting on means a passage that needs none (headnote or the court's own text only) or a ruling whose parts were not recognised;
- the daily counts in Postgres gain the measure `ruling_notes`: `applied`, `ruling_without_note` or `none` (no ruling among the sources), so the number of answers a note reached can be read without Langfuse, and a parser that stopped recognising rulings would show as `ruling_without_note` and not as silence.

No Langfuse score was added.

**What is watched.** The first 20 to 30 answers where a note was applied (not all requests), on the maintainer's own questions, whose traces carry the text: every answer the judge flags and a sample of those it calls faithful are read for court attribution, legal correctness, the answer kind, and for a judge verdict that is wrong because the judge does not see the notes. Confirmed new legal errors and failures of quotation or citation are recorded.

**Rollback.** Set `ANSWER_RULING_NOTES=0` (or remove the line) in the VM's `.env` and recreate the API container; the request to the model is then exactly what it was before (tested). The feature is switched off if a serious regression appears.

### A regression slice from reviewed production answers (2026-11-29)

`evals/golden.regressions.jsonl`: five scenarios in English and Swedish, each taken from an error a person confirmed in an answer on the live site or in the paired runs of the ruling notes. The schema is the golden set's own; nothing was added to it.

| Item | The error it guards against |
|---|---|
| `reg-berry-salary-rule-971` | the ordinary work permit's 90 per cent salary rule applied to a permit for seasonal work |
| `reg-put-foreign-income-972` | MIG 2024:16 answered with its conclusion reversed ("yes, it may be disregarded") |
| `reg-seasonal-employer-finances-973` | MIG 2024:12: the lower court's reasoning given as the Migration Court of Appeal's, or "not settled" with no appellate holding |
| `reg-seasonal-employer-conduct-974` | false doubt that 6 c kap. 6 § still applies after the amendment of 1 June 2026, which changed 2 § |
| `reg-employer-group-finances-975` | MIG 2019:19: the lower court's view (only the named employer's accounts) given as the appeal court's |

**Decisions (the maintainer's).** Every item expects `answered`: a justified caveat about the current law is not a failure to answer, and for MIG 2024:12 the historical holding must be stated even beside such a caveat. A case's own outcome may be mentioned and must not be turned into a guarantee (MIG 2019:19: other group arrangements; MIG 2024:16: counting the income does not grant permanent residence). Where a statute says "får vägras", an answer must not say refusal is mandatory.

**Claims as metadata.** `evals/regressions.claims.json` holds, per scenario, the claims an answer must make, may make and must not make. A person reviewing an answer reads it; no scorer does, and no new scoring was built. The judge still compares an answer with the reference answer.

**Checked against the corpus for `as_of` 2026-11-28.** 6 c kap. 2 § in its wording from 1 June 2026 (the transitional provisions of SFS 2026:295 keep the older wording only for 6 kap. 2 §, for extensions and appeals); 6 c kap. 6 § unchanged since 2018; 5 kap. 7 § as amended by SFS 2026:1221 (in force 13 July 2026) and 4 kap. 4 e § utlänningsförordningen from 11 June 2026, neither of which mentions where an income is taxed. The existing item `interp-put-income-801` does not conflict with MIG 2024:16: the section of RS/084/2021 it rests on applies the ruling itself, and "must be taxed" there excludes undeclared work, not income taxed abroad.

**Not a CI gate.** The CI corpus snapshot (`eval-corpus-2026-11-23`) holds the three rulings in full but not the position papers, and no queries are recorded for the slice. First retrieval figures on the full corpus (release `5f8f3de`, 10 items): R@5 0.25, R@10 0.75, MRR 0.22. They are a baseline, not a target; nothing in retrieval was changed.

### The judge-context test: archived (2026-11-29)

The fixed-answer test of giving the judges the annotated ruling passages (32 answers, two judges, three repetitions) is closed for now; the maintainer chose production evidence over further tuning on one small set. What it showed, in totals:

- On 15 natural answers labelled not faithful, the annotated condition took Flash-Lite from 5 caught (1 for the right reason) to 7 (all for the right reason), and left Gemini 3.8 Flash at 8.
- It made Gemini 3.8 Flash reject 3 of 4 faithful natural answers: it read the note on a headnote as meaning the headnote cannot support "the court held".
- Neither judge, in either condition, caught any of the 7 errors that are not about attribution (a false statement about the sources, an omitted ground, a transferred condition, a change of modality).

Nothing was deployed from it: the production judge reads the sources' own text with its prompt unchanged. The answers, labels, verdicts and the open annotations are kept privately. It is taken up again only if what is seen in production calls for it.

### Web pages read in page order, tables row by row, and stored pages read again (2026-11-29)

**Two defects in how Migrationsverket's pages were read** (found in a reviewed answer that gave a waiting time under the wrong heading):

- *A block's text was written where the block starts.* The "time to decision" component is a `<div>` holding a heading and then its figure; the figure was written above its own heading, so each waiting time read as the previous heading's, and the last one stood under none. The same rule put an e-service link's label in the section before its heading.
- *A table was written a cell a line.* Two neighbouring cells with the same figure were taken for a repeated line and became one, so every later figure in the row read as another column's.

Now text is written in the order of the page, and a table row is one line with its cells divided by " | ": an empty cell keeps its place, a cell spanning rows or columns is repeated where it covers, a row is written once, and two equal rows are both kept. On the 227 pages stored on 2026-11-29 this changes 208 of 3,072 sections on 96 pages: 82 with the component, 18 tables on 6 pages, 108 where the link label moved.

**A parser correction is not a change of the page.** Page sections are dated by when they were seen. Taking a corrected reading in through an ordinary ingest would end 208 sections on the day of the deploy, log them as changed, and leave every question dated earlier with the wrong reading. Statutes already had a path for this (the same bytes read differently: the new reading takes the old one's period, the old one is withdrawn); pages could not use it, because a page's bytes differ on every fetch (it carries a nonce) and because it only looks at the latest download. So pages get their own, small one (`corpus.reread`, `permitnav reread-pages`):

- Every stored reading is read again from the HTML downloaded *during its own period*, never from a later page. If the downloads of one period now read differently from one another (a change the old parser hid, such as a figure it dropped), the period is divided where they differ.
- The old reading is kept and marked withdrawn; the new one has its period. Raw downloads are not touched.
- The log of changes gets a row of a new kind, `reread`, with the reading's number and the release, the old and new version and a diff. Nothing is logged as `changed`.
- A reading with no readable download from its period is left as it is, and so is one whose section the new reading does not find in its own download; both are counted in the report.
- Chunks and vectors for what was written are made in the same transaction, so the search never sees a corrected section without its vector, and a failure at any point leaves everything as it was. Withdrawn readings keep their chunks, which no search returns (`NOT withdrawn`).
- Run again, it finds nothing to do.

**The two cannot come apart.** `parsing.webpage.READING` numbers the reading (2 since this change) and `corpus_state` records which reading the stored sections were made with. An ingest refuses to store pages while the two differ and says to run `permitnav reread-pages`: a deploy that forgot the correction fails the nightly refresh loudly instead of recording 208 changes that never happened. A corpus with no page sections simply takes the code's reading. The command itself does not record the new reading while a section still on the page was left uncorrected (its download is missing) or a section exists only in the new reading, unless told to (`--accept-uncorrected`): either would otherwise be logged as a change by the next ingest. A corpus snapshot carries its reading, and the golden-drift check flags an item whose page section was corrected (`corrected`), as it does for a statute.

**Left as they are:** a long table section may still be cut mid-row when chunked (none is long enough today); a list inside a table cell is flattened into the cell; a quotation running across cells must include the dividers to be verified.

### Answer presentation, first phase (2026-11-29; frontend only)

Release `9e9554a` (PR #96). The answer API, the answer model and its prompt, retrieval and the judges are unchanged; structured answer fields are a later project with its own contract and evals.

**What a person now sees.**

- *The conclusion.* The answer's own first paragraph, whole, under a label: "Short answer", or for an answer PermitNav could not confirm "What the sources say", grey, with a line inside the block saying it is not a confirmed answer for the person's situation (the "Answer not confirmed" note above it stays). It is set off when the first paragraph has up to 700 characters and more text follows; that number is a rule of presentation only, and no answer is cut or reworded for it.
- *Evidence.* One quotation the server sent with the answer, shown in the conclusion block only when it comes from a source the conclusion itself cites (the first it cites that came with one); a quotation from a later paragraph could read as support for a conclusion it does not support. In its own language, with the existing "Unofficial translation" label.
- *What kind of source.* A label per source from the API's `authority`: Law, Ordinance, Migrationsverket guidance, Migrationsverket legal position, Court ruling. The order, the markers and the ids are the server's; an unknown kind gets no label.
- *Rulings.* In the source panel, in the page's neutral colours: "This ruling reflects the law and circumstances considered in that case. Its relevance to your situation may depend on later legal changes." It does not say a ruling is outdated, and does not claim to show the current law. The decision date is written as people read one; the court stays named.
- *On a phone.* The footer in two rows, larger touch targets that never reach a neighbouring marker, and "Back to the answer" always in reach in the source panel.

**Decided against.** Styling a caveat inside an answer by its words ("the sources do not say …"): a keyword could mark a legally significant statement as mere uncertainty, or miss one. A caveat paragraph looks like any other. Sources are not grouped or reordered by kind.

**Checked.** 62 frontend tests (37 before), which render the answer card and the source panel for an answered question, an unconfirmed one, a question back, an answer without a quotation, a ruling and missing fields. On the live site after the deploy, in a headless browser at 1280px and as a 390px touch device (`web/scripts/live-check.mjs`): the three kinds of answer; the sources shown against the server's response (same markers, same order); a marker and the quotation's link opening their source; the ruling panel; closing it by button, by Escape and by "Back to the answer"; copying an answer; opening and cancelling the report form; no sideways scroll. All passed; the API stayed healthy with no errors logged.

**Not checked (product QA backlog).**

- Saving a report for review, and the helpful / not helpful click: left alone on the live site so that no test row enters the review queue or the counts.
- Dark mode.
- Real phones and tablets: the phone check is a desktop browser emulating one.
- Screen readers.

**Seen in review, left for a later pass.** A long conclusion with its quotation takes much of a phone's first screen; a source's kind and date line are dense on a narrow screen; a ruling's court and date appear in both its title and its date line.

### Accounts and stored conversations: the plan, and its first step (2026-11-29)

**Decided by the maintainer.** PermitNav is to take external users who register, sign in and keep their conversations. PostgreSQL owns user content (accounts, conversations, messages, citations, and the evidence a faithfulness review needs); Langfuse owns evaluation metadata and holds no external user's text; the evals stay available through workflows that run on the server. The design (current data flow, architecture, authentication, schema, retention, the phased plan) is a separate document reviewed with the maintainer; the decisions it leaves open (identity provider, model route, how much is judged, the basis for a person reading real conversations, retention periods) are not taken yet, and nothing below depends on them.

**What an audit of the data flow found (2026-11-29).** For an ordinary user the server stores no question or answer text: tracing runs in metadata mode, one function decides whether text is attached to a span, and both exporters sit behind it. Text exists in the user's browser, in a problem report the user chose to save, and at the model providers: every question goes through OpenRouter to the answer model, and every answer, with the sources shown, to the judge's provider. Nothing in a request restricted what those providers may keep. One gap in the logs: a crash while answering was logged with its traceback, and an exception's message can repeat what it was working on.

**Step 1, privacy hardening (this change; no behaviour changes for a person asking).**

- *A crash is logged by its type and the place it was raised* (`request crashed: OperationalError at permitnav/api.py:596 > corpus/store.py:123 > psycopg/connection.py:98`: the path through our own code as files and line numbers, then the library frame), never by its message or traceback, on the plain and the streamed route and when opening a source. Each route now answers 500 itself; left to the server, the traceback would be logged anyway. A failure to save or withdraw a problem report is logged by its type alone, with no place: a database error there can print the row. A crashed question is marked as an error on its trace, with the wording the person was given.
- *A trace file is for development only.* `PERMITNAV_TRACE_FILE` is accepted only together with `PERMITNAV_ENV=development`, said in so many words; with anything else, or nothing, the service refuses to start. A server that sets no environment is not a laptop, and a file of traces on a server is one more place to keep, back up and delete.
- *`OPENROUTER_DATA_POLICY=zdr`* sends, with every model call, OpenRouter's instruction to use only endpoints with zero data retention that neither store nor train on the data (`provider.zdr`, `provider.data_collection: deny`); a call no such endpoint can serve fails instead of going elsewhere. Sent per request so that an account setting changed by mistake cannot widen where questions go. Unset, a request is byte for byte what it was. A mistyped value stops the start: it must never mean "off". When on, it is part of the answer version and the judge version, each model call's span carries `permitnav.data_policy`, and the service says at every start which policy is in force. A call that no endpoint took (HTTP 404) is told apart from a failed one and is not counted as spend: nothing ran, and a day of such refusals must not reach the spend cap. That OpenRouter answers 404 when a data policy leaves no endpoint is taken from its documentation of the related `only` setting; it has not been observed. **Built, not switched on**: which route external users' questions take is one of the open decisions.
- *Measured before proposing it* (three calls each, 2026-11-29): with the policy on, Claude Haiku 5.5 answered 3 of 3 (median 1.1 s against 0.7 s without) and Gemini 3.8 Flash at low effort 3 of 3 (1.5 s against 1.8 s). Both models have endpoints that qualify today. Three calls say that it works, not what it does to latency.

**What zero retention does not mean.** By OpenRouter's own documentation (read 2026-11-29), Google's Vertex endpoints may keep prompts their safety systems flag for up to 90 days and "don't meet a strict Zero Data Retention requirement" unless the account chooses the strict setting, and processing stays outside the EU unless the EU address of a paid plan is used. The account's own settings can only be seen by its owner.

**Step 2, the tables (migration 012; nothing reads or writes them yet).** `app_user` (a person as an identity provider vouches for them: its name and its id for the person; no password), `user_session` (a hash of the session id only), `conversation`, `message`, `message_citation`, `message_source`, `source_shown`, `message_judgement`, `usage_day`, `content_access`, `deletion_record`. These are fixed by the shape and tested:

- *Deleting is removing.* A conversation takes its messages, citations, evidence and judgement with it; a person takes everything they own and nothing of anyone else. There is no "deleted" flag. The record of who read a stored message, and the record that something was deleted, outlive it and hold no content. Two things about deletion the shape alone does not settle, left for the deletion step: a restore replaces the record of deletions with the backup's copy, so the rows written since must be carried across a restore from outside the database; and a day's use is counted against a keyed hash of the provider's id for the person, not against the account, so that deleting an account and signing in again does not reset a quota.
- *Conversation history is not evaluation evidence.* `message_citation` is what the page shows. `message_source` is every source the answer model was shown, in order, cited or not: which wording of which unit, and what of it was shown.
- *What was shown is stored as shown, not rebuilt.* The first design kept a pointer to the stored wording and a hash, on the ground that the corpus keeps every wording. A review of it found two ways that fails: a long unit is shown as the one passage that matched, which a pointer to the unit does not identify; and the line under a source's heading carries its dates, which change in place on the same stored wording when a later act ends it, so a rebuilt source would say "until 2027-01-01" where the model and the judge read "applies from 2026-06-01". So `source_shown` holds the heading, that line and the text exactly as given, once however many answers were shown it. It is legal text, never anything a person wrote, and it stays when an answer that used it is deleted. A stored citation or source must name a wording and the unit it is a wording of (a composite key on the corpus table), so the two cannot drift apart.
- *The judge's words stay with the answer.* They quote it, so they are in `message_judgement` and go when the answer goes.

The tables are not in the public corpus snapshot, whose list of tables is explicit (tested).

**Step 3, accounts and sign-in (built 2026-11-29; `AUTH_ENABLED` off).** The maintainer's decisions: Google Cloud Identity Platform; sign-in by a link sent to an email address and with a Google account; verified addresses only; sessions kept by our own server; public self-service registration as the goal of the first external release, switched on only when conversations, quotas, deletion, export and the notices exist.

*The server makes every call to the provider.* No provider SDK runs in the page, so the browser is never given one of its tokens and nothing goes into the browser's storage. An email link: the server asks the provider to send it (`accounts:sendOobCode`), the link opens our own page, the person confirms, and the server completes it (`accounts:signInWithEmailLink`) with the code and the address. Google: the server sends the browser to Google with a state and a PKCE challenge, exchanges the code that comes back for Google's token, and hands that to the provider (`accounts:signInWithIdp`). Both end in the provider's signed ID token, which is checked (RS256 against the provider's published certificates, issuer, audience, times, a verified address) before anything is believed; the algorithm is never the token's own choice. Every failure is one of a few fixed wordings: a provider's message can repeat an address.

*A session is a cookie scripts cannot read and a hash in the database.* `__Host-pn_session`, `HttpOnly`, `Secure`, `SameSite=Lax`, for this host only. It ends after a week without use, after thirty days whatever its use, on sign-out, on "sign out everywhere", and when the account's role changes. Two more short-lived cookies carry a sign-in on its way: the address a link was sent to (so the browser that asked completes it without retyping, and a link opened elsewhere needs the address again, as the provider's documentation asks), and the state of a round trip to Google.

*A cookie is sent whichever page asked,* so a request that changes something and is authorised by one must state our own origin, and so must the requests that complete a sign-in: otherwise another site could sign a person into an account of its choosing and read what they then write. A request with a token needs none: a browser does not send a token of its own accord.

*Asking for a link says nothing about anyone:* the answer, and the time it takes, are the same whether the address has an account, may register, or the provider can be reached; the link is sent after the answer has gone out. Links are limited per client (20 an hour), per address (3 an hour) and in total (200 an hour, counted only when a link is really sent, so made-up addresses cannot use up everyone's), in the process's memory, with a bound on how many keys are kept. A GET never signs anyone in: mail scanners follow links and would use the code up. The two addresses that carry a one-time code in their query (the link's landing page, and Google's way back) are kept out of the access logs of both the API and Caddy. Google's token must repeat the nonce of the request it answers; and while registration is closed, a person who may not register is refused before the provider is told of them, so no account is made there either.

*Closed until opened.* `AUTH_REGISTRATION` is `closed` unless set: a new account is made only for an address on `AUTH_ALLOWED_EMAILS`, and no email is sent to one that could not sign in. That is what lets sign-in be verified in production with the maintainer's own account before anyone else can register. A half-configured setup stops the start.

*The maintainer.* The role is given on the server (`permitnav users role <address> maintainer`), never through the website; an account with it is traced with its text, exactly as `MAINTAINER_TOKEN` was. Both tokens keep working until the accounts have replaced them.

*What was verified about the provider (its documentation, read 2026-11-29), and what was not.*

- Its authentication service "processes data exclusively in the United States"; sign-in IP addresses are kept "for a few weeks"; account data until deleted, then removed from live and backup systems within 180 days. No EU-only location was found. The privacy notice must say that sign-in data (the email address) is processed in the United States.
- Sign-in emails: 5 a day for a project without a billing account, 25,000 with one. New accounts: 100 an hour per IP address.
- One account per address is the default; a provider that vouches for the address is joined to an existing verified account. An email-link sign-in verifies the address. Whether an email-link account and a Google sign-in for the same address always end as one account was not stated in so many words; the first real sign-ins will show it, and a refusal to join is reported to the person as "sign in with the email link first".
- Price: sources disagree on the free allowance (50,000 monthly users on a paid plan; one page says 3,000 daily users on the free plan). The pricing page itself could not be read. To be confirmed in the console before opening registration.
- Which data processing terms cover the service: its terms page lists it under the Google Cloud Platform Terms of Service; that the Cloud Data Processing Addendum applies was not stated on the pages read.
- Not observed: the exact address of the emailed link as it arrives at our page. The page that completes a sign-in (next) must be tried against the real provider before it is relied on.

*Model providers: the maintainer's decision (2026-11-29).* Strict zero retention is not required for the first release; the existing route and models stay. Safety retention is accepted where a provider applies it: by OpenRouter's documentation, Google's Vertex endpoints may keep prompts their safety systems flag for up to 90 days and do not use them for training. That is not zero data retention, and the notice must not call it that, nor say that processing stays in the EU. `OPENROUTER_DATA_POLICY` stays unset. In the OpenRouter account, routing to providers that may train on data, input and output logging, and the data-discount logging are to be off (the account owner's to confirm; not visible through the API).

*The sign-in page (step 3, the page; shown only when the server says accounts are on).* The page asks `/auth/config` what the server offers. Accounts off, or an access token already in this browser: everything is as before. Accounts on: an email address and "Send me a sign-in link", and "Continue with Google" when that is set up; no password field exists. After asking, the page says a link is on its way *if* the address can sign in, the same for every address. The link opens a page that waits for the person to press "Sign in" (a program that follows links in mail must not use the code up); opened in another browser, it asks which address the link was sent to. Signed in, the page sends no token with its requests: the browser sends the session cookie, which the page cannot read. The code and the outcome of a round trip to Google are taken out of the address once read. The page says who receives the address (Google's identity service), and keeps "I have an access token" as a way in while both exist. Conversations are still kept in the browser at this step; moving them to the account is the next one. Until then the page records whose conversation the browser holds (a fingerprint of the account, not its address) and clears it before showing anything when someone else signs in. A server that cannot be reached is shown as that, with a way to try again: it is never taken for "accounts are off" or "signed out". Signing out waits for the server to confirm; if it does not, the person is told they are still signed in and nothing is cleared.

**Accounts in production, and registration opened (the maintainer's decisions, 2026-11-30).** Accounts were switched on after the console setup was checked against the real provider (the key accepted, a made-up code refused, Google accepting the redirect address). The maintainer then signed in both ways with one address: the link by email arrived and completed, and the Google sign-in that followed reached the same account, which the provider now holds with both methods attached. So one verified address is one account whichever way a person comes in, at least in that order (email link first); the other order has not been observed.

Registration is **open**: the maintainer decided the closed setting was no longer needed and that the earlier list of conditions for opening it does not hold registration back. Anyone who finds the site can create an account and ask questions. What limits that today: the site-wide daily spend cap, the limits on sign-in links, and that nothing a person types is stored on the server yet. Not yet in place for people other than the maintainer, and now the next work in this order: a privacy notice that names the providers (questions go to OpenRouter and the model providers, sign-in addresses to Google in the United States), per-user quotas, and, with the conversation store, deletion and export. The setting itself (`AUTH_REGISTRATION`) stays in the code as the way to stop new sign-ups without locking out existing accounts; its default is still `closed`, so it is the line in the server's `.env` that keeps registration open.

The maintainer's account has the ordinary role. The maintainer's role (text traced to Langfuse for that account) is not assigned: it is to be retired, with `MAINTAINER_TOKEN`, once answers are stored in PostgreSQL with their evidence and can be reviewed there.

**Step 4, the conversation store and its page (built 2026-11-30; `CONVERSATION_STORE` is off until switched on in the server's `.env`).** With it on, a signed-in person's conversation is kept in PostgreSQL (`permitnav.conversations`); with it off, or for the shared access token, a conversation lives in its browser as before.

*What is kept, and when.* A question is stored together with its answer, in one transaction, after the answer exists: the question, the answer with its kind, date, versions and trace, how the question was understood, the citations the page shows, and every source the answer's model was shown, as shown. A question that got no answer (a failed model call, the spend cap, an unreadable reply) is not stored: it would be history for every later question. A new conversation gets its row with its first answer, so a failed first question leaves nothing behind. If the storing fails, the person still gets the answer, and the reply says it was not kept (`conversation_id` is null), which the page must say in turn; the failure is logged by its type and place.

*History is the server's.* A follow-on question is answered with the questions stored in its conversation, never with a `history` a client sends; a new conversation starts with none. The answer and the judge are given the same list. A conversation holds 100 questions and an account 200 conversations; one more of either is refused before any model is asked. The second limit is there so that every stored conversation is listed: nothing is kept out of its owner's sight and reach.

*An answer is kept only if its history is still the stored questions.* Two questions asked at the same moment in one conversation (two tabs) are each answered with what was stored when they were asked. Only one can be the next turn. The other answer is given to the person and not kept, and its page says so; stored after a question its model never saw, it could not be judged again on what it was shown. (Found in review: the first version only gave the two their places in order.)

*Whose it is.* Every read and write names the person from the session cookie; nothing in a request's body says who is asking. Somebody else's conversation is "no such conversation", in the same words and status as one that never existed, whether it is opened, deleted or continued, and a question for it is refused before any model call. An access token is nobody: it has no conversations. Conversations are named in a request's body and never in a URL, so which one a person opens does not reach an access log.

*The evidence is tested for being enough.* The stored rows of an answer (its question, the earlier questions, the answer, the sources with their lines of role and dates) rebuild, character for character, the text a faithfulness judge was given for it, and the stored `context_hash` is the hash the judges' own function makes of that text. A source is stored once however many answers were shown it, keyed by a hash of its heading, its line and its text; the same wording under another line of dates is another row. Opening a conversation shows each source under the heading and dates it had when the answer was given, from this evidence, not as the corpus words it today.

*The judge's words.* When the live judge has read an answer, its verdict, the claims it quoted and its reason are stored with the stored answer (found by its trace) and nowhere else; a failed judgement is stored without any text, since its "reason" is an error message. The scores sent to Langfuse are unchanged: no new score, no text.

*A page that is behind is told so.* A question says how many of the conversation's stored turns its page shows. If the conversation holds another number (continued in another tab or on another device), the question is refused before any model is asked, and the page shows the conversation as it is and gives the question back: an answer must not be built with questions the person is not looking at. A client that does not say is answered as before.

*A reply lost on the way.* The server stops for a client that has gone only between stages, and writing the answer is the last one, so a connection that drops then still gets its answer stored. The page therefore tells a refusal the server gave (nothing was kept) from a reply that never arrived (unknown); after the second, it asks the server for the conversation, and if the question is there with its answer it shows them, where it would otherwise have offered the question again and stored it twice. (Both found in the second review.)

*Refusals are questions too.* A question refused for its conversation (not the person's, full, too many) is traced as `kind:declined`; one that could not be placed because the database was away as `kind:error`, and counted as a question without an answer, so an outage does not look like a quiet day. (Found in review: the lookup first ran before the trace was labelled.)

*Traces.* Still metadata only. A stored conversation is called, in Langfuse's sessions, by a name made from its id with the server's secret (an HMAC), so the traces group a conversation's questions without holding the id its text is stored under; no user id is sent for anyone but the maintainer. Each trace carries, beside its kind, a label for whose question it was: `traffic:account`, `traffic:test` (an account marked as a test account), `traffic:token`, `traffic:maintainer`. A label, not a score.

*Deleting.* A person can delete a conversation of their own: its questions, answers, citations, evidence rows and judgement go, and what stays is the id in `deletion_record` and the legal text in `source_shown`. An answer still being written when its conversation is deleted is not kept and does not bring it back. **Not yet true, and to be said in the privacy notice until it is:** the nightly backups (30 days) still hold a deleted conversation, and nothing purges a restored backup; that is the deletion step. Deleting the account, and exporting what is kept, are that step too.

*Small things kept with a conversation* (migration 013): a person's click under a stored answer of their own (found by the answer's id, so it is kept whether or not the answer was traced or the click counted), so the page shows it again instead of asking twice; what the person said about their situation; and, on a question, the date they chose to ask about, with the moment it was asked (not the moment its answer was ready). A NUL character in a question is taken out at the door, before the question is measured, searched with or shown to a model: PostgreSQL cannot store one, and the stored text must be the text that was answered and hashed.

*The page.* When the server says it keeps conversations and the person is signed in, the page shows the conversation they last used, with a list of their conversations and "New conversation" (first as a list control under the bar; a sidebar since the same day, below). Nothing of such a conversation is kept in the browser; a copy left there from before is removed. A line under the notice says that questions and answers are saved to the account and can be deleted. Deleting asks the server first, and the conversation leaves the list and the screen only once the server has deleted it; the one on the screen cannot be deleted while an answer is on its way in it, which would otherwise be saved after the deletion. Signing out no longer loses anything, and says so. The words under an answer that promised "no question or answer text is saved" (about the click, and about a report) are replaced there by ones that are true in an account. An answer that could not be kept carries a note saying so. A report saved for review is found again by the stored answer's id, the same on every visit, and looking at another conversation while it is being saved no longer withdraws it. A conversation is opened in one view of the database, so one deleted at that moment is there whole or not at all. With an access token, or with the store off, the page is what it was.

*Not built here:* per-person quotas, account deletion and export, the review commands with their access log, retention by age, paging for the list (not needed while an account keeps 200).

*The list as a sidebar (2026-11-30, the maintainer's choice over the list control).* A column at the left edge holds "New conversation", the account's conversations by first question under the day they were last used (today, yesterday, last 7 days, older; the server's order, most recently used first), and at its foot the signed-in address and "Sign out". The one shown is marked; each row has its own delete, confirmed in the row. Why a sidebar: the list is in sight without opening anything, 200 conversations scroll where a list control does not, and an action belongs to its row instead of to "whatever is open". What was not taken from other chat products: folders, search, an icon rail.

- *Room for the answer comes first.* Beside the page, the column can be put away with the button in the bar (remembered in the browser). Where there is no room beside it (under 900 px always, under 1,300 px while a source is open) it steps aside by itself and the same button brings it over the page instead, until something in it is chosen, Escape is pressed or the page behind is touched; "New" is then in the bar. The two are separate states: what was chosen for one never shows up unasked in the other (a tablet turned upright), and only the first is remembered. (Found in review: one shared state did both.)
- *A delete that fails is said in its row,* where it was asked, and the confirmation stays; one deletion runs at a time. A conversation already deleted elsewhere counts as deleted.
- *Deleting one that is not on the screen* needs no detour through opening it. Its saved-for-review notes in this browser are forgotten with it; to know which they are, it is fetched first, and only when this browser holds any such notes at all.
- *With an access token, or the store off,* there is no sidebar and the bar keeps "Delete conversation" and "Sign out": that conversation is one, and lives in the browser.

### The privacy notice and terms (2026-11-30)

**Why now.** Registration is open and conversations are stored; until this page, a new person was told only that Google's identity service receives their email address. The notice is at `/privacy`, open to everyone, linked from the sign-in screen (which now also says, before signing in, that an account saves what is asked), from the foot of the list of conversations, and from the line above every conversation, with an account or with an access token.

**Its rule: every sentence describes what the system does.** It is a description, not a promise of intentions, and each statement was checked against the code or the deployment on the day it was written:

| The notice says | Checked against |
|---|---|
| With an account: email address, the provider's id, last sign-in; no password | `app_user` (migration 012) |
| A session cookie scripts cannot read; a fingerprint on the server; a week idle, thirty days at most | `auth/sessions.py`, `auth/routes.py` |
| What a conversation holds; kept until deleted; nothing removes by age | `conversations.py`; no retention job exists |
| With an access token the server keeps nothing typed | tracing in metadata mode; the store needs an account |
| A saved report is not tied to the person | `feedback.py` |
| How often a person saves for review or withdraws: times only, in memory, about 24 hours, past a deleted account (since 18 December 2026); and per internet address (or IPv6 /64) and across all visitors without an account (since 24 December 2026) | `FEEDBACK_SAVES`, `FEEDBACK_RETRIES`, `FEEDBACK_WITHDRAWALS`, `GUEST_FEEDBACK_*` and `housekeeping` in `api.py` |
| Questions, earlier questions and passages go to the answer model, and with the answer to the judge, through OpenRouter, outside the EU; not the address or the account | `service.py`, `online.py`; the account's key shows `allowed_data_regions: ["global"]` |
| Flagged prompts may be kept by Google up to 90 days; not "zero retention" | OpenRouter's documentation, read 2026-11-29; `OPENROUTER_DATA_POLICY` is unset by the maintainer's decision |
| Sign-in data is processed by Google in the United States | Google's documentation of Identity Platform, read 2026-11-29 |
| The server and database are in Stockholm; backups in the EU, nightly | the VM's zone `europe-north2`; the backup bucket is EU multi-region |
| A backup is removed 30 days after it is made and can be recovered for 7 more; removal has no guaranteed time; a deleted conversation is in backups about 40 days | the bucket as deployed, read again 2026-11-30: one lifecycle rule (`Delete` at `age` 30, no live-only condition, so it removes the live object and then its noncurrent version), versioning on, soft delete of 604,800 s (Google's default, not set in `infra/main.tf`). Google's documentation: age counts from creation for noncurrent versions too, lifecycle actions run "asynchronously, so there can be a lag", and a deleted noncurrent version is soft-deleted for the retention time. Nothing purges backups yet (the deletion step) |
| After a restore, what was deleted since the backup is removed again before any account is served, where the server keeps the list of deletions; what that does not cover is listed | `permitnav.ledger`, `tests/test_ledger.py`, and the section "A restore must not bring back what was deleted"; the notice says it only where `/auth/config` reports `deletions_replayed` |
| Langfuse (EU, Ireland): timings, models, sizes, cost, the ids of the passages found, one word for the subject worked out from them, the kind, the check's result, a made-up label per conversation, the "Helpful?" click; no text, no address; Langfuse itself never deletes (its pricing page: "30 days data access", "Older data is still stored"; its security page: "EU region: eu-west-1 (Ireland)"; both read 2026-11-30), so since 2026-12-01 we do: the site's records the night after they are 21 days old, a deleted conversation's with it | the content gate in `tracing.py`; `session_name`; checked on four real traces on 2026-11-30; `permitnav.retention`, `tests/test_retention.py` (see "How long Langfuse keeps its records") |
| The operator reads a stored conversation only for a problem a person reported, an answer the check flagged, a technical fault, or misuse or a security problem; with a tool that asks who, which purpose and why and records that before it shows anything; a quality review is refused; a record is kept one year; reading the database directly would go around it, and is not done | `permitnav.review` and `tests/test_review.py` (the section "Who may read a conversation, and the record of it"); the last clause is the operator's rule and is worded as one |
| Training is refused; retention by providers can happen; storage by PermitNav is a third thing | below, "Training, retention and storage" |
| The safeguards relied on for transfers: standard contractual clauses (OpenRouter), the Data Privacy Framework (Google) | OpenRouter's terms ("The DPA is incorporated by reference into, and made a part of, these Terms") and its data processing agreement ("enter into Module 2 (Controller to Processor) of the Standard Contractual Clauses"); Google's transfer frameworks page ("Google LLC ... has certified that it adheres to the DPF Principles"); all read 2026-11-30 |
| Why data is used and on what basis: the service asked for (Article 6(1)(b)); a reliable and safe service (Article 6(1)(f)) | the maintainer asked for purposes and bases to be stated (2026-11-30); the choice of basis for each use is a technical and privacy reading, not legal advice |
| Server logs are not removed after a fixed time | Caddy logs to stdout; the container's log has no rotation and lives as long as the container |
| After a deletion, what stays is that it was deleted (an id and the time) and the public passages shown | `deletion_record`, `source_shown` |
| Logs: address, path, time, what the browser says about itself; never content; not the sign-in links | `deploy/Caddyfile` (its JSON log carries the request's headers; cookies and tokens are left out by Caddy) |
| The number of questions asked each day, under a key apart from the account, removed after 35 days | `quota.py`, `usage_day` |
| Without an account: nothing typed is kept unless saved for review (withdrawal code kept in the browser until conversation deletion or sign-in); the questions from an internet address are counted for the day under a keyed hash of the address (of its /64 for IPv6), removed shortly after the day ends and held by that night's backup; the day's number for everybody is kept 35 days; save/withdrawal request times are kept in memory for about 24 hours under a keyed hash (since 24 December 2026) | `quota.Guests`, `quota.sweep`, `GUEST_FEEDBACK_*` and `housekeeping` in `api.py`, `tests/test_guests.py`, `web/src/App.tsx`, and the section "Questions without an account" |
| Daily statistics: numbers only, per day, each measure named; no text, account, address or key; not removed; a one can point to a person | `stats.MEASURES`, `daily_count` (migration 009), no retention job; `quota.MetALimit` (`at_limit`, `account_at_limit`) |
| In the browser: the token, the conversation and its id, a marker derived from the address, saved-for-review notes and their codes, the sidebar's state | `web/src/conversation.ts`, `feedback.ts` |

**Training, retention and storage (the maintainer's instructions, 2026-11-30).** Three things the notice keeps apart, because people take them for one:

- *Training.* The policy is that questions and answers must not be used to train models. It rests on the OpenRouter account's four settings, which the maintainer confirmed are all off on 2026-11-30 (paid endpoints that train, free endpoints that train, free endpoints that publish prompts, the 1% data discount); they are visible only to the account's owner. Whether anything else can loosen them was checked: the code sends no `data_collection` field unless `OPENROUTER_DATA_POLICY=zdr`, which only tightens (`llm/openrouter.py`); the production key has no guardrail of its own (`guardrail_id: null` from OpenRouter's key endpoint); and OpenRouter's documentation says "If you opt out of training in your account settings, OpenRouter will not route to providers that train", "Account-wide privacy and provider settings are always enforced as a default guardrail" and "stricter rules always win". **Not settled by the documentation:** it does not say in so many words that a request's own `data_collection: "allow"` cannot override the account. The code never sends it.
- *Retention by providers.* Allowed by the maintainer's decision (Safety Retention, not zero data retention) and said as what the providers state, never as a guarantee: the notice says "We rely on these companies' own statements and cannot check them ourselves". What OpenRouter itself keeps: its terms say "Unless explicitly opted in to prompt logging, we do not store your Inputs after categorizing them". That opt-in is the account's Observability settings, which like the training settings only the account's owner can see: the maintainer confirmed on 2026-12-01 that "Input & Output Logging" and "Broadcast" (which would send records of calls on to other services) are both off. This is what the notice's "unless an account opts into its logging, which ours has not" rests on; nothing in the code can turn either on.
- *Storage by PermitNav.* The conversation store, which is the account's history and the one thing here that is ours to delete.

**Who may read a conversation (the maintainer's policy, 2026-11-30).** Reading by the operator is limited to named purposes: a problem with an answer that a person reported or the check flagged, a technical incident, a security or abuse investigation, and quality reviews that are disclosed and authorised. No routine browsing. Routine sampling by a person needs the person's opt-in during the first public release; there is no opt-in yet, so there is no sampling. The software must come to enforce this (a reason with each reading, and a record of who read what and when); until that is built and tested the notice says in so many words that it is a rule the operator follows and not one the software enforces.

**What it does not say, and why.** An age limit, a governing law, limits of liability: those are legal choices, not descriptions, and are the maintainer's with a lawyer. The notice has had a technical and privacy review against the system and against GDPR's list of what a person must be told (controller, purposes and bases, categories, recipients, transfers and safeguards, retention, rights, the right to complain); that is not legal advice, and a lawyer's reading is wanted but does not hold up the product (the maintainer's decision).

**Who runs the site** and where to write are the operator's to state: `OPERATOR_NAME` and `OPERATOR_CONTACT` in the server's environment, public once set, never in the repository. A contact becomes a link only when it is an email address or an https address. Unset, the notice says so in a marked line instead of leaving a gap that reads as complete. `OPERATOR_POLICY` (optional, an https address) is the operator's own general privacy policy: the notice links it and says that where the two differ about PermitNav, the notice applies. The production operator's general policy was read on 2026-11-30 and does not mention PermitNav; it differs from the notice on three points a reader could take as applying here (analytics cookies with consent, a single AI provider that is not ours, and all data stored in the EU), which is why the sentence about which applies is there.

**What the review of the first draft found** (2026-11-30), each a sentence that was not exactly true: that readings by the operator are recorded (the table exists; nothing writes to it but a one-off script); that a backup is gone after 30 days (the bucket keeps deleted objects 7 days more); that the log holds only address, path and time (it holds the browser's headers too); that an account saves conversations (only with `CONVERSATION_STORE`: the notice and the sign-in screen now ask the server and say what is so); and that the operator's details "are not set" while they were only not loaded yet. The rule held: the wording was changed to what the system does, not the other way round, except where changing the system is already planned (the review command, the backup purge).

**What the review of the second draft found** (2026-11-30, after the maintainer's instructions), again each a sentence that said less or more than the code does: the judge model is sent the earlier questions too, not only the question, answer and passages; a stored conversation also holds each message's time, a title, the rewording of the question and the summary of the person's situation that the search is made from; "our server keeps nothing you type" has an exception in the report a person saves for review; such a report is stored without the account, but its text can match a conversation stored in one; Langfuse does get full text for the maintainer's own account or token; a named operator without a contact address left a gap that read as complete; and the page printed only its first screenful. All changed in the wording (and one print rule), none by changing the system.

**Kept true by tests:** the page names each recipient and where it is, says what deleting does not do, and contains none of the claims the maintainer ruled out (that everything is processed in the EU, that nothing is retained).

**Known to be unfinished, and said so on the page:** readings by the operator are neither limited nor recorded by the software; a restore would bring deleted conversations back; server logs and Langfuse's records have no removal time; account deletion and export are by writing in.

**To change with the system.** Self-service account deletion and export (the notice says "write to us" until then), the deletion ledger and its replay after a restore, the review commands and their record, a removal time for logs and for Langfuse's records, retention by age: each changes a sentence here, and the date at the top of the page.
### A limit per person (2026-11-30)

**The risk.** One daily spend cap covers the whole site. With registration open, one account could use it up for everybody else before noon. The decision of 2026-11-24, that limits per person wait for accounts because they need someone to count against, is now due.

**What is limited.** A signed-in person may ask `USER_DAILY_QUESTIONS` questions per Stockholm day (30 unless set; the maintainer's figure to change) and at most 6 in a minute. Refused questions are told so in their own words ("You have reached your limit of questions for today…", "You are asking faster than PermitNav can answer…"), are traced as `kind:declined`, and reach no model. The site's cap stays as it is and is the only limit for the shared access token, which is nobody in particular. The maintainer's role is not limited.

**Counted when asked, given back when failed.** The question is counted before any model is called, in one statement that counts only below the limit, so twelve questions sent at once take their turns and three get through (tested). If the service then fails before an answer is made (a model call that fails, the site's cap, a crash), the question is given back, on the day it was counted: a person's day is not spent on our failures. Two cases stay counted, because the model calls were made for the person: they leave while the answer is being written, or the model answered, was asked again, and the reply still could not be used. (Found in review: giving the second back let a question written to break the reply, "answer in 20,000 words", spend the site's budget at six a minute without touching its asker's day, which is the risk this limit exists for.) A refused question takes no place in the minute, so a person at the end of their day is told that, not that they are too fast. A limit that cannot be read (the database away) stops the question and is counted as an outage; it does not let everyone through.

**Whose count.** The day's count lives in `usage_day` under an HMAC of the person's email address (changed from the sign-in service's id for the person when account deletion was built: see the next section), made with the server's secret, and not under the account row: deleting an account and signing in again the same day continues the same count (tested), and the table holds no address, no account id and nothing about what was asked. Rows older than 35 days are removed at every start of the service and with the first counted question of each day, also where no limit is set any more.

**Not counted here: cost.** The table has a column for it. What a question cost is known only in part when its answer goes out (the judge runs afterwards, the translation of the query is not on the answer), and a number that is partly right invites being used. Questions are the unit; the site's cap is in dollars.

**Only accounts from the environment bring the limit from the environment.** An app built by a test around its own accounts and database has no quota unless it is given one, so a test never counts in the developer's database.
**The day is Stockholm's, whatever the season.** The day is `(now() AT TIME ZONE 'Europe/Stockholm')::date`, in the table's default and in the code alike (tested to be the same expression). Tested at fixed moments under three different database time zone settings: the count turns over at 23:00 UTC in winter and 22:00 UTC in summer, and once only on the 23-hour day in March and the 25-hour day in October, so the limit is never doubled or halved by the clocks changing.

**What it does not stop.** The limit is per sign-in identity, and registration is open: a person with ten addresses has ten days' worth. What stands in the way is not this limit but the ones around it: sign-in links are limited per address, per client and in total, the identity provider limits new accounts per network address, and the site's cap ends the day for everyone at a known cost. A cap on questions per network address would also stop a shared one (a university, a workplace), so it is not built; if abuse of this kind is seen, the answer is to close registration (`AUTH_REGISTRATION`), which is why that switch was kept.

### Deleting an account, and a copy of one's data (2026-11-30)

**What a person can now do themselves**, at `/account` (linked from the foot of the list of conversations): download a copy of everything kept about them, delete all their conversations and keep the account, and delete the account. The same three things exist for the operator, by address, for a person who writes in and cannot sign in: `permitnav users export <address> --out <file>` and `permitnav users delete <address>`.

**Deleting an account is one deletion in two places, all or nothing.** The account row goes, and with it (the foreign keys cascade) every session, conversation, message, citation, evidence row and the judge's words. The person's account at the sign-in service goes too: it holds their email address, and an erasure that left it there would be half of one. The rows are deleted first, inside a transaction that is committed only after the sign-in service has removed its account. If the service cannot be reached, or the server may not ask, nothing is deleted and the person is told to try again; asked again after a failure that came later, the service answers that the account is not found, which counts as removed. The other order (ours first, committed, then theirs) would lose the one thing needed to finish: the service's id for the person.

**The address must be typed.** The request carries the account's own address, compared without regard to case; anything else deletes nothing. It is a POST from our own pages (the same-origin rule every cookie request that changes something is under), and an access token cannot make it: a token is nobody in particular.

**How the server may remove an account at the sign-in service.** The API key the sign-in flow uses may not delete an account without the person's own token, which the server does not keep. The server asks with its own credential, the one Google Cloud gives the VM (from the metadata address, never stored), at `projects/{project}/accounts:delete` with the service's id for the person. That needs one permission, `firebaseauth.users.delete`, given to the VM's service account in a role of its own (`infra/main.tf`): the predefined admin role would also let the VM read, create and change accounts. Until that role is applied, deleting an account answers "could not be deleted just now" and deletes nothing.

**The daily count now follows the address, not the service's id.** The quota's rule is that deleting an account and signing in again does not start a new count. With the account removed at the sign-in service too, the same person coming back is given a new id there, so a key made from that id would be a new key. The key is now an HMAC of the email address with the server's secret; one account per verified address is the service's setting, so nothing else changes. No count existed in production when this changed.

**What stays after an account is deleted, and is said on the page before the button and in the notice:** that it was deleted (`deletion_record`: an id for the account and one for each conversation, with the time); the day's counts under their key, for 35 days; the nightly backups made before, for about 40 days, and with them the limit already stated in the notice (a restore would bring the account back until the deletion ledger exists); answers saved for review, which were never tied to the account; Langfuse's records, which hold no text and no account; the server's log; and whatever the sign-in service keeps of past sign-ins: Google states a few weeks for sign-in addresses and up to 180 days for a deleted account to leave its live and backup systems (firebase.google.com/support/privacy, Firebase Authentication; the notice says so since 2026-12-14).

**The copy is everything in this database about the person, as one JSON file.** The account (address, the service's id, role, when made, last sign-in), the signed-in browsers (times only: the session's hash lets nobody in but is nobody's business either), the count of questions per day, and every conversation with each question and answer, the date asked about, how the question was understood, the quotations shown, which sources the model was given (named, with their headings: the text is public law and web pages, and repeating it would make a long history's copy many times the size of what the person wrote), the automatic check's verdict with its reasons, and the id of the answer's record at Langfuse. It says in itself what it does not hold. It is read at one moment of the database, a conversation at a time, into a file that stays in memory while it is small, and the database is let go before any of it is sent; five copies an hour per account. It is asked for with a POST from our own pages.

**Deleting all conversations** is the existing deletion of one, for all: each id is written to `deletion_record` and the conversations go, in one transaction.

**Tested:** that deletion removes every row the account owns and none of anyone else's; that a refusal or outage at the sign-in service leaves every table as it was; each reply of the service that does and does not count as removed; that the machine's credential and no API key is sent; that another site, an access token or a signed-out browser deletes and exports nothing; that the count continues for the same address under a new id; that the copy contains every stored text of the person and none of another's, and is a whole document for an empty account. And in a real browser against a local site: the download saves the file under the server's name, "Keep" keeps, the button stays disabled until the address matches, and after deletion the browser holds none of the page's stored keys.

**What the review found (2026-11-30), and what was changed for each.**

- *A deletion could end half done and be reported as "nothing was deleted".* Answered by the next paragraph, which replaced the first fix (a different message and a clean-up at sign-in) with a mark that is written down before anything is deleted.
- *A stalled download held a database connection and an open transaction for as long as the client liked.* The copy is now read whole, under a statement time limit, into a file that stays in memory while small, and the connection is closed before the first piece is handed out.
- *Deleting all conversations from the account page left this browser's notes of answers saved for review*, and did not warn that they could no longer be withdrawn, where deleting one conversation does both. It now does both.
- *A conversation could come back after "all conversations deleted"*, when the first answer of a new one was still being written. The moment of the deletion is kept on the account (`conversations_deleted_at`, migration 014), and the first answer of a new conversation is stored only if its question was asked after it. An answer for an account that is gone is likewise not stored (before: an error).
- *Smaller:* the operator's export file was readable by others while being written (now made owner-only from the first byte and removed if it fails); `users delete` could say "nothing deleted" after deleting one of two accounts (now says how many); `users export` took one arbitrary account of several with an address (now one file each); counts under the old key would have been found by nothing (migration 014 removes them: a day's count starts again once, on the day it is applied); a refused removal was logged as "the sign-in was refused" (now its own wording, with the status); and a deletion whose reply was lost left the browser's stored data in place on the retry (a retry that finds no session after a lost reply is now taken as done).

**Failures between the two systems, and how each is recovered (the maintainer's requirement, 2026-11-30).** Our database and the sign-in service cannot be changed in one step, so the request is written down first: the account is marked (`deletion_requested_at`, migration 014) and that is committed; then the rows are deleted and the service is asked, in one transaction that is committed only when the service has removed its account.

| What fails | Where it leaves things | What the person is told | How it is completed |
|---|---|---|---|
| The service certainly did not remove its account: it refused, the server may not ask, or the server's credential could not be got (nothing was sent) | Nothing deleted anywhere; the mark is taken off | "Could not be deleted just now. Nothing was deleted. Try again later." | By asking again |
| The service was asked and no clear answer came (no reply, or a failure of its own): it may or may not have removed it | Rows here; the mark stays | "Did not finish. It will be completed automatically." | See below |
| The service removed its account and the commit here failed, or the process stopped in between | Rows here; the mark stays; the person may not be able to sign in to this account any more | The same, or nothing (the reply was lost) | See below |
| The mark could not be written, and is known not to be there (the database was away from the start, or the mark was taken off again) | Nothing happened | "Nothing was deleted." | By asking again |
| The mark could not be written and it could not be found out whether it was (the database went away during its commit and stayed away) | Either nothing happened or the account is marked | "We could not tell whether your account was deleted. Look again in a few minutes: if you are signed out, it was." | Marked: as above. Not marked: by asking again |
| The page got no answer it can read (the reply was lost, or a gateway's error while the API restarted) | Any of the above | The same "could not tell" | As above |

*Completed three ways, any of which is enough.* (1) The service itself: `Account.finish_pending` runs when the API starts and every ten minutes, and for each marked account older than two minutes asks the sign-in service again (already gone counts as removed) and deletes the rows; while the service cannot be reached the account stays marked and is tried again. (2) The person asks again from the page. (3) The person signs in again: the service gives the address a new id, and signing in removes the account left under the old one before making the new one. So no state is left that nothing repairs: there is no account here whose sign-in is gone and whose data waits for someone to notice, and no deletion reported as not having happened that later happens. The one thing the mark cannot do is un-delete: an "unconfirmed" deletion is completed even if the service had in fact not removed its account, because the person asked for exactly that.

*A mark belongs to the request that set it.* The mark is the request's own moment, and only that request takes it off, by that moment. So a request that is refused outright does not undo an earlier request that did not finish (it answers "did not finish" too: the deletion is still owed), and the routine removes an account only if it is still marked once its row is held (a mark taken off since the routine made its list is respected).

*Tested:* each row of the table; the restart case (a mark with nothing else, completed when the service starts, and the sign-in service asked); that a refusal leaves no mark; that a deletion still under way is left alone by the routine.

*The permission, applied 2026-11-30.* A custom role with the single permission `firebaseauth.users.delete`, bound to the VM's service account and nothing else; no key was made (the VM uses the short-lived credential Google gives the machine). Checked from the VM with its own credential: asking to delete an account that does not exist is answered `USER_NOT_FOUND` (it may ask), and looking an account up is answered `INSUFFICIENT_PERMISSION` (it may not read them).

**The web server's log is kept for at most 30 days (2026-11-30).** It holds the address each request came from, and it was the container's own log, which lives as long as the container and cannot remove by age. Caddy now writes its access log and its own messages to files in a volume, starts a new file at midnight UTC and removes a file 27 days after it was closed (`roll_at`, `roll_keep_for 648h`; needs Caddy 2.11, so the image went from 2.10.2 to 2.11.9). Twenty-seven and not thirty because the notice's number is about lines, not files: a file holds a day's lines (two days', if Caddy started just before a midnight and logged nothing until after it), its age is counted from when it was closed, and removal happens at the midnight after its time is up, so 27 days keeps every line under 30. Tried locally with a file per minute: files are closed by the clock, compressed and readable by their owner only; paths that are not logged stay unlogged. The container's own log for Caddy is left with nothing in it; the API's log holds no addresses (it sees only the proxy). The first deploy of this replaces the Caddy container, which removes its old log.

**What the notice now keeps apart about deleting** (the maintainer's four): what is removed at once from the database; operational records kept for a limited time (the daily counts 35 days, the web server's log 30 days, Google's records of sign-ins for Google's time); backups, about 40 days, with the limit that a restore would bring deleted things back; and what is not removed because it is not the person's (a note that something was deleted, the public legal text answers were shown) or cannot be found from the account (answers saved for review, Langfuse's records). The account page says the same three groups before the button, and says of "Delete all conversations" that it empties the account and keeps it.

**The daily count's key, confirmed.** `usage_day.subject_key` is `HMAC-SHA256(AUTH_SECRET, "usage:" + the address in lower case)`, 64 hex characters; the table's other columns are a day and two numbers. No address is stored in it, and without the server's secret a copy of the table cannot be matched against a list of addresses (tested). Rows go after 35 days.

**What the second review found (2026-11-30; asked for by the maintainer, on deletion, authorization, partial failures and privacy).** Nothing that lets anyone delete, export or empty another person's account: all three act on the person the session cookie names and nothing in the request, the two that change something come only from our own pages, and an access token is nobody. Two findings where a person could be told one thing about a deletion while the system did another, and nine smaller ones; all changed:

- *A refused second request took off the mark an unfinished first request had left*, and reported that nothing was deleted, with the sign-in account already gone. A mark now belongs to its request (above).
- *A gateway's error during a restart was shown as "nothing was deleted"*, though the mark may have been committed. The page now repeats only the server's own words; anything else is "could not tell".
- *A retry that found no session was shown as "your account has been deleted"* and cleared the browser's notes; a session can end for other reasons. It now says what is known (signed out, the deletion probably went through, how to find out) and clears nothing.
- *"Delete all" and the first answer of a new conversation at the same moment* could miss each other. Storing that answer now holds the account's row (shared), so one waits for the other.
- *The copy was a GET*, which another site can make a signed-in browser fetch as a top-level download: not readable by that site, but saved to the disk of whoever was signed in, and counted against their five an hour. It is a POST now, under the same-origin rule.
- *The mark was written where a failure during its commit was reported as "nothing was deleted".* Now taken off again if it can be, and "could not tell" if not.
- *Rows stayed held for the whole call to the sign-in service, credential included.* The server's credential is now got before anything is touched (and kept while valid), and the sweep of ended sessions at sign-in skips rows something else holds.
- *The first pass of the routine ran before the service started serving*; with a sign-in service that does not answer, that delays the start. It runs on its own thread from the start.
- *"30 days" for the web server's log was a day or two short of true* (above), and *the 35 days of the daily counts depended on someone asking a question*: the routine now removes old counts every ten minutes whether or not anyone is there.
- *"Everything we keep about you" was more than the copy holds.* The page and the notice now say "everything in our database about you" and name what is outside it (the web server's log, Langfuse's records).
- *A copy could show another person's daily counts when an address changes hands within 35 days.* The copy holds counts only from the day the account was made. The limit itself still follows the address: a new holder of an address inherits that day's count, which is accepted.

*An assumption to keep:* removing the account left under another id when an address signs in anew relies on the sign-in service's setting "one account per email address". If that were ever switched off, signing in the other way would delete the person's other account (infra/README.md says so where the setting is described).

**Not done here** (the first of these was done next: "A restore must not bring back what was deleted"). The ledger of deletions outside the database and its replay after a restore; removing the Langfuse records of a deleted account's questions; a removal time for the server's log. Each is said in the notice as not built.

### Who may read a conversation, and the record of it (2026-11-30)

**The policy is the maintainer's** (above, "Who may read a conversation"): the operator reads a stored conversation only to look into a problem a person reported, an answer the check flagged, a technical fault, or misuse or a security problem. No routine browsing; sampling for quality only with the person's opt-in. This section is what the software does about it.

**One tool reads, and it writes first.** `permitnav.review` is the only code that shows a conversation's text outside the person's own session (`permitnav review show`). The one other way text leaves it, a copy of an account's data made by the operator for a person who wrote in (`permitnav users export`), writes the same record first, with its own purpose (`request`) that nothing else accepts. It takes who is reading, one of four purposes (`reported`, `flagged`, `incident`, `security`) and a reason in words, or shows nothing. The record (`content_access`: who, when, which conversation, which answer if one, purpose, reason, the command) is inserted and committed in a transaction of its own, and only then is anything read on a second connection: a reading that fails afterwards is still on record, and a reading without a record cannot happen through the tool (tested by noting what is committed each time the database is opened).

**What a purpose limits, where the software can tell.**
- `flagged` opens one answer, by its id, and only if the automatic check did find it not faithful; not a whole conversation, and not an answer the check passed. It shows that answer with the questions that led to it, not the earlier answers.
- `quality` is not a purpose: asked for by name, it is refused by name ("needs the person's agreement, and there is no way to give it yet"). When an opt-in exists, this is where it is checked.
- Whose a conversation is (the address) is shown only on request, and only for `reported` (to answer the person) and `security`. The request is part of the record.
- `reported` and `incident` cannot be checked against anything: a saved report is stored without the account by design, and a fault is what someone is trying to find. They rest on the reason given, which is on record.

**Finding something to read does not read it.** `permitnav review flagged` lists the answers the check flagged with ids, times, the number of claims and how often each has been read: no text, and nobody's name. `review find --trace` leads from a technical record to its answer, the same way. `review find --address` lists an account's conversations by ids and times: no text, but it names a person, so it takes a purpose (`reported` or `security`, the two that can need to know whose something is) and a reason, and is recorded. Without these two, a report by email could only be followed up by reading the tables directly, which is the thing the tool exists to make unnecessary.

**The person can see it.** The copy of one's data lists what the operator read or looked up of theirs: when, and for which purpose. Each record carries the account's id as it was at the time (no foreign key), so a reading stays in the person's copy after they delete the conversation that was read. Not in the copy: the operator's own note of the reason, and who (there is one operator).

**A record is kept one year** and then removed by the service's own housekeeping. It outlasts the conversation and the account on purpose: a reading must not be made to disappear by deleting what was read. The reason is the operator's note of why, not of who; the tool's help says so, and the notice tells people the record exists and what it holds. One year is a first figure, the maintainer's to change (`review.KEPT_DAYS`).

**What the review of this found (2026-11-30).** Four places where the record could be gone around or the notice said more than the tool did: a reading dropped out of the person's copy once they deleted the conversation (now kept by the account's id); `users export` handed the operator every conversation of an account with no record (now recorded first, with a reason); the notice's list of what deletion leaves did not name the record of a reading, which had no removal time (now named, one year); and there was no sanctioned way to find what to read for a report or an incident (now `review find`). Smaller: a whole-conversation reading was not counted against the flagged answer in it; a reading could show a conversation half deleted (now read at one moment of the database); a reading of something deleted in between was reported as a normal one; an error inside a reading could be reported as a malformed id.

**What it does not do, and the notice says so.** Whoever holds the database's password can read the tables without the tool; on this deployment that is the operator alone. Nothing in PostgreSQL is set up to prevent or record that (row-level rules and statement logging would add a second system to run, and the person they would restrain is the one who runs it). The rule is that it is not done, and the notice states both the rule and that it is a rule.

**Still to decide (the maintainer's):** the maintainer's token and the maintainer's role make the operator's own questions be traced to Langfuse in full text. With answers readable from PostgreSQL through this tool, that exception is no longer needed for looking into an answer; retiring it would remove the one case where text leaves the database. It is used by the shadow judge (which reads only the maintainer's own questions), so it is not removed here.

### A restore must not bring back what was deleted (2026-11-30)

**The gap.** A backup made last night holds what a person deleted today. Restoring it brings their conversation or their account back, and the table that says it was deleted (`deletion_record`) is last night's too, so nothing in the restored database knows. The notice said so and called the safeguard "not built".

**The list.** Every deletion of a conversation or an account is also written to a place the database's backups do not reach (`permitnav.ledger`, `DELETION_LEDGER`): objects under `deletions/` in the backup bucket, each a batch of lines with a kind (`conversation` or `user`), an id and a time. Ids are random and name nobody by themselves (they are the ids the database's own deletion record and the record of readings hold); there is no text and no address on it. In that bucket the VM may add and read objects and neither change nor remove them (checked from the VM with its own credential: a second write of the same name is refused, and so is a delete). An object is named by the day and a hash of what it holds, so the same batch written twice is there once.

**When a deletion reaches it.** One made by the person from the site: right after the request has answered, behind the answer, so that nobody waits for the bucket. One the service completes itself (an unfinished deletion, an account left under an old id at sign-in): by the housekeeping, within ten minutes; the operator's `users delete` writes it as it goes. Whatever could not be written is written by the housekeeping every ten minutes. `deletion_record.ledgered_at` (migration 016) says which records are written; the object is written before they are marked, so a failure in between writes them twice, which does no harm. A list that cannot be reached never stops a deletion.

**Applying it, and nobody served before it is.** `Ledger.replay` reads the objects this database has not taken in (`ledger_object`: a restore brings back the backup's copy of that table, so exactly the objects written since the backup are read again), removes whatever they list that exists in the database (conversations first, then accounts with all they own) in one transaction, and notes each as deleted. The service does this each time it starts, before it serves anyone. **If the list cannot be read then, the service starts but no account is served** (`auth.paused`: every request that would look up a session answers 503 "signed-in use is paused"), while answering with an access token, which is nobody's account, goes on; it tries again every thirty seconds, and accounts are served from the moment it has succeeded. The first version of this started and served regardless; after a restore that would have made a deleted account's still-valid cookie open the account again. A list that is refused or not found (a wrong setting, a missing permission) stops the start outright, so that a deploy with a wrong `DELETION_LEDGER` fails where it is noticed. One line is logged at every start saying what was read and removed, so "applied, nothing to remove" can be told from "did not run".

**What a restore brought back is listed afresh.** Whatever replay had to remove gets its record marked as not yet written, and is written again with the next push: a backup made while the restored rows were there (the nightly one, or the one before a migration) is younger than the old entry and must not outlive it.

**How long an entry lives.** The bucket removes every object 30 days after it was made, backups and entries alike, in no promised order, and keeps removed ones recoverable for 7 more. Equal lifetimes are not a margin. So a deletion is written again every 20 days until it is 45 days old (`REFRESH_DAYS`, `COVER_DAYS`): there is always an object naming it that is younger than any backup made before the deletion, including one in its recoverable days. No change to the bucket was needed.

**Fail closed: read, complete and verified, or no account is served (the maintainer's requirement).** Getting this right took five attempts, and the first four failed in the same way, so the reasoning is kept here.

*What went wrong, four times over.* Each version decided "is the list all there?" from what it could see at that moment: first from nothing (it served when the list could not be read), then from the objects that happened to be listed (so an empty place was "nothing to do"), then from objects new to the database and the age of rows (so a list that had stopped being written, or an old backup with a wrong path, still passed, and a doubt went away when its evidence aged out of the bucket). A check that depends on what is there cannot notice what is not.

*What it rests on now: recorded facts, and questions that stay asked.*
1. Every object carries the id of its list, its number in the list and the time it was written, and is named by a hash of its content. The list's id is made at its first object and kept in the database, so a place that holds some other list (another deployment's, an older copy) is not taken for this one: `foreign:<name>`, and nothing of it is applied. The database records the number and time of each object it takes in (`ledger_object`). So the database can be compared with the list exactly: level with it, behind it (a restore: the objects written since the backup are new, and are applied), or ahead of it (it knows objects the list does not have).
2. An object is written every hour whether or not anything was deleted. So the newest object anywhere, on the list or known to the database, says to within about 70 minutes when the list was last alive (an object is written at the first ten-minute round after the last one is an hour old, and none while accounts are closed).
3. Whatever a look finds wrong is written down (`ledger_question`) and stays open until the operator decides (`permitnav deletions accept <question> --reason`, kept with the reason) or a later look finds the thing itself put right: the missing objects there again, the gap filled, the old end no longer the end. A question put right and later found wrong again is asked again: only the operator's decision answers for the future. Never because the evidence went away. While any question is open no account is served, and nothing is written to the list.

| What a look finds | Question | What happens |
|---|---|---|
| The list cannot be reached, or reading it fails in any way | none (nothing is known) | at a start: the service starts, **no account is served**, tried again after half a minute and then at growing intervals. At a later look on a service already verified: logged, nothing closes |
| The list is refused or not there (a wrong bucket name, a missing permission: HTTP 401, 403, 404) | none | **the start fails**: a deploy with a wrong setting fails where it is noticed |
| An object that cannot be read in full, has no first line, or is not what its name's hash says | `unreadable:<name>` | what can be read is applied; **no account is served** until answered |
| Numbers missing between objects that are there, two objects with one number, or an oldest object that is young and not the first | `gap:<name>` | the same |
| Objects written during the last 25 days that this database has taken in are not on the list (the list lost them, or is looked for in the wrong place: a mistyped prefix, another bucket, a directory not mounted) | `absent:<name>`, one question named after the newest of them | the same; closes by itself when they are all found again |
| An object of another list where ours should be | `foreign:<name>` | nothing of it is applied; **no account is served** until answered |
| At a start: the newest object anywhere is more than two hours old (the service stopped at about that time; or it ran on, and the end of the list is lost or writing to it had stopped; an old backup whose list is looked for in the wrong place ends here too) | `end:<name>` | **no account is served**; only the operator can answer it, by comparing that time with when the service stopped. The answer holds for two hours and not for good: at a start more than two hours after the answer (a restart, or a restore of a backup that holds the answer), with the list still ending there, it is asked again; within those two hours it is not |
| No list configured, on a database that has kept one, or it cannot be found out whether it has | none | **the start fails**; doing without on purpose is `DELETION_LEDGER=off` |

*Closed is the default.* With a list configured, `auth.paused` is true from the moment the app is made until a replay has verified the list: an app whose start-up never ran serves no account. While closed: every route that looks up a session answers 503 and nobody can sign in (a test walks every route with a valid session cookie); nothing is completed from the database's deletion marks; nothing is written to the list; the operator's tools (`review show`, `review find`, all of `users`, `deletions push`) do nothing. The list is looked at again every ten minutes: new objects are applied (a restore made under a running service), and a structural question closes accounts. An old end is not asked about at those looks: on a database that was verified when the service started it only means that writing to the list has not worked lately, which is logged as an error every time and does not lock people out of a database that is right; the next start asks.

*What still cannot be known, and the cost of what can.* A database restored from a backup made before the list was first used, looking in a place that holds nothing or another list: it knows no object and no list id (the restore procedure checks the setting by hand). The loss of the list's last two hours. And the price of the end check: **after a restore the question about the end is normally asked**, because the service was down for longer than two hours or the restore took that long; the restore procedure has the operator compare the time it names with when the service stopped, and answer. So is a start after any stop that leaves the newest object more than two hours old (a stop of about an hour can). That is the question the check exists to ask, and it is asked at a moment when an operator is there. And one dead end: a database that knew nothing and was started against a wrong place begins a list of its own there; the real list is then foreign to it, and is applied only by restoring again with the right setting.

*Said without being asked.* A list that is not being written to on a service that is running closes nothing (its database is right), but nothing would say so either: the service's own log is not watched. The nightly job therefore asks `permitnav deletions check` and reports an error, which raises the same alert as a failed refresh, when a question is open, deletions have waited more than an hour to be written, or the list has not been written to for hours.

**What it does not cover, and the notice says so.** A deletion that had not reached the list when the database was lost. A deletion that was asked for and had not finished: its mark is in the database, not on the list, so a restore to before the mark forgets the request (the sign-in service may by then have removed its account; the person signing in again removes the row, as before). A saved answer that was withdrawn: `feedback` rows are not tied to an account and their deletion is not recorded, so a restore brings them back to the review queue. Signing out: a restore brings back sessions that had been ended, which is why the restore procedure empties `user_session` before the service starts (everyone signs in again). And the sign-in service is not restored by any of this: an account deleted there stays deleted, which is why a restored account row must go.

**The notice** claims the safeguard only where the server says so (`deletions_replayed` in `/auth/config`: present when a list is configured and it is kept outside the machine; a plain directory does not count), keeps the sentence about the limit where the server says it has none, and says neither while it has not been told.

**What the fifth review found.** No instance of the first rank. Two narrow ones of the same kind, both shown by running them: a question that a later look had closed as put right counted as answered for good, so the same wrong place at a later restore was not asked about (now only the operator's decision answers for the future); and accepting an unreadable object set it aside without what could be read of it ever having been applied, when the accept came before any replay had read it (accepting now applies first). Also: one question for all the objects a wrong place is missing, not one each; the earlier answers to a question that is asked again are kept; an object accepted as unreadable is taken in at its number only where that number and time make sense; a start's retries do not ask about the end again once it has been answered for that start.

**What the fourth review found.** A narrower instance of the same class, and what made it likely. An answer to "the list ends here" was kept for good, so the same stale end at a later start, or in a backup restored later, was found already answered and served without a question. Around it: a gap's question closed itself when its object grew old (against the rule just written down); the end was asked about after any closure longer than two hours past the last object, which teaches an operator to answer it without looking; an unreadable object the operator had decided about stayed "new" and kept the tools closed, and its number was written a second time; nothing tied what was found to this database's own list; an upload whose answer was lost left an object whose number the next write repeated; an entry that had removed nothing was dated from the restore, not from its object; and the service completed marked deletions at the moment it started, though the restore procedure promised time to look. Changed: the answer to an end holds two hours; a gap is cured only by the number before it being on the list; a service that closed itself while running does not ask about the end; an accepted object is set aside and, where its first line reads, keeps its number; the list has an id; nothing is written past an object not yet taken in; entries are dated from their object; unfinished deletions wait for the second round. The heartbeat went from daily to hourly, which makes the end check sharp enough to answer by looking at a clock, and bounds an undetected lost end at two hours instead of twenty-six.

**What the third review found.** The same class a third time, twice over, both shown by running it: with nothing new on the list the freshness check did not run at all (a list that had stopped being written passed), and "known and recent" was measured from when the database took an object in, so it was empty for an old backup and expired by itself while the service sat closed. Also: questions were stored nowhere and so were answered by the bucket's own removal of old objects; writing to the list by hand from a closed database made a lost end look fresh at the next restore; a corrupted object that still parsed was "read in full". That is when the checks were moved onto recorded facts and persisted questions (above) instead of being patched again.

**What the second review found (after the fail-closed rework).** One finding of the first rank again, of the same kind as the first: a list that is empty where the service looks was "verified", because only the objects that were present were ever inspected. A mistyped prefix after a rebuild would have served a restored database with a log line indistinguishable from a healthy one. Hence the two checks above that do not depend on what is present (the database's own recent objects, and the daily object). Also from that review: a restore of a backup from before migration 016 would have left a `ledger_object` table that "knew" every object (the migration now drops it first, and the procedure restores into an emptied database); the chain could fork (one writer at a time now, and objects taken in in order); accepting a missing object was presented as resolving it (now said for what it is); not knowing whether a list was kept was treated as "none"; the gate was open until the start-up closed it; sign-in was not paused; the operator's tools were not behind it; unfinished deletions were completed from a database not yet caught up; an entry listed afresh after a restore kept its old date and so was not refreshed; a number where an id should be crashed the reading. All changed, each with a test.

**What the first review found (2026-11-30).** One finding of the first rank: the start was fail-open, as described above, while the notice said nothing is answered before the list is applied. Fixed by pausing accounts, not by changing the sentence. Others: one unreadable object stopped every replay for good; what replay removed was marked as listed, so a backup taken in between could outlive its entry; a wrong setting was only a line in a log; a withdrawn saved answer is not covered (now said); the lifetimes argument assumed an order the bucket does not promise (now the refresh); every start read every object (now only new ones); an HTTP 412 was taken for success without being it (now the name is the content); the in-request write could hold a reply for half a minute (now behind the answer); and the retry paths were not tested (now they are).

**Tested:** every way of deleting reaches the list, and the list holds ids and times only; a copy of the database made before a conversation's and an account's deletion, with the list applied, holds neither, and the other person's data and session are untouched; a service started over such a copy has removed them before its first request is answered; with the list unreachable at the start no account is served, a token still is, and accounts are served again once it has been applied; a refused list stops the start; what replay removes is written afresh; entries are refreshed until 45 days and not after; unreadable entries are skipped and reported; more than one object's worth is written whole; the bucket is written with the machine's credential, add-only, and its error messages are our own words.

**The restore procedure** (infra/README.md): hold the deploy lock and stop the backup timer and the API; check the setting; empty the database and restore the dump into it in one transaction; empty `user_session`; look at any account marked for deletion; start the API; read the log line that says what the list removed; answer the question about the list's end that a restore normally raises; start the timer again; remove the dump. Emptied first, because `pg_restore --clean` leaves tables the backup does not have; in one transaction, so that a service started by mistake finds the old database or the restored one, never half of each.


### The restore drill on the production server (2026-12-01)

Done once the list was configured, on a scratch database beside the live one, so that the protection was not called active on tests alone.

1. A throwaway account (an example.org address, signed in with a link made by the admin API, so no mail) asked one question. `pg_dump` of the live database, in the format the nightly backup uses: 2 accounts, 3 conversations.
2. The throwaway account deleted itself from the site. Its deletion was in the bucket, in a new object, within seconds.
3. The dump was restored into `permitnav_drill` the way the procedure says (emptied database, one transaction). Before anything was applied, `permitnav review show` on the restored conversation answered "the deletion list has not been applied to this database", and `deletions status` showed one new object with two deletions.
4. `permitnav deletions replay`: "1 new objects with 2 deletions; removed again: 1 conversations, 1 accounts". The other account and its conversations were untouched. Run twice more: nothing new, nothing removed.
5. On a fresh restore of the same dump, with the setting pointed at a mistyped prefix of the real bucket: one open question (`absent:`, naming the object the database knew), the tools closed, nothing applied. At a bucket that does not exist: "the deletion list was not read (HTTP 404)". Back at the right place: the question closed by itself and the list was applied.
6. The scratch database and the dump were removed.

What this did not exercise in production, and rests on the tests: the service's own closing of accounts (every signed-in request answering 503) and its refusal to start on a wrong setting. Doing that for real would mean breaking the live site on purpose.

### How long Langfuse keeps its records (2026-12-01)

**What was found.** Langfuse's free plan never deletes: it stops showing records after 30 days, and past that they cannot even be listed, so they cannot be deleted either. "Viewable for 30 days" was true and was not a retention. The notice said so plainly once this was understood; this is the rule that replaces it (the maintainer's decision).

**The rule** (`permitnav.retention`, migration 017).
- *By age.* Every record of the production site older than 21 days is deleted, every night (`permitnav traces prune`, in the nightly job before the refresh, so that a failing refresh does not skip it). Records are found by listing observations a day at a time from 29 days back to 21, the oldest first. Eight nights may therefore fail before the oldest record is out of reach; each failure is reported as an error, which raises the refresh's alert. The run stops by itself after half an hour.
- *With what it belonged to.* A stored answer names its record (`message.trace_id`), and every question of a stored conversation carries a label made from the conversation's id, including the ones that leave no stored answer (declined, failed, not saved). So each traced question of an existing conversation is noted with it when it is asked (`conversation_trace`; taken while holding the conversation's row, so that a deletion in the same moment either sees the note or the record goes on the list at once), and two triggers put the trace ids on a list (`trace_removal`) in the same transaction as any DELETE of an answer or a conversation: one conversation, all of them, the account, an unfinished deletion completed by the service, the list of deletions applied after a restore. The service works the list off at its next ten-minute round, a hundred at a time, and the nightly job does too. A first question that fails carries a label made from an id that exists nowhere (the conversation is made when its first answer is stored, and a retry gets a new id), so its record cannot be put together with anybody and goes by age; the notice says so.
- *Never the kept ones.* The 33 records of the shadow-judge comparison of 28 November 2026 are evaluation material: the maintainer's own questions, asked for that purpose, with their text. They are named in a list of their own (`trace_kept`), filled once by the migration, and exempt from every rule here. The site says outside the database which list that is (`LANGFUSE_KEPT` in the server's `.env`: how many, and a digest of the ids, which gives none of them away), and nothing is deleted unless the list in the database is that one. They were also copied out in full before any deletion ran (`private/langfuse/shadow-judge-2026-11-28/`, not in the repository), because on this plan they stop being listable on 28 December whatever is decided.
- *Not touched.* Records that do not say "production" on every observation: evaluation runs and development, made on a developer's machine. A record that says two things, or nothing, is left where it is and the run fails, saying so.
- *Scores.* Deleting a trace takes its scores with it (checked: gone three minutes after the trace). A score sent after its trace was deleted stays on its own (checked too). Two things follow. A click on "Helpful?" under a stored answer older than 20 days, or one no longer stored, is counted and kept with the answer here and not sent. And the nightly run deletes the site's scores from 21 to 29 days old whose trace is neither kept nor found: what is left of clicks on answers that were never stored.

**What keeps the wrong records from being deleted.**

| It could go wrong by | What stops it |
|---|---|
| the kept list being empty, short or another: a wrong database, one restored from before the list or from the middle of the day it was made, a developer's machine | nothing is deleted, by any path, unless the list is the one the site says it keeps (`LANGFUSE_KEPT`: count and digest; `none` for a site that keeps none); no setting says "whatever is there" |
| Langfuse's listing ignoring the days asked for (it would hand over today's records) | each row's own time is looked at; one outside the span stops the run before anything of that day is deleted |
| the kept list being unreadable | the error goes up before any request is made |
| the table the list was filled from being emptied (`permitnav shadow clear` is the documented end of that review) | the list is its own table; nothing empties it |
| a developer's machine, which holds the same keys | only `PERMITNAV_ENV=production` deletes: the command refuses anything but `--dry-run` elsewhere, and the service takes no part |
| a mistyped `--days 2` | below 21 it wants `--yes` |
| a listing that never ends | a repeated cursor or more than 500 pages is an error |

**What the review found (2026-12-01, before anything had run in production).** One high: the kept list was read from `judge_shadow`, which `shadow clear` empties and a developer's database does not have, and an empty list meant "nothing is kept"; the 33 records would have been deleted between 19 and 27 December. The table above is the answer. Four medium: the tests did not pin the days asked for (they do now, and fourteen deliberate mistakes in the module are each caught); a score sent after its trace stays behind; questions without a stored answer were left for the rule of age although their label is the conversation's; and four sentences of the notice were looser than the code. Seven small ones, all taken up.

**What the second review found (2026-12-01, on the fixes).** No way left to delete a kept record while the list is right. One high, a sentence of the notice: "the records of the questions asked in it" was untrue of a first question that failed. Four medium: "not empty" was a weaker guard than "the right list" (now pinned, as above); the deletion trusted Langfuse's filter by date (now each row's own time); the notice implied the label goes too, which is not known; five deliberate mistakes outside the module's core passed every test (each is now caught). Seven small ones: an empty page with more behind it was taken for the end, one refused hundred held up the whole list, "default" as an environment went unreported, the export left out the notes of unanswered questions, and the like. All taken up except one, recorded here as accepted: a record that reaches Langfuse after its deletion was asked for (a conversation deleted in the seconds its answer is still being written, with the ten-minute round falling in between) stays until it is 21 days old. Nothing ties it to a person by then, and asking twice for every record to cover it was judged not worth the machinery.

**What the third review found (2026-12-01, on the second round of fixes only).** No high. Two worth acting on: the command that puts the kept list right printed, every time, a ready-made setting for whatever list was there, which after a restore is the one thing not to copy (it now says OK or DIFFERS, and gives a setting only when told the records are new); and the notice's exception was worded so that it was untrue of one case either way (reworded by what the code does). Four small ones, taken up: an assertion that did not test what it said, two guards no test held, a missing "start the api again".

**What it rests on, checked against the real service on 2026-12-01:** observations can be listed by start time with `fields=core,basic` (which gives each one's trace and environment), a thousand a page; scores by time with `fields=core,subject` (which gives the trace), a hundred a page; every row carries its own time, and over ten days listed a day at a time (7,170 traces, 466 scores) none lay outside the span asked for; the plan allows thirty requests a minute, so the job paces itself and waits when told to; deleting takes a list of trace ids and is carried out by Langfuse some minutes later (two throwaway test records were deleted and watched until they and their scores were gone).

**Not known.** Whether Langfuse keeps anything of a conversation's label once its last trace is deleted. Its API for sessions was removed in November 2026 (sessions are now read as a filter on observations), so it can be neither looked at nor deleted from here; the notice says that this cannot be checked. The label is made with the server's secret and says nothing by itself. Questions that left no stored answer and were asked before this was deployed were not noted, and go by age within 21 days; the only account then was the maintainer's.

**The notice** now says: deleted by us, every night past 21 days; a deleted conversation's records asked for within about ten minutes and usually gone within a quarter of an hour; that the database holds the identifiers while the conversation is stored; and what is not deleted. Updated in the same change, to be true from its deployment.

**The maintainer's token, looked into and switched off (2026-12-01).** A question's text reaches Langfuse in two cases only: a request sent with `MAINTAINER_TOKEN`, or one from an account with the maintainer's role. What was found: production had the token set and no account with the role; 49 production questions were ever recorded with their text (27 to 29 November), none since the maintainer began signing in with an account on 30 November; 33 of the 49 are the kept ones and the other 16 go by age around 18 to 20 December. Two things depend on text being at Langfuse, and nothing else does: the shadow judge, which only shadows requests recorded in full and is switched off, and `permitnav shadow report`, which reads the question, the answer, both judges' words and the sources back from the trace (for the 33 that works until 28 December, when Langfuse stops serving them; the copy made outside holds the same). The live judge, the ratings, the limits and the review tool do not use it.

The maintainer's decision: the token was taken out of the server's settings (commented out in `.env`, with a copy of the file as it was; putting the line back and starting the api again restores it). Checked on the server: the old token is refused (401), the ordinary access token is accepted and answers `recorded: false`, and the running service has no such setting. So no question text can be sent to Langfuse from production now. The mechanism stays in the code, and the notice's sentence about it stays, as a statement of what would be recorded if the operator used it.

**If a shadow round is wanted again:** not by putting the token back. PostgreSQL already holds, for a stored answer, the question, the answer, the sources exactly as the model and the judge were given them, and the live judge's words; what is missing is the shadow judge's own words (only counts are kept) and anything asked with a token (not stored at all). The change would be: shadow the stored answers of the maintainer's own account, keep the shadow judge's words with the answer so that they are deleted with it, and have the report read from the database (and the 33 from the copy). After that the full-text mode and the notice's exception can be removed.

### A click on "Helpful?" belongs to one's own answer, once (2026-12-01)

**The question left from before others had access.** When the click was built the maintainer was the site's only user: `POST /rating` took a trace id from the browser, counted every click in the day's counts and put a score on that trace. With accounts that is too loose in two ways: a signed-in person could put a score on any record whose id they had (ids are random and shown only to whoever asked, so this was hard, not impossible), and could move the day's helpful and not-helpful counts by sending the same click again and again.

**The rule now** (`Conversations.rate`, the `/rating` route). From a signed-in person, where answers are kept, a click is on one of their own stored answers or it is nothing:
- found by the answer's id, which must be an answer in a conversation of theirs; anything else (another's answer, no id, an answer since deleted) is not taken, and the page keeps its buttons;
- put on that answer's own trace, read from the database; the trace id the browser sends is not used;
- counted the first time only. The same click again does nothing. A change of mind replaces what is kept with the answer and the score at Langfuse, and is not counted again, so the day's counts are of first clicks;
- two first clicks sent at once are one (the answer's row is held while it is read and written);
- not put on a record old enough to have been deleted (as before; see "How long Langfuse keeps its records").

Two things this rests on or gives up, said plainly. "That answer's own trace" is the server's own id only because the web server in front strips the `traceparent` header from what browsers send (`deploy/Caddyfile`) and the API is reachable through it alone; the API by itself would take a trace id from that header. And a first click whose count could not be written (the day's counts unreachable in the moment after the click itself was stored) is kept with the answer and shown, and is not counted or scored later unless the person changes their mind: a small loss in the counts, taken so that no click is ever counted twice.

**The page** shows no "Helpful?" under an answer that could not be saved to the account, since there is nothing a click could be kept with.

**What is unchanged.** A click sent with an access token is nobody's in particular and is counted as it comes, on the trace named: the token is the operator's own. The same where accounts are on and no conversations are kept (not this site): there is no stored answer to tie a click to.

**The live judge, looked at again at the same time.** It checks every answer (`LIVE_JUDGE_SHARE=1`), which sends the question, the earlier questions, the answer and the passages to a second model. The notice has said so since it was written, naming the model. The maintainer confirmed on 2026-12-01 that every answer is to be checked.

### The way in, redesigned, and no token beside accounts (2026-12-01)

**Why.** The sign-in page was a card with two fields and a link, "I have an access token", from the weeks when a token was the only way in. With registration open the page is the first thing a stranger sees, and it said one sentence about what PermitNav is; and the token link offered people a way in that is not theirs to use.

**What it is now** (`SignInScreen`, the `.welcome` styles; shown to the maintainer as screenshots and approved before it was merged).
- On a wide screen, two columns: what PermitNav is, beside the sign-in card. On a narrow one, the name and headline, then the card, then the rest, so the way in does not sit under a description.
- What it says about the service is said in the words the service uses once a person is in: the headline and the sentence of the empty page (one constant, `ABOUT`), the app's own three example questions, and "It is not legal advice; check with Migrationsverket before you act". Three points, each of something the app does: every cited source can be opened, the rules can be asked about as of a chosen date, and an answer says when PermitNav could not confirm it from the sources it found (in those words: "the sources do not settle it" was given up on 2026-11-25, because that kind of answer also covers a search that missed the rule). No made-up answer is shown: a legal answer on this page would be one nobody asked and nothing checked.
- The card says that the first sign-in makes the account (there is no separate registration), or, while registration is closed, that only invited addresses can sign in.
- The button is not greyed out while the box is empty (the browser asks for the address): a pale button was the first thing on the page.
- Who runs the site is named at the foot, from the server's settings (`OPERATOR_NAME`), and nobody where it is not set.
- What the page says about who receives the address and what is saved is unchanged.

**The token.** Where accounts are on, the page no longer offers a place to type an access token, and the token page no longer links back. The token page is what an installation without accounts shows (a local run, a deployment of one's own). The API accepts the token as before (scripts, the smoke test), and a browser that already holds a valid token goes on using it until it is signed out. One whose token is refused lands on the sign-in page and is told to sign in with an address or Google, not to enter the token again. The check of the live site in a browser (`web/scripts/live-check.mjs`) puts its token where the page keeps one before loading it, since there is no field to type it into.

**What the review found (2026-12-01).** Nobody stuck or locked out. Three things worth changing: the third point claimed more than the app guarantees, in wording the project had already given up; a refused stored token produced an instruction that could no longer be followed; and the live check clicked the link that was removed and would then have typed its token into the email box. Five small ones (the "New here?" line shown when the server had not said that registration is open, a pale placeholder, a dead style, the foot under a phone's home indicator, tests that pinned too little). All taken up.

### No access token beside accounts (2026-12-01)

**Why.** `API_TOKEN` was the way in before accounts. On this site it had become a long-lived shared secret that let a request in without an account and without the per-person limits, so whoever held it could spend up to the site's daily cap every day until it was replaced. Nothing in production needed it any more: the page no longer offered it, the maintainer's token was off, and the checks of the live site sign in with throwaway accounts.

**The rule now** (`authorised` and the start-up check in `api.py`).
- With accounts on, `API_TOKEN` is not needed. Where it is not set, a signed-in session is the only way in, and every other request is refused (401), whatever token it carries. Before this, the API refused to start without a token, and a start forced without one would have let unsigned requests through; the second is what made the token impossible to simply remove.
- Where it is set beside accounts, it is still a way in (the operator's choice, for a deployment that wants one), and the log says so at every start.
- Without accounts, nothing changed: the token is the way in, and the API does not start without it unless `PERMITNAV_ALLOW_NO_AUTH=1` (local use).
- The server tells the page whether a token is a way in beside accounts (`tokens` in `/auth/config`), and the privacy notice speaks of access tokens only where one is. The account page no longer mentions them.
- `web/scripts/live-check.mjs` signs in on a site with accounts as a throwaway account made for the run (the admin API's sign-in link, never mailed) and deletes it at the end through the page's own "delete my account"; `PN_TOKEN` is for a site without accounts.

**On this site:** `API_TOKEN` is to be taken out of the server's `.env` once this is deployed (with a copy of the file as it was kept beside it), and a request with the old token checked to be refused. The spend-cap alert (`infra/monitoring.tf`) no longer tells the operator to set a new token.

**What the review found (2026-12-01).** No way past sign-in: every protected route refuses a request without a session, with an empty, wrong or non-Bearer token alike. One thing worth changing: the spend-cap alert's text told the operator to set a new `API_TOKEN`, which would have brought the token back. Small ones, all taken up: an empty token passed in code was not turned into "none" as the environment's is; the notice said a token's questions are recorded in full where only the maintainer's token's are; the live check could leave its throwaway account behind if the page failed to load after signing in; the README and a test's environment assumed a token.

### The way in: what it is worth, that it is free, Google first (2026-12-01)

The maintainer's brief: keep the look and the two columns, say better what PermitNav is good for, make it plain that signing in also creates an account and that the service is free, and put Google first. Nothing about sign-in itself changed (the same two ways in, the same calls, redirects and sessions).

- **What it says.** The headline is the maintainer's: "Swedish immigration answers, backed by sources." The sentence under it says what is asked about (work and residence permits, in English or Swedish) and, on a wide screen, what can be seen behind the answers. The three points are shorter. The third is worded so as not to promise more than the app does: "When PermitNav cannot confirm a definite answer from its sources, it tells you" (the brief's "when the sources don't support a definite answer" would claim that every such case is caught; see "The way in, redesigned" on why). Once signed in, the empty page keeps its own headline.
- **Sign in or create an account.** One flow, as before; the heading says both while registration is open, and only "Sign in" while it is closed.
- **Free, and how much.** "Free to use · Up to 30 questions a day · No password needed". The number is the one the quota enforces, sent by the server in `/auth/config` (`daily_questions`, from `USER_DAILY_QUESTIONS`, 30 by default); where there is no per-account limit, no number is said. The per-minute limit and the site's spending cap are not on this page. No plans or prices exist and none are named.
- **Google first**, then "or continue with email" and the address. The email box no longer takes the focus when the page opens: on a phone that would open the keyboard over the Google button. The box says it is for an email address (`inputMode`, no capitals, no spelling check, a "send" key).
- **On a phone** the description is one sentence (the rest is in the points under the card), so the card and the Google button are on the first screen.
- **The confirmation** after asking for a link says to look in the inbox, to open the link in the same browser, and to check the spam folder; a long address wraps inside the card.

### Found by search engines (2026-12-01)

**Why.** The page still carried `noindex` from the weeks of private testing, its title was "PermitNav" and nothing else, a shared link showed no text or picture, and the HTML held no words at all until the script ran. The maintainer decided that the site is to be findable.

**What is given now** (`permitnav.site`, `web/index.html`, `web/public/og.png`).
- Only a site with accounts is offered to search engines: it is the public one. A site without accounts (a deployment of one's own, a local run) says `noindex` on every page and `Disallow: /` in `robots.txt`.
- Every page: a title and a description ("… Free to use. Not legal advice."), and link-preview tags (Open Graph) with a picture made from the page's own type and colours.
- The front page and the privacy notice: a canonical address and the preview's address and picture, from the site's own address (`AUTH_PUBLIC_URL`). The notice has its own title and description.
- The front page's words (the headline, the sentence under it, the three points and the not-legal-advice notice) are in the HTML as it is sent, so a search engine reads them without running the script; the script then draws the page over them. The server's copy of those words is checked against the page's by a test.
- Not offered: the account page and the sign-in link's page (`noindex`). `robots.txt` keeps crawlers out of `/auth/` and the API's own documentation, but not out of the account page, whose `noindex` a crawler must be able to read.
- The routes for the icon and the preview picture take nothing from the request. The first version built them in a loop with the file's location as a default parameter, which FastAPI turns into a query parameter: `/og.png?path=…` would have served any file the service can read. Caught before it was committed, and a test now tries it.
- `robots.txt` names a sitemap of the two public pages.

**A side effect, accepted.** Someone already signed in sees the front page's words for the moment the script takes to load, before their conversation appears.

### Questions without an account (2026-12-04; built, off until set)

**Why.** The first public post (LinkedIn, 2026-12-03) brought a handful of visitors. The page was loaded about nine times in two days, the privacy notice was read seven times, one visitor started signing in with Google and did not finish, and nobody made an account or asked anything. Everybody who came left at the sign-in, before seeing one answer. The numbers are small and say little by themselves, but the step they all stopped at is the one thing the page asks before it gives anything. The maintainer's decision (2026-12-04): a visitor can ask a few questions straight away, and the account is what one makes to ask more and to keep the conversations.

**What a visitor may do.** Ask (5 questions a day per internet address is the figure decided for the public site), with follow-up questions, each counted as a question; open the sources an answer cites; click "Helpful?". Nothing else: no stored conversation, no account page, and no saving an answer for review, which stores text and stays with accounts. The conversation lives in the browser, as it did before accounts existed, and that code path is the old one unchanged: the earlier questions travel with each request.

**Two limits, and which one holds** (`permitnav.quota.Guests`).
- *Per address and Stockholm day:* `GUEST_DAILY_QUESTIONS`. Not set, or 0: nobody asks without an account, which is what the service did before and still does by default. It is a switch the operator sets, like `AUTH_ENABLED` and `CONVERSATION_STORE`: opening the question endpoint to everybody is not something an upgrade should do by itself.
- *All such questions in a day:* `GUEST_DAILY_TOTAL` (100 when not set; about $0.65 at the measured $0.0065 a question).
- An address is not a person and can be changed (a phone switches networks, a script rents addresses), so the per-address limit is a courtesy between honest visitors and the total is the limit that holds: what is asked without an account never costs more than the total, and it cannot use up what accounts may ask, which is counted apart. The site's spend cap stays above both.
- A question is counted for the address and for all together in one transaction, the address's row first and then the shared row, always in that order; when the shared number is full the address's count is rolled back, so a visitor refused for that reason has lost nothing of their own day. Twelve questions sent at once from one address with a limit of three: three get through (tested). Counted before any model is called and given back when the service fails, as for accounts, and by the same rules for the two cases that stay counted.
- Asking faster than six a minute from one address is refused as it is for an account.

**How the server knows a request is a visitor's.** The page says so with each request (a header, `X-PermitNav-Guest`), and the server does not infer it from the absence of a session. Inferring it was the first design and was dropped: a browser whose session ended would then be answered as a visitor while its page believed it was signed in, and would show an answer "that could not be saved" with no explanation. With the header, a page that believes it is signed in gets its 401 and says "You have been signed out", as before. Saying "without an account" claims nothing: it is the least anyone may do. It also takes nothing from a session the browser happens to hold (another tab signed in meanwhile): the question is counted for the address and nothing lands in the account behind the page's back (tested). A request with an `Authorization` header is never taken for a visitor's, so a mistyped token is refused and not quietly counted as somebody's address. Where the switch is off, the header opens nothing, also for a signed-in browser.

**Only our own pages.** A visitor's request must carry our own `Origin`, as a signed-in one must. Without that, any site could make its visitors' browsers spend this site's questions for the day. (The custom header would already stop a browser's cross-site request at its preflight; the check does not rest on that.)

**The address.** It is the one the proxy saw: the last entry of `X-Forwarded-For`, which Caddy writes itself and does not take from the client. An IPv6 address is counted as its /64, because a household or a phone is given the whole /64 and can use any address in it; an IPv4 address written as IPv6 is the IPv4 address; anything that is not an address is one asker, whoever sends it. The limit is only as good as the proxy in front: on a deployment that exposes the API directly, the header can be made up, and then only the total holds. This is said in `infra/README.md`.

**What is kept.** `usage_day` gets one row per address and day, under `guest:` followed by `HMAC-SHA256(AUTH_SECRET, "guest:" + the address or its /64)`, and one row a day under `guests` for the total. No address is stored, and nothing about what was asked. The address's row has no use once its day is over and is removed then: by the sweep that already runs at every start, with the first counted question of a day, and every ten minutes. The total's row says nothing about anybody and is kept the usual 35 days, which is how the number of visitors' questions per day can be read later: `permitnav stats` prints it (since 2026-12-05, below). The night's backup (03:30 UTC) holds the rows of that day, so a keyed hash of an address can stay in backups for about 40 days; the privacy notice says so. The address goes into the count and nowhere else: not into a trace, a log line of ours or the answer (tested for all three). The web server's access log holds the address of every request, as it did.

**Traces.** A visitor's question is tagged `traffic:guest` and traced as everybody's is, without text. Its conversation label is the random id the browser made, as for the access token before accounts.

**Sources and clicks.** Opening a source and clicking under an answer are now reachable without an account, so each has a limit per address in memory: 120 sources an hour (many times what reading five answers takes; past that it is somebody copying the sources out, which are public anyway) and 10 clicks a day. A click from a visitor is counted as it comes, on the trace it names, as a token's is: a trace id is 128 random bits, so a visitor can rate their own answers and not find anybody else's.

**The page.** A signed-out visitor now lands on the question box, not on the sign-in: the headline, the three examples, a line that no account is needed and how many questions that gives, and "Sign in" in the corner. Under the conversation a note says how many questions are left today, as the server counted them with the last answer (a shared address starts lower than five, and the page does not pretend otherwise), and what an account adds, with the number the server enforces. At the limit the server's own sentence is shown and the note beside it is the way to sign in. The sign-in page offers "Continue without an account". Something the visitor must be told (a sign-in that failed, a session that ended) is still said at the sign-in page first. The page also says the conversation is in this browser only and is not moved to an account on signing in: it is not, the browser's copy is cleared when an account's conversations take over, and carrying it across is not built.

**The privacy notice** has a section for asking without an account, shown only where the server offers it: nothing typed is kept, the questions still go to the model providers and leave a technical record without text, the count per address and how it is keyed, that an address can be shared, when the count goes, and that the night's backup holds it. Its date is 4 December 2026.

**Not done.**
- No CAPTCHA and no proof of work: the total is the bound, and a visitor meets no obstacle.
- No cookie to tell two people at one address apart: it would be a second identifier to explain for little gain, and clearing it would reset it.
- The limits for sources and clicks are in the process's memory and start again when the service restarts.
- `permitnav stats` did not show visitors apart from accounts at first. Since 2026-12-05 it does, from the row above; see "The visitors' number in `permitnav stats`" below. Still not shown: accounts apart from the maintainer's own questions; the tag on the trace has that.

**Found in review, and fixed before the first commit.**
- *Entering as a visitor cleared what the browser held for somebody else.* A visitor's page claims the browser's conversation as nobody's, which clears a conversation and the notes of answers saved for review that are recorded as an account's. On a first load that happened unasked: an account holder whose session had ended (a week without use) would have lost the codes that let them withdraw what they saved. Now a visitor is let in unasked only where nothing would be lost (the browser's conversation is already a visitor's, or it holds no conversation and no such notes); otherwise the sign-in page is shown, and "Continue without an account" there is the person's own choice.
- *"Ask for a new link" skipped asking who is signed in.* The first version sent a person who gave up on a used sign-in link straight to the sign-in page, also when their session was still good. It asks the server again, as before, and shows the sign-in page only if nobody is signed in.
- *Many addresses could shut every other visitor out.* The limiter in memory refuses new keys once it holds 20,000, which is right for sign-in links and wrong here: a flood from that many addresses would have closed the sources and the clicks to everybody else for the hour or the day. For visitors a limit is looked at and then counted, so a full limiter lets a new address through uncounted (tested); the database's counts are the ones that hold.
- *A visitor at the limit who kept asking got a database connection each time.* Every try from an address is now counted in memory first, refused or not: past 20 a minute the answer is "too fast" without the database (tested).
- *Clicks had no bound for all visitors together,* while questions have one for the same reason. Now 300 a day in all, and a click without an account must name a traced answer.
- *"Sign in" while an answer was being written* lost the answer and one of the day's questions: the button waits for the answer.
- *The count of questions left could outlive its day* in a tab left open: it is said only on the Swedish day it was counted for.

**Known and left.** A question's request is traced from its first span whether or not it is let in (as a 401 was before this change), so a flood of requests to the question endpoint still writes one small record each at Langfuse; that was so before visitors and is unchanged. The count of questions left is not carried across leaving the conversation for the sign-in page and coming back: the note then says the daily number until the next answer.

**Switching it on** is a line in the server's `.env` (`GUEST_DAILY_QUESTIONS=5`) and a restart of the API; setting it to 0 or removing it switches it off again, and a page that was asking without an account is then sent to the sign-in.

### A rule the model was not shown is not "not in the law" (2026-12-04)

**Found** on the day guests were let in, by the live judge on the maintainer's test of the front page's first example, and then by running the three examples twice each on the production server: one of two answers to "Jag har blivit uppsagd. Hur lång tid har jag på mig att hitta ett nytt jobb?" said "Tiden på tre månader är Migrationsverkets praxis. Den står inte i lagen." It stands in 7 kap. 3 § första stycket 2 utlänningslagen (read in the corpus). By the labelling rules this is a false statement about the law that no source makes, and a materially misleading one: a person told the three months are only practice may weigh them less.

**Cause, by layer.** Retrieval: for this short question 7 kap. 3 § is not among the sources the model is given (it ranked 52nd in the failure analysis, and the retrieval eval does not find it in the top hits for `work-job-loss-three-months-201` in either language), while the page section that gives the three months is found first. That is the root cause and is not changed here. Generation then turns the gap into a claim: rule 3 asks the model to say which rules are law and which are Migrationsverket's, the three months are on a web page and in none of the law sections shown, and the model concludes that the law does not have them. Where the section is shown the answer is right: the longer Swedish wording of the golden item gets 7 kap. 3 § as its ninth source in every run and its answers begin "Lagen säger att…". Other explanations considered: a parser fault (no: the section is stored whole), a stale wording (no: the wording shown is in force), the judge (no: the claim is false, whoever flags it).

**Baseline, measured before any change** (local corpus of 23 November, production's answer model, settings and retrieval; ten probe questions outside the golden sets, six runs each, and the Swedish job-loss question fourteen runs more; every answer read):

- **The Swedish job-loss question:** 20 runs, 18 answered, **3 say the three months are guidance "and not the law"** (and 1 of 2 on the production server). The judge flagged 2 of the 3.
- **The same question in English, two wordings:** 12 runs, 10 answered, none. Two say that the sources given hold no law text on the period, which is true of the sources and is what is wanted.
- **Asked outright whether the three months are law or practice:** 6 runs, none says "not in the law"; all say the sources shown do not have it.
- **The insurances an employer must have (EN and SV):** 12 runs, 5 say "the law does not list these insurances". Here the section on work permits (6 kap. 2 §) was shown and does not list them, so the claim is true; it is still worded as a statement about all law.
- **Spouse of a permit holder:** 6 runs, 1 calls the maintenance requirement "a web page statement of practice, not a legal provision".
- **Salary, extension, support for a spouse:** 18 runs, none.

**Hypothesis, written before the first run with the change.** One addition to rule 3: the sources are a selection and never the whole law; a rule that a web page states and no law source shown states is given as what Migrationsverket says and left there; "not in the law", "only practice" and "no basis in law" are written only when a source says so; the model may say what a section it was shown does not contain, naming it, and that its sources hold no law text on a point. **Expected:** the claim disappears from the Swedish job-loss answers (0 of 20, against 3 of 20), and the insurance answers name the section or the sources and no longer "the law". **What could get worse:** the model stops telling law from guidance where it can (rule 3's purpose), adds a sentence about sections it was not shown to answers that need none, or moves answers to "not settled". **Rejected if** the claim still appears in the Swedish job-loss answers, or if the probes' kinds, the smoke slice or the dev set (right kind, judged correct, faithful) move by more than runs of one configuration have moved.

**Held fixed:** corpus, retrieval, answer model and its settings, every other word of the prompt. Judges: on the probes the production faithfulness judge (Gemini 3.8 Flash, low); on the golden sets the routine one (Gemini 3.5 Flash-Lite, low) for correctness and faithfulness.

**Four wordings, on the probes** (the same ten questions and numbers of runs; 74 answers per wording). The first column is read by hand in every answer. The next two come from a word filter over the sixty answers of the ten questions, which is a sieve and not a label: "the law does not…" counts sentences that deny something of the law without naming the sources, true ones included (the insurances); "no law text in my sources" counts the sentence that says so.

| | Swedish job-loss answers saying the three months are not in the law | "the law does not…", of 60 | "no law text in my sources", of 60 |
|---|---|---|---|
| rule 3 as it was | 3 of 20 | 10 | 9 |
| 1: the hypothesis as written, with "you may say… that the sources given to you include no law text on a point" | 0 of 20 | 1 | 29 |
| 2: "give such a rule as what Migrationsverket says and add nothing about the law: do not write that it is not in the law…" | 1 of 20 | 5 | 9 |
| 3: "never write that a rule is not in the law…", "give the rule as what Migrationsverket says and stop there", and "a statement about what the law does not contain is always about a section you were shown and names it (6 kap. 2 § does not …)" | 0 of 20 | 1 | 7 |
| 4 (kept): wording 3 limited to "a rule that only a `web_page` source states", with the example "X kap. Y § does not …" | 0 of 20 | 6 | 9 |

- **What the first column can carry.** Three of 20 against none of 20 is weak on its own (about one chance in nine of arising with no effect), and it cannot tell the four wordings apart. Taken together, the four wordings give the claim once in 80 answers against 3 in 20 before, which chance would give about once in forty tries; that some rule of this kind helps on this question is the finding, and which wording is best is not shown by this column.
- **Wording 1 fixed the target and made a new error.** The permission was taken as an instruction: three times as many answers said their sources held no law text, and for the insurances (5 of 6 English answers) that is untrue, because 6 kap. 2 § was among the sources and is the law on the point. A false statement about the sources is not exempt under the labelling rules. This is the second risk the hypothesis named ("adds a sentence… to answers that need none"), and the reason the permission is gone from every later wording.
- **Wording 2** did not add the sentence; one Swedish answer in 20 still said "Det är Migrationsverkets webbsida som anger tremånadersperioden, inte lagen."
- **Wording 3** had the lowest counts and two faults found in review (below): it forbade "only Migrationsverket's practice or guidance" of any rule, in the same rule that tells the model to call a position paper the agency's view and not binding for courts, and its example named the section the insurance probes are about, so those probes partly measured the example.
- **Wording 4** mends both and holds the wider count less tightly: 6 of 60, of which three, read by hand, are of the kind the rule is meant to stop ("The law itself does not set the two-month window or the six-month rule", "The law does not list these insurances by name", "The law does not set a specific income amount for this case"; by the same reading the answers before had seven). None of its 20 Swedish job-loss answers says the period is not in the law; two say what is wanted ("Det här gäller enligt Migrationsverkets webbsida, inte enligt en lagbestämmelse i de källor som jag har").
- **Asked outright** whether the three months are law or practice, all 30 answers of the five arms say the sources do not show it; none says the period is not in the law (two of wording 4's say of the pages that they are "guidance and practice, not the law itself", which is about the pages).
- **Kinds on the probes** (answered / asked back / not settled, of 60): 52 / 3 / 4 before (one reply unreadable), 52 / 3 / 5 with wording 4.
- **The production judge on the probes** called 3, 3, 7, 8 and 10 of 60 answers not faithful (before, wordings 1 to 4). Read: 18 of those 31 flags are the sentence "that date has passed", which the judge cannot check because it is not told the date (see "Open" below). The other thirteen (0, 0, 3, 6 and 4) are about claims that have nothing to do with law and guidance and that occur in every arm, most of them unflagged, with one exception: the judge did flag wording 4's "The law itself does not set the two-month window". The same judge on one unchanged prompt has called 9 answers of one arm unfaithful and 1 of the other (the ruling-notes measurement), and on the dev set below the order of the arms is the other way round, so this is not read as an effect.
- **An English sentence inside a Swedish answer** was seen with wording 3 and looked for in all arms: one Swedish probe answer in 26 before and one in 26 with wording 3, and one or two Swedish dev answers per run in every arm. It is not from this change.

**The dev set, three judged runs per arm** (192 answers and 144 judged per arm; the baseline's first two runs were made an hour after wording 3's, because the checkout made for them lacked the embedding package and stopped at once; the third runs of those two arms were side by side, wording 4's three runs came after):

| | rule 3 as it was | wording 3 | wording 4 |
|---|---|---|---|
| right kind, of 64 | 56, 57, 53 | 54, 55, 55 | 56, 55, 54 |
| judged correct, of 48 | 42, 43, 41 | 41, 42, 42 | 43, 41, 43 |
| judged incorrect | 3, 3, 2 | 3, 3, 3 | 3, 2, 4 |
| judged not faithful | 0, 2, 3 | 1, 4, 3 | 0, 1, 2 |
| an answer expected, "not settled" given, of 34 | 4, 2, 4 | 3, 4, 3 | 2, 4, 6 |
| the 12 smoke questions, right kind | 11, 12, 12 | 12, 12, 12 | 11, 12, 12 |

- **No arm differs from another by more than one arm's own runs differ.** After two runs wording 3 was one or two lower on every row; the third baseline run came in below both. The six "not settled" in wording 4's last run is the highest single figure; its 28 answers of 34 expected are at the low end of what one configuration has given (28 to 31 over eleven runs, in the schema measurement).
- **On the dev set the sentence is as frequent as before.** The filter finds it in 3, 4 and 4 answers of 192; read by hand, one or two answers in each arm say of a rule that it is guidance and "not the law" (before: the union's 14 days, an insurance requirement; wording 3: a rule for a student's family; wording 4: an insurance requirement, the Blue Card's requirements). The rule does not hold across questions; what was measured is that it holds on the question it was written for.
- **The interpretation set, two runs per arm** (8 questions): right kind 4 and 3 of 8 in both arms; judged correct 5 and 4 before, 3 and 4 with wording 4. In the four answers of each arm to the question on debts and conduct, which rest on a position paper, the answer still says it is Migrationsverket's legal position and not binding for courts. The judge called that sentence unsupported in two of wording 4's answers and one of the baseline's: the prompt asks for it and no source states it, which the judge cannot know.

**Reading.** A false statement about the law, on a question the front page offers, in roughly one Swedish answer in seven, is gone from 20 answers with the kept wording and from 79 of 80 with any of the four; nothing on the dev set or the interpretation set moved beyond run-to-run variation. The class of sentence is not gone: with wording 4 it still appears on other questions about as often as before. So this is a guard for one confirmed case with no measured cost, not a general fix, and the general fix is retrieval: when the section is among the sources the model cites the law.

**Decision:** the maintainer's. Proposed: merge wording 4. Wording 3 measured better on the wider probe count and is the alternative if the position-paper sentence is judged safe enough; it would need its example replaced and the probes run again. Rollback is the one sentence in rule 3. To watch after: the live judge's flags on job-loss questions, with the limit that it caught two of three.

**Review** (one pass, on wording 3 and the first write-up; all acted on): the wording was not scoped to web pages and competed with the position-paper sentence (wording 4; the interpretation set run); the example was a probe's own section (replaced, probes run again); the write-up had no dev figures, reading or decision (above); the 20-run column was read as more than it shows (above); the cause paragraph said the section is not found for the golden item, when the Swedish item's answers are given it (corrected); wording 3 was described as wording 2 plus a sentence when it also reworded the prohibition (the table quotes each); wording 1 was said to fail a rejection criterion when it failed a named risk (corrected); the English sentence in a Swedish answer (checked, not from this change).

**Not done.**
- **Nothing in CI holds the fix** beyond a test that the rule's parts are present. The short Swedish question is not a golden item, and the golden item on the topic is given the law section and so does not exercise the defect. It belongs in the golden set together with the retrieval fix, because adding it now would only record the miss.
- **Retrieval for the short job-loss question:** 7 kap. 3 § is not among the sources. Next.
- **No hold-out run:** this is one case, not a milestone.
- **The multi-turn, situational, kinds, versions and regression slices were not run.** The change is one sentence in rule 3 and the dev set did not move; the smoke slices run on merge.

**Open: the faithfulness judge is not told the date.** It flags the true sentence "that date has passed" whenever an answer applies a transitional date, and 1 December 2026 has just passed: 18 of the 31 flags on the probes, and the flag on the first reproduction of this evening's test question. On the site this inflates the not-faithful rate for salary and extension questions until the judge is given the question's date; a change to the judge's input needs the judge benchmarks run again and is not made here. (Measured and proposed on 2026-12-06: "The faithfulness judge is told the date".)

**Cost:** $5.91 of model credit (about 370 probe answers, nine dev runs, four interpretation runs, all judged).

### The visitors' number in `permitnav stats` (2026-12-05)

**Why.** The day after questions without an account were switched on, the question was how many had been asked, and the answer took a hand-written query on the production database. The number was already kept (the `guests` row of `usage_day`, one a day, 35 days); the report did not print it.

**What it prints.** Under `kind`, a line "without an account": the number, about what share it is of the questions counted in the same days, and on how many days. `--by-day` lists each day's number among that day's counts, as `asked=without_account`. Nothing new is recorded, and no address's own row is read (`quota.guests_by_day`).

**What the share is not.** The two numbers are counted in different places: a visitor's question when it is let through, every other count when an answer exists. A visitor who leaves while the answer is written stays counted for the limit and is in no `kind`. So the share is worded "about", and where more were let through than were answered the line says that and gives no percentage.

**Found in review, and fixed before the first commit.**
- *The line vanished when the days held counts but no `kind`* (only a click, or a verdict that came after midnight). It is printed then too.
- *The share could read "300% of the 1 above"* (three visitors, two of whom left). See above.
- *The report needed the web framework.* `quota` imported the rate limiter from the sign-in routes, and with it FastAPI, which `permitnav stats` had never needed. The limiter is now imported where a limit is made; a test runs the report in a fresh interpreter and checks FastAPI was not loaded.
- *`--by-day` listed the visitors' numbers after all days, in another shape.* They are now among their day's rows, shaped like them.
- *A 0 was printed where nobody is let in without an account*, as if measured. The line is left out there unless something was counted.
- *The new test could fail across Stockholm midnight.* It now takes the distance between the two days from what it reads.
- *Before this change:* `--days 3000000` ended in a database traceback, here and in `permitnav spend`. Both now take at most 3650.

**Not done.** A count of visitors turned away at their limit, which would say whether five a day is too few. The report does not have it; the traces do, as the tags `kind:declined` and `traffic:guest`, for as long as Langfuse keeps them. (Done 2026-12-06: "Visitors at a limit" below.)

### Points of a law section: finding 7 kap. 3 § for a question about losing a job (2026-12-05)

**Why.** The prompt change of 4 December stopped the answer model from calling the three months "not in the law", and left the cause where it was: for "Jag har blivit uppsagd. Hur lång tid har jag på mig att hitta ett nytt jobb?" the section that has the rule, 7 kap. 3 § utlänningslagen, is not among the sources. Law retrieval for such questions was parked in phase 2 ("only knowledge of the law finds them") after a reranker, a restated question, section naming by a model, a second search and plain-language descriptions.

**Measured first** (local corpus, deployed search, no answer model). Among law sections, for four wordings of the question (short and long, Swedish and English), 7 kap. 3 § is 17th, 19th, 66th and 77th by meaning and 38th to 93rd by words. The section is one chunk of 1,293 characters that lists unrelated grounds for revoking a permit in one sentence: work without a permit, a job that ended, sabotage and espionage, terrorism, a family tie that ended. Its second point alone, under the section's heading, would be **1st, 1st, 1st and 2nd** by meaning. With the sentence that leads into the points ("Uppehållstillstånd får återkallas … om") it would be 6th to 56th: the lead-in says what all the points share, which is what makes the whole a weak match.

**Two changes, each measured alone and together.**

1. **Points** (`corpus/chunking.points`, `indexing.build_points`, chunk kind `point`, migration 018, `RetrievalConfig.points`). Each numbered point of a law wording that has at least two becomes a chunk of its own under the section's heading, its sub-points (lettered, or set off with a dash) with it, the lead-in left out; 326 of the 1,468 law wordings in the local corpus have points, 1,353 in all. Both of the law's rankings read them beside the whole section, and the best chunk speaks for its section. What is given on is always the section: its unit, its own text (for a long section, the piece that holds the point), never the point. A lookup of sections the question names reads whole sections only. Pages get no points: a page's numbered list is steps to follow.
2. **A clear lead by meaning is kept** (`RetrievalConfig.meaning_lead`, `keep_clear_lead`). Reciprocal Rank Fusion flattens a lead (found on 27 November): a section first by meaning that the word ranking misses scores 1/61 and loses to any section both rankings place in their first thirty. The question says "uppsagd" and "jobb"; the law says "anställningen upphört" and "anställning"; so even as first by meaning the point did not reach the sources. The rule: when the first law section by meaning leads the second by at least 0.02 (cosine), it is kept within the law's first two after fusion. Law only, hybrid only.

**Hypothesis, written before the comparison.** With points searchable, 7 kap. 3 § comes into the eight sources for the short questions and more expected law sections reach the top eight. What could get worse: sections with many short points crowd out the right ones, as the descriptions did; pages lose a place. Rejected if the dev set falls below CI's minimums, item 104 loses its required source, or the total does not rise.

**Retrieval result** (expected source groups in the top eight; dev, versions, interpretation, situational, kinds, regressions, multi-turn asked alone, and the spent hold-out as private development data; 224 groups, 154 questions; the shipped code on the local corpus):

| | in top 8 (law + other) | gained | lost | short job-loss question |
|---|---|---|---|---|
| as deployed | 101 (68 + 33) | | | not found |
| points | 107 (74 + 33) | 8 | 2 | not found |
| lead 0.02, no points | 104 (71 + 33) | 3 | 0 | not found |
| points, lead 0.015 | 111 (78 + 33) | 10 | 0 | 4th source |
| **points, lead 0.02** | **111 (78 + 33)** | **10** | **0** | **4th source** |
| points, lead 0.025 | 110 (77 + 33) | 10 | 1 | 4th source |

The table is the code as shipped, after the review below. Before it, a lead of 0.03 was also measured: one group fewer than 0.025, and the short English question lost. On the dev set alone, local corpus: R@5 0.5513 and MRR 0.3663 (deployed 0.5128 and 0.3574); the versions set R@5 0.7222 and MRR 0.3519 (0.6667 and 0.2917).

Tried and dropped on the way (prototype in a copy of the database): points with their lead-in (+1); points and ordinary paragraphs as chunks (102, four lost: short paragraphs of the wrong sections crowd in, the descriptions' fault again); points in the meaning ranking only (103); the lead rule without a condition (112, but it loses item 104 in Swedish, the item CI requires, and it moves a section in most questions: the first by meaning is an expected section in 34 of 116 questions that expect law); a keyword weight of 0.2 with points (109, loses both languages of 104).

The ten gained: 7 kap. 3 § for both languages of 201, for 206 (both) and for 903-en; 6 kap. 4 a § for 202-en; 6 kap. 2 § for 963-sv and 303-en; 6 c kap. 6 § for 974-en; 5 kap. 18 § for 105-en. They are the long central provisions phase 2 named as the systematic miss, not a scatter.

**How often the lead rule acts.** With points on, it changes the eight sources of 15 of the 154 questions. The section it brings in or up is an expected one in 6. Of the other 9, three are out-of-scope questions (still declined, see below; and of the 22 out-of-scope items in these sets, 21 already pass the answerer's relevance floor of 0.55 as deployed and no further one does with points, so a point's higher score sends no new question to the answer model here), and two are 305 in both languages, which gets utlänningsförordningen 3 a kap. 5 § from the EU/EEA chapter: the kind of plausible neighbour that misled answers in the second-search experiment, so it was named as a risk before the paid runs.

**Hypothesis for the answers, written before the paid runs.** Expected: the 201 items and 202 get their section and their answers give the rule as law; right kind, judged correct and faithful do not fall. Could get worse: 305 (the EU chapter's section), 703 (a Blue Card section), out-of-scope questions answered because a point raises the best score over the floor. Rejected if right kind or judged correct fall by more than runs of one configuration differ, an out-of-scope item every baseline run declines gets answered, or 305 is judged worse in two of three runs.

**Answers** (dev set, 64 items, 48 judged, three runs per arm started together; production's answer model and settings; routine judge):

| | as deployed | points, lead 0.02 |
|---|---|---|
| right kind | 54, 51, 52 | 55, 55, 53 |
| judged correct | 43, 40, 40 | 42, 40, 39 |
| judged incorrect | 2, 5, 2 | 1, 2, 3 |
| not faithful | 1, 2, 4 | 6, 3, 4 |
| out of scope | 16, 16, 16 | 16, 16, 16 |

Read per item. **201-en:** 7 kap. 3 § is a source in all three candidate runs and none of the deployed ones, and all three answers now give the three months as the law's rule ("The law also allows a permit to be revoked … unless within three months …"). 201-sv had the section already in both arms (as a linked source), correct in all six. **305:** the same in both arms. **006-sv** (wants "not settled"): answered in all three deployed runs, "not settled" in all three candidate runs. **101-en:** incorrect three times, then partly twice. **202-sv is worse:** correct in two of three deployed runs, "partly" in all three candidate runs. It now has 6 kap. 4 a §, its expected section, and says "a new permit, not an extension", where the reference says the e-service handles a change of employer through the extension route: the law text outweighed the page's practical detail. (Corrected 2026-12-06: 202-sv had 6 kap. 4 a § among its sources before this change as well, and over 30 earlier runs it was judged correct in 13; the change is not shown to have made it worse. See "New permit or extension" below.) **Not faithful, 13 flags against 7:** the judge has called one configuration 9 and 1 before, so the count alone says little, and each flag was read. Eight of the 13 are on answers whose sources were the same as in the deployed arm (among them both flags on 005-sv, a sentence on trips attributed to the wrong period), so the change did not cause them. Five are on answers with a source the deployed arm did not have: 204-en twice (the known sentence that a ruling's excerpt shows only the parties' arguments), 501-sv ("where the law and the page differ, the law applies", a sentence from the prompt), 502-en (a remark on which wording a court read) and 201-sv (a sentence about the notice period). None of the five states something about a section the change brought in. The change does reach far: in the first run 25 of the 64 items had a different set of sources in the two arms, counting sources that follow from a found section.

**Probes** (eleven questions outside the golden sets, six runs per arm, production's faithfulness judge; every job-loss answer read):

| question | 7 kap. 3 § a source (cited), deployed | candidate |
|---|---|---|
| short, Swedish | 0 of 6 | 6 of 6 (5) |
| short, English | 0 of 6 | 6 of 6 (6) |
| the golden wording, English | 0 of 6 | 6 of 6 (6) |
| "how long can I stay in Sweden to look for a new job" | 0 of 6 | 0 of 6 |
| "is the three-month period written in the law?" | 0 of 6 | 0 of 6 |

Kinds: 56 answered, 5 questions back, 5 not settled (deployed); 55, 7, 4 (candidate). Not faithful: 9 and 6. The two candidate answers to the short Swedish question that ask back give the three months first and then ask which permit the person has. No answer in either arm says the three months are not in the law.

**Reading.** The search now finds the section for three of five wordings and the answers use it. The totals do not move, as with every retrieval change before this one: the dev set mostly measures other things. One item is worse for having its own expected section (202-sv), which is the old finding again: a found rule still has to be weighed against the page's practice. (Corrected 2026-12-06, as above: 202-sv's sources were the same set in both arms.) The threshold was chosen on the same sets it is scored on; 0.015 to 0.025 differ by one group, so it is not a knife's edge, but the ten gained groups are 4% of 224 and a different choice of questions would move that. Hold-out 2 was not touched.

**Decision: on** (the command line's defaults, which production uses: `POINTS`, `MEANING_LEAD = 0.02`; `--no-points`, `--meaning-lead 0` to compare). `RetrievalConfig`'s own defaults stay off, like its others.

**Rollout.** Migration 018 runs when the service starts. Points are made and embedded by `permitnav index`, which the daily refresh runs; until then production has no points and only the lead rule acts (measured alone: three gained, none lost). CI's eval corpus (`eval-corpus-2026-11-23`) has no points either, so CI's gates exercise the lead rule and not the points; with the new defaults on that corpus the gates pass (dev R@5 0.6181, MRR 0.4115, both languages of 104 found; versions R@5 0.6667, MRR 0.3160). A corpus snapshot with points is not published yet.

**Code review (2026-12-05), eight findings, all fixed with tests.**
1. *A point of a long section could be handed on as the wrong piece.* The piece was looked up by the whole point under the unit's current heading; a point whose sub-points run into the next piece, or a unit renamed after indexing, matched nothing and fell back to the first piece. Now: the point's first paragraph, cut at the chunk's own heading line.
2. *With `--translated-vector` the lead was measured on the wrong scale* (a hit's score is against the question's own vector, the ranking was by the translated one). The rule stays out of a ranking ordered by another vector.
3. *A numbered point lost sub-items set off with a dash* (5 kap. 3 § point 3 ended mid-sentence). They stay with their point: 1,353 points, where the first build had 1,355.
4. *A point's score runs higher than its section's, and the relevance floor was set on sections.* Measured, see above: no new out-of-scope item passes the floor. Not changed; the 22 items are the evidence there is.
5. *The lead rule also acted in the second-search tool's searches.* It is asked for by the first search only.
6. *A negative `--meaning-lead` gave a traceback after the model had loaded.* Refused with the other options.
7. *A trace could not say what the two options did.* The retrieve span now has `permitnav.meaning_lead`, `permitnav.point_hits` (how many sources were found through a point) and `permitnav.lead_kept`; counts and flags, no text.
8. *The splitter's docstring and this record gave different figures.* 6th to 56th is what was measured.

The paid runs above were made before these fixes. Afterwards the search was measured again (the table above; the lead rule still changes 15 of 154 questions, an expected section in 6), and for every dev item the eight sources were compared with the paid candidate run's: none holds a unit that run did not have. The answers were not run again.

**Not done.**
- The two wordings still missed. "Is the three-month period written in the law?" is the question this whole thread is about, asked outright, and the section is not found for it.
- Points for ordinary paragraphs (stycken): measured, worse.
- A new eval corpus with points, so that CI holds what production runs.
- The situational, kinds, versions and multi-turn sets were scored for retrieval only; their answers were not run.

**Cost.** $2.62: $1.74 for the six dev runs and $0.88 for the probes. The retrieval comparisons cost nothing (two translations, $0.0001).

### CI's corpus with points (2026-12-05)

**Why.** The points of law sections were merged with a CI corpus that has none (`eval-corpus-2026-11-23`), so CI's gates exercised the lead rule and not the points: a change that broke the points would have passed.

**What the new snapshot is.** `eval-corpus-2026-12-05` is the 23 November snapshot with the points added and nothing else: the old snapshot loaded into an empty database, `permitnav index` run on it (0 new text chunks, 1,353 points, embedded with bge-m3), exported. The wordings, links, translations and text chunks are the same rows, and the recorded queries are unchanged, so a difference in the numbers is the points. It is not a fresh reading of the sources; the local working database was not used, because it also holds the description experiment's chunks.

**The export keeps a source's own text only** (`snapshot.KINDS`: `text` and `point`). Before, it took every `structure` chunk, which in a database that had run the description experiment would have published model-written descriptions as "public source text". The 23 November snapshot holds none (checked: 6,250 chunks, all `text`). The manifest now names the kinds.

**Measured on the new corpus** (recorded queries, no model):

| | dev R@5 | dev MRR | versions R@5 | versions MRR | 201 found |
|---|---|---|---|---|---|
| neither option | 0.5764 | 0.4075 | 0.6667 | 0.3021 | no |
| lead rule only | 0.6181 | 0.4115 | 0.6667 | 0.3160 | no |
| both (the defaults) | 0.6181 | 0.4162 | 0.7500 | 0.3889 | yes, both languages |

**The gates, set just under what was measured,** as the versions slice's were: dev R@5 0.61 and MRR 0.41 (were 0.52 and 0.35, set on 22 November and not raised since); versions R@5 0.74 and MRR 0.38 (were 0.66 and 0.30). Item 201 in both languages joins item 104 as a required find: without points it fails ("no expected source in the top 8"), with them it passes. Between them the gates now hold both options at search time: the dev minimum fails without the lead rule, and the versions minimum and item 201 fail without the points. They do not hold the cutting: CI searches the points stored in the snapshot and never runs `permitnav index`, so a change to `chunking.points` or `build_points` cannot move a gate. The cutter has its own unit tests, and a change to it needs a new snapshot to be measured. A minimum this close fails on the loss of one item; that is the intent, and a change that trades one item for another for a good reason resets it.

**The smoke slices** search the same corpus with the real answer model. Run once on the new corpus before the change: 12 of 12 and 4 of 4 ($0.03).

**Code review (2026-12-05), seven findings.** Two were the publishing steps not yet done when the review ran (the release and its checksum). The others, all changed: the round-trip test searched without points, so it now searches a point's own words on both sides and requires a hit found through a point; the test read the file in the platform's encoding; the snapshot was first exported from a tree with uncommitted changes, so it was exported again from the commit that holds the export's filter; the claim about the gates said more than they hold (above); and the server setup steps in `infra/README.md` still named the 22 November snapshot (older than this change).

**Not done.** A fresh snapshot of today's sources. The corpus is twelve days old; that is fine for a gate that asks whether the code changed the result, and it means a golden item written against a newer wording cannot be tested in CI.

### From the pages found to the law: measured, not adopted (2026-12-06)

**Why.** After the points, two wordings of the job-loss question still did not get 7 kap. 3 § utlänningslagen: "How long can I stay in Sweden to look for a new job?" and "Is the three-month period written in the law, or is it only Migrationsverket's practice?". The second is the question this thread started from.

**Measured first** (deployed search, local corpus, no answer model). For the first wording the section is 66th by meaning even through its point, for the second 8th with no clear lead, and the word ranking misses both: the questions say "stay" and "written in the law", the section says "anställningen upphört … inom tre månader". But the Migrationsverket page that states the three months is the first source for every wording. Ranking the law by nearness to that page section's stored vector puts 7 kap. 3 § **first for all of them**. The page says the rule in the words people ask in; it can stand between the question and the law.

**The rule tried** (a prototype in the retriever, never merged; the patch is kept outside the repository). After the groups are ranked, each of the first pages found is used as a second query into the law, by its stored vector, no model call. When the first two pages have the same nearest law section, that section is kept within the law's first three. Not for a question that names its sections.

**As a general rule it is noisy** (154 questions, 224 expected source groups):

| | acts on | section it adds is an expected one | expected groups in top 8 | gained / lost |
|---|---|---|---|---|
| as deployed | | | 111 | |
| the first page alone | 98 questions | 9 | 115 | +8 / −4 (loses item 104 in Swedish) |
| **the first two pages agree** | **16** | **3** | **114** | **+3 / −0** |
| the first three agree | | | 112 | +1 / −0 |

With two pages agreeing, 7 kap. 3 § becomes the sixth source for three of the four missed wordings (not for "written in the law" in Swedish, where the second page is another one). Of the 16 additions I read about 8 as useful, 4 as neither and 4 as wrong before any answer was run. No score separated them: a floor of 0.61 on the first page's match with the question would have removed the four I read as wrong, by a margin of 0.013 over the nearest useful one, read off the same 19 cases; not adopted.

**Hypothesis, written before the paid runs.** Expected: the three wordings get the section and give the three months as the law's rule; "written in the law" is answered; dev totals do not move. Could get worse: the seven dev items whose sources change; 801-sv (a family-maintenance section for a permanent-residence question); 951-sv (a seasonal-work section for a family-housing question); out-of-scope 608 and 609 answered. Rejected if dev right kind or judged correct fall by more than runs of one configuration differ, an out-of-scope item gets answered, 801-sv or 951-sv is judged worse in two of three runs, or the probe answers do not use the section.

**Answers** (three runs per arm, started together; production's answer model; routine judge for the sets, production's judge for the probes):

| | as deployed | two pages agree |
|---|---|---|
| dev, right kind (of 64) | 52, 54, 56 | 54, 55, 55 |
| dev, judged correct (of 48) | 37, 41, 41 | 41, 41, 41 |
| dev, judged incorrect | 4, 3, 4 | 5, 3, 1 |
| dev, not faithful | 4, 5, 1 | 1, 2, 4 |
| dev, out of scope | 16, 16, 16 | 16, 16, 16 |
| interpretation, right kind (of 8) | 4, 4, 4 | 3, 4, 3 |
| interpretation, judged correct (of 8) | 5, 5, 4 | 5, 5, 4 |
| situational, right kind (of 8) | 6, 6, 6 | 6, 4, 6 |
| situational, judged correct (of 8) | 7, 7, 7 | 7, 7, 6 |
| situational, judged incorrect | 0, 0, 0 | 1, 1, 1 |

Probes, six runs per arm:

| question | 7 kap. 3 § a source (cited), deployed | two pages agree | kinds |
|---|---|---|---|
| "how long can I stay …" (en) | 0 of 6 | 6 of 6 (5) | unchanged |
| the same in Swedish | 0 of 6 | 6 of 6 (5) | 3 answered → 5 |
| "written in the law?" (en) | 0 of 6 | 6 of 6 (6) | 3 answered, 3 not settled → 6 answered |
| the same in Swedish | 0 of 6 | 0 of 6 | not settled |

What it was built for works: the deployed answers to "written in the law?" say "the sources I have do not show the three-month period written in the text of a law"; with the rule all six open with "The three-month period is in the law" and give the section's point.

The interpretation set's lower right-kind count is 802 in English, whose sources are the same in both arms. 801-sv, named as a risk, is correct in all six runs.

**What rejects it: 951 in English.** "I rent a one-room flat. Is that a problem?" for the family of a work-permit holder. Deployed: correct in three of three ("Not by itself"). With the rule: incorrect in three of three ("Probably yes: … a home of sufficient size and standard"). The two pages agreed on utlänningsförordningen 4 kap. 4 d §, the maintenance requirement for permits on family ties; the sources that follow from it brought 5 kap. 3 j § utlänningslagen, the housing requirement, which does not apply to a work-permit holder's family. The right section, 4 kap. 4 a §, is 30th from those pages: it is one sentence, and the neighbour that spells out a requirement is the better match. I had read this addition as useful beforehand, and named its Swedish twin as the risk (which was fine in all three runs). The condition as written names 951-sv, not 951-en; the harm is the one the condition was written for, and it counts.

**Reading.** A page finds the law when the law has a provision that says what the page says. When the provision that applies is terse and a neighbour is explicit, the page finds the neighbour, and a neighbour with a requirement in it turns a right answer into a confident wrong one. That costs more than "it is also in the law" gains. Sixteen changed questions gave one clear harm and one clear gain (204 in English) in the sets, besides the job-loss wordings.

**Looked at afterwards, not tested: only through a point.** If the pages' nearest law chunk must be a numbered point, the rule acts on five of the 159 questions: the three job-loss wordings, and 204 and 205 in English (6 kap. 2 §; in the runs above 204 was better and 205 the same or slightly worse in kind). It leaves 951 alone. But the condition was chosen after seeing which cases went well, on five cases, and it acts on 2 of 154 golden questions, so these sets cannot say how often it would bring a wrong section for questions people really ask. It needs questions written before looking. Not adopted.

**The narrower rule on new questions (2026-12-06, later the same day): it never acted.** Forty questions were written for it before any search was run on them: one each, in English and Swedish, about 14 law sections with numbered points, taken by a fixed rule from the 81 such sections in the chapters the service covers (those about protection, studies, EU citizens' own right of residence, self-employment and powers to make regulations left out, then every fourth in the law's order), and six scenarios where the provision that applies is short and a neighbour spells out something similar for another group, which is the shape of the harm in 951. The hypothesis, written first, expected the rule to act on 2 to 8 of the 40, and said that fewer than three would mean the questions say nothing either way.

| On the 40 questions, local corpus, no model | |
|---|---|
| The narrower rule changes the sources | 0 |
| The first two pages agree on a law section at all (the rule as rejected above) | 2: a section that is not the expected one both times (6 kap. 2 a § for a question about a passport that expires; 2 kap. 5 § for the income needed for long-term resident status), and in neither case through a point |
| The expected section among the eight sources, search as deployed | 29 of 40 (19 of the 28 about a section with points, 10 of the 12 others) |

*Reading.* The condition "the first two pages agree, and on a point" is met by the job-loss wordings and two golden items and by none of forty questions it was not fitted to. A rule that acts on nothing new cannot be shown to help or to harm; it is a description of the cases it was found on. It is not taken further, and no answer runs were paid for.

*What the questions showed besides.* Eleven of the forty do not get their section among the eight sources with the search as deployed: among them both wordings about a permit to look for work after a degree (5 kap. 9 §), both about an ICT permit taken back when the holder stops working at the unit (6 b kap. 16 §), and both control questions about a work-permit holder's family and the level of support (utlänningsförordningen 4 kap. 4 a §, the short provision of 951). The sample is heavy on EU Blue Cards, ICT permits and seasonal work, because those chapters have many sections with points, and I knew how the rule works when I wrote the questions; they are not golden items and have no reference answers. They are kept privately with the result.

**Not done.** The two wordings stay missed. Hold-out 2 was not touched.

**Cost.** $2.72 of model credit (the balance was $24.14 before the runs and $21.42 after). Everything before the hypothesis cost nothing.

### New permit or extension (item 202): two prompt wordings not adopted, the reference revised (2026-12-06)

**Why.** `work-new-or-extension-202` (dev set, from a real case) asks whether a person with a work permit tied to an old employer applies for a new work permit or for an extension when they change jobs. The record of the points change said its Swedish answer had become worse. That is corrected here first, and then the answer itself is looked at.

**The correction.** The Swedish item had the same thirteen sources before and after the points, 6 kap. 4 a § among them; only their order changed. (It is the English item that gained the section.) All saved runs were counted: before the points the Swedish answer was judged correct in 13 of 30 runs (28 November to 5 December), after them in 1 of 9. Three deployed runs against three candidate runs was too little to say "worse", and the item has been unstable for as long as it has been measured.

**What the answers say.** Read in the 18 saved answers of the deployed configuration (nine per language): 17 say "a new work permit, not an extension", most of them in the first sentence; 10 send the person to Migrationsverket to find out which application applies. No source says "not an extension". The page says "lämna in en ny ansökan om arbetstillstånd"; 6 kap. 4 a § says the permit period "får förlängas" and "Om ansökan avser en ny anställning gäller även …", so the law's extension covers a new employment. Some answers add that an extension "concerns the employment the permit already covers", which the section contradicts. The judge moves between "correct", "partly" and "incorrect" on answers with the same defect, so its counts are a second reading here and the answers were read.

**Cause, by layer.** Generation. Both expected sources are shown in every answer. The question offers two names as a choice, the page uses one, and the model denies the other; rule 3's "mention the disagreement" then turns two names into a disagreement to report. Considered and set aside: retrieval (both sources are there), a missing source (below), the judge (it wobbles, but the defect is in the text).

**No source connects the two names.** The reference answer says the e-service handles this through the extension route. That comes from the maintainer's own case (D23: practice, in the notes, not a source). The stored pages were searched for a sentence that puts an extension and a new employer together: the only ones are about changing jobs after an extension has been applied for. A search of migrationsverket.se found no page that says which application a change of employer is made through. So the most the sources support is: the page calls it a new application, the law calls it an extension that may concern a new employment, the conditions and the deadline are the same either way.

**Hypothesis, written before the first paid run** (`hypothesis.md` in the experiment's folder). One addition to rule 3: different names for the same step, or a page that gives only the usual case, are not a disagreement; when a question asks which of two names applies and the sources use both for the person's situation, say what each calls it and what the person has to do, and do not write that it is one and not the other or send the person to find out which, unless a source says they are different. Expected on item 202, six runs per arm and language, read: "not an extension" in at most 2 of 12 answers; "check with Migrationsverket which" in at most 1 of 12; judged correct in at least 8 of 12. Could get worse: real disagreements no longer mentioned; two different things described as one. Rejected if the first expectation is missed. At most one more wording, reported as the second try; the dev set and the slices only for a wording that passes.

**Result** (item 202 only, six runs per arm and language, main at `e1358f7`, production's answer model and settings, the local routine judge):

| | rule 3 as it is | wording 1 | wording 2 |
|---|---|---|---|
| denies the extension | 10 of 12 | 8 of 12 | 5 of 11 |
| sends the person to Migrationsverket to find out which | 9 of 12 | 3 of 12 | 4 of 11 |
| judged correct | 6 of 12 | 8 of 12 | 10 of 12 |

The first two rows are from reading every answer; a first count by search pattern had missed the milder forms ("you cannot just extend", "an extension is not the right way", "get in touch with the agency if you are unsure which form") and is not used.

Wording 2 replaced the last sentence with one about claims: a source that says X has not said "not Y"; write "X, not Y" only when a source says it. One of its twelve answers was the single word "placeholder" (counted as incorrect, left out of the reading); no saved run of any earlier configuration has such an answer, and the wording's X and Y are the likely reason.

**Reading.** Both wordings miss the first expectation, so both are rejected and the dev set and slices were not run. What they did: both sent fewer people to the agency (9 of 12 down to 3 and 4), and the best answers under wording 1 say exactly what the sources support ("Migrationsverket calls this a new work permit, while the law refers to an extension of the permit period. Either way, you must apply and meet the same conditions"). What they did not: in half or more of the answers the model still takes the page's "new application" and the law's "extension" for two routes and picks the page's ("the law allows an extension for a new job, but Migrationsverket's guidance requires a new application, so follow that route"). A sentence in the prompt does not reliably undo a choice the question itself sets up.

**Decision: nothing changed.** The prompt is as it was. Rule 3 is already the longest rule, a half-effective addition would act on every answer, and it was not tested beyond this item.

**The reference, revised (2026-12-06, the maintainer's decision).** The four items with this reference (`work-new-or-extension-202` and `multi-new-employer-905`, both languages) no longer ask for the e-service's route, which no source states; it stays in their notes as practice (D23). In its place the reference says what the sources do support and what the answers get wrong: the page's "new application" and the law's extension are two names for the same application, so "a new permit, not an extension" is not correct. Nothing else in the items changed.

Checked on the 53 saved answers to item 202, each labelled by reading (does it deny the extension?) and judged again for correctness against the new reference, twice:

| | judged correct, old reference | new reference, pass 1 | pass 2 |
|---|---|---|---|
| denies the extension (40 answers) | 18 | 5 | 6 |
| does not (13 answers) | 11 | 10 | 10 |

The judge now tells the two apart; before, it called nearly half of the denying answers correct. The three that do not deny and are still "partly" send the person to Migrationsverket to choose between the two, or lose themselves in the two-year rule. The denying answers still judged correct say "not an extension" in the first line and then explain that the law's extension covers a new employment. The two passes gave the same verdict for 42 of the 53, which is this judge's usual wobble. The judge's calibration sample holds one answer to 202-en, labelled incorrect by hand for saying "a new work permit, not an extension"; its stored reference is updated with the item's, the label stands for the same reason, and the judge gave "incorrect" three times of three against the new reference. This changes how the item is scored, not how it is answered: with the prompt as it is, its correct rate will read lower than before (0 and 1 of the 12 answers of the deployed prompt in the two passes, against 6 of 12), and that lower figure is the true one.

**Left open.**
- *The fact itself.* If the e-service's extension route is to be in answers, it has to come from a source. None was found on migrationsverket.se; a page or a legal position that says it would be added to the corpus like any other.
- *The answer.* It still denies the extension in most runs. The item now measures that, so a later change to the prompt or the model has something to be tested against.

**Cost.** About $0.39 at most (balance $21.37 before, $20.98 an hour after the last call). Corrected 2026-12-06: this said $0.22, from a balance of $21.15 read straight after the runs, which had not yet counted the two judging passes; the smoke runs of that day's three merges are in the $0.39 too and cannot be told apart. Files: `private/new-or-extension-2026-12-06/` (hypothesis, both wordings, the 18 run files, the reading script, the revised reference and the two judging passes).

### Visitors at a limit (2026-12-06)

**Why.** Before the site is posted to larger groups, the question is whether five questions a day per address, and a hundred a day for all visitors, are too few. Nothing said how many visitors met either limit: the report had the questions let through, and the refusals were only tags on traces that Langfuse keeps for 30 days.

**What is counted.** Internet addresses without an account that met a limit, per Stockholm day (`daily_count`, measure `at_limit`), in three kinds:
- `asked_last`: the last question one address may ask that day was let through.
- `turned_away`: it asked again after that and was refused.
- `day_full`: it was refused because as many had been asked without an account that day as may be.

An address is counted once a day for its last question and once for being refused, however often it asks again, and as refused under the reason it met first. Asking too fast is not counted: it says nothing about whether the limits are too low.

**Why the last question is counted and not only the refusal.** The first version counted refusals only. The page tells a visitor "That was today's last question without an account" with the answer to it, so most people who use their five never send a sixth, and a count of refusals would read "the limit is rarely met" on a day when fifty addresses met it (found in review). The addresses that asked their last question are how many met the limit; those that asked again are the part that certainly wanted more.

**Addresses, not tries and not people.** A page that is refused may ask again, and a script may ask twenty times a minute; a count of refusals would mostly measure that. An address is still not a person (an office or a mobile network shares one), which the report's lines say.

**How "once a day" is known, and what is not stored for it.** The running service remembers the keys of the addresses it has counted today (the same keyed hash the day's count is kept under), in memory, at most 50,000 of each kind. They are dropped when the day has changed: with the next address at a limit, and by the service's round every ten minutes, so also when nobody asks. Nothing is added to an address's row and no new row is written for one: the database gets a number per day and kind. The other way considered was a mark on the address's row in `usage_day`. It would survive a restart, and it would be one more fact stored about an address, to be explained in the privacy notice; a rough number does not need it.

**What that costs in accuracy.**
- A restart forgets, so an address refused before and after a deploy on one day is counted twice: the refusals can read a little high on a day with deploys. (A last question is asked once, restart or not, unless the service failed it and gave it back.)
- Past 50,000 addresses of a kind in a day none is added. Each kind has its own 50,000, so a flood of one cannot silence another, and the report adds a line saying "at least" for a kind whose day reached it.
- `asked_last` is counted when the question is let through, before any model is called. If the service then fails it (an outage, the day's spend cap), the question is given back and the address stays counted, though it has a question left: on a day the site failed people the number reads a little high. It is not counted a second time when that question is asked again.
- A limit met in the last moments before Stockholm midnight can be booked to the next day: the count is written after the question's, under the day it is then.
- Two refusals of one address at the same moment, the first of which fails to be counted, can leave the address uncounted if it does not ask again.
- The service runs as one process; with several, each would count an address once.
- `day_full` can be made large by one sender: once the day's total is used up, every new address is counted with its first request, and a script that changes its address (every /64 of an IPv6 /48 is another one) is as many addresses as it likes, up to the 50,000. A sudden large number there, beside few questions, is to be read as that and not as visitors.

**Counting never changes what the asker is told.** The count is written after the question's own database transaction is settled (committed, or rolled back when the day's total is used up), in a transaction of its own on the same connection. If that fails at any point, its start and its commit included, the failure is logged by its type (no address, no key; once a minute at most, so that a count that keeps failing does not fill the log), the asker gets the same answer or the same refusal, and the address is counted the next time it meets the limit. The first version wrote the refusal's count inside the question's transaction and the total's count in a second one that could raise: a visitor refused for the total could then be told "try again in a moment" (found in review, tested).

**What the report prints.** Under the visitors' line, two lines: `at their limit  N  addresses without an account that asked the last question they may in a day; M asked again and were turned away`, and `day total used up  K  addresses without an account turned away because the visitors' questions for the day were used up`. No share: how many addresses asked on a day is not kept (an address's row goes when its day is over). `--by-day` lists the three kinds among the day's counts. A day on which only these were counted is not counted as a day "with questions" in the header.

**How to read it.** `at their limit` beside the questions asked without an account says how many addresses used all they may: many, and five a day is what stops people; the ones that asked again are those who tried anyway, a lower bound on who wanted more. `day total used up` says visitors arrived after the hundred were asked: that is the number to raise for a large post (`GUEST_DAILY_TOTAL`), within the spend cap, with the caution above about one sender.

**The privacy notice is unchanged.** It says what is kept for an address (the day's count, under a key) and that a number for everybody is kept; this adds numbers for everybody and nothing for an address.

**Code review (2026-12-06), nine findings, all changed.** The two above (a 503 in place of the refusal; refusals alone undercount). An address could be remembered as counted when the commit of its count failed: the key is now kept only once the count's own transaction has committed. A repeat refusal for the total opened an empty transaction: whether the address is already counted is looked at first. A thread that read the clock before midnight could clear what was remembered after it: the date is read under the lock and only a later day clears. The keys were dropped only with the next refusal: the ten-minute round drops them too. The header counted a day with only refusals as a day with questions. Two tests used the machine's date where the Stockholm day is meant (one of them older than this change). And the caution about `day_full` and one sender, which is in the reading above.

**Second review pass (2026-12-06), on the reworked version: seven findings.** Changed: the two kinds of refusal shared one 50,000, so a flood under `day_full` could have stopped `turned_away` from being counted for the rest of a day with nothing to show it (now a room per kind, and the report's "at least" line); a count that kept failing logged an error with every refused request (now once a minute); a test undid every patch of its fixture to undo one; a duplicated line. Kept and written down under accuracy above: `asked_last` counted for a question the service then failed, the booking to the next day at midnight, and the count lost between two simultaneous refusals.

**Not done.** The same counts for accounts at their thirty a day. (Done 2026-12-06: "Accounts at their limit" below.)

### Drift from a corrected reading: reviewed items are re-dated, not copied (2026-12-06)

**Why.** The nightly refresh has said "2 items need review" every night since 29 November. The two are `work-job-loss-three-months-201` in both languages, and they were reviewed that day: the page section they expect was read again after the parser correction (its two-column table written row by row), the words are the same, and the reference stands; the items' notes say so. The report stayed, because the drift check knows one way for a reviewed item to stop being followed, a fresh copy beside it (D17). A standing "2 items need review" also hides the night a third one joins.

**A copy would be a duplicate here.** D17's copy exists because the old item goes on testing the old wording on its own date. A corrected reading is different: the old reading is withdrawn and the new one has its period, so the item dated 20 November is already answered from the corrected text. A copy dated today would ask the same question of the same text; the dev set would count the job-loss question four times instead of twice, and every paid run would pay for it.

**What is done instead.** After review, an item whose only drift is `corrected` gets the date of the review as its `as_of`, in place, and a sentence in its notes. Nothing else in it changes. The check then finds nothing, because the withdrawn reading ended before the item's date. D17's copy remains the rule for the other kinds (a newer wording, a changed page, a source gone), where the old date tests something the new one does not.

**Checked before re-dating** (2026-12-06, no model call):
- The current readings of both page sections and of 7 kap. 3 § on production (fetched that night) have the same text hashes as the ones read here; each claim of the reference answer was read against them again.
- The same drift was found in `golden.multiturn.jsonl`, which the nightly check does not read: `multi-job-ends-903` in both languages, same sources, same review note of 29 November. Re-dated too (from 2026-11-24). The other golden files have none.
- What the date changes in the search, local corpus: for 201 in English, one of the eight sources is another (a page section first seen after 20 November takes the fifth place); the expected sources keep their ranks (6th and 1st). 201 in Swedish and both 903 items return the same lists. For 201, dating to 29 November and to 6 December give the same lists.
- The recorded queries replay unchanged (the questions are the same), and `golden-drift` reports no item needing review in any golden file.

**What it costs.** These four items are no longer comparable to the day with their earlier runs: 201 in English has one source that it did not have. The date also goes to the answer model as the question's date, sixteen and twelve days later than before.

**Not done.** The nightly check still reads the dev set only; the multi-turn file's drift was found by running the check by hand.

### Accounts at their limit (2026-12-06)

**Why.** `permitnav stats` says how many addresses without an account met a limit, and nothing about accounts. Thirty a day was set without a single account having come near it; whether it is ever met, and whether people then ask again, is the same question as for visitors.

**What is counted.** The measure `account_at_limit`, per Stockholm day, each account once per kind: `asked_last` (its last question of the day was let through) and `turned_away` (it asked again and was refused). There is no `day_full`: an account is refused for its own limit only. The maintainer's own account has no limit and is never in it; neither is the shared access token. An account made for testing is counted like any other, as its questions are in every other count of `permitnav stats`: a limit tried out with a test account shows in this number. Asking too fast is not a limit of the day and is not counted.

**How.** The same as for visitors, and now the same code: `quota.MetALimit` holds what "Visitors at a limit" describes (which keys were counted today, per kind, in memory only; the count in a transaction of its own after the question's, so that it never changes what the person is told; a failing count logged once a minute and tried again; the keys dropped after midnight by the ten-minute round). `Guests` and `Quota` each have one. The key remembered for an account is the one its day is already counted under (a keyed hash of the account's email address), which the process also holds for the day's count; nothing new is stored, and `daily_count` gets a number per day and kind.

**Considered: reading it from the day's counts.** `usage_day` already has a row per account and day, so "accounts with thirty on a day" could be a query, exact and with nothing to remember. Not done, for three reasons: the refusals are in no table, and they are half of what is asked; the rows are read against the limit of the day the report is run, so a changed limit would rewrite the past; and one way of counting for both kinds of asker is easier to read than two. What the query would do better is in the limits below.

**The same limits as the visitors' number.** A restart forgets, so an account refused before and after a deploy is counted twice that day. A last question the service then failed stays counted, though the question is given back. Two refusals at the very same moment can lose a count that failed. Fifty thousand keys per kind and day, and "at least" in the report past that.

**With few accounts the number is nearly a person.** One account at its limit on a day is one person, and the maintainer knows who has an account. For `asked_last` that is less than the table beside it holds: `usage_day` has that person's number of questions for each of the last 35 days under a key the maintainer can make from the address. `turned_away` is new: that the person asked again after their last question was in no table before, only in the trace of the refused request (the tag `kind:declined`, without text, for as long as traces are kept). Both numbers are kept as long as the other daily counts, which have no end date, and so longer than the 35 days of `usage_day`.

**The privacy notice names these counts (decided 2026-12-08).** The notice says of an account: "the number of questions you ask each day ... removed after 35 days". It does not mention this number, nor the addresses' one of the same day. Both are counts of how many, with no account, address or key, like the counts of answer kinds, which the notice does not list either. The table "The notice says" had gained a clause about the addresses' number on 2026-12-06 and, in a first version of this change, one about the accounts'; the notice says neither, so both clauses are out of the table again. Whether the notice should name them while there are few accounts is the maintainer's to say. (Decided 2026-12-08: it names them, and with them every other daily count. A new item under "Not removed", "Daily statistics", names each measure of `stats.MEASURES` in plain words (kind, language, follow-on, the judge's findings, ratings, technical counts, and the limit counts of accounts and addresses, `day_full` included); says they hold no text and no account, address or key; and says that while few people use the service a count of one on a day can still point to one person, for example that someone asked in English that day. It sits under "Not removed" because these counts have no end date, and it names the addresses' counts whether or not the server offers asking without an account now, since the rows of earlier days stay. "Last updated" is 8 December 2026. Visitors had started to arrive from Facebook groups, which is why it was settled now.

Code review (2026-12-08), eight findings. Changed: the item first named only answer kinds and limit counts, though the same table keeps the question's language, ratings and the judge's verdicts (now all named); it said the counts "say nothing about what was asked", which a count of one out-of-scope or English question contradicts (removed; the example now says what a one can tell); the addresses' clause showed only while guests were offered (now always); `day_full` was not covered (named); "Last updated" was not moved (it is); no row in the table "The notice says" (added); this paragraph's bold lead still said "unchanged" (reworded). Not changed: the account clause on a server without accounts. The notice's account sections are shown on every server, and a deployment without accounts is not run; the clause is no less true there than those sections.)

**The report.** One line after the addresses': `accounts at limit  N  times an account asked the last question it may in a day; M times one asked again and was turned away`, and an "at least" line past fifty thousand. The number summed over days is days of accounts: one account at its limit on ten days is ten, and with three accounts "ten accounts" would be wrong, so the line says "times". A day on which only this was counted is not a day with questions.

**Not exercised live.** No account has asked thirty questions in a day; the tests cover it.

**Code review (2026-12-06), eight findings: two older weaknesses and six smaller points, all changed.**
- *An account's key was remembered by the process for as long as it ran* (older). Signing in rewrites the account's address, and the export makes the key from the address of the moment; the remembered key went on counting under the old address until a restart. The key is now made each time (one read of the account, in the question's own transaction). What stays, by design: a changed address is a new key, so that day starts again and such an account can be in this number twice.
- *An account at its limit that kept asking got a database connection for every try* (older), and with this change a second transaction when the count could not be written. Every try now takes a place among twenty a minute, in memory, as an address's does; past that the answer is "too fast" and the database is not asked.
- *The report called days of accounts "accounts".* It says "times".
- *Test accounts are counted.* Said, above and at the measure.
- *The privacy table had the notice saying what it does not say.* Above.
- *"No new fact about anybody" was wrong for `turned_away`.* Above.
- *Two comments still spoke of addresses only.* Changed.
- *No test held the account's path to "a count whose own transaction cannot start still refuses in the same words".* Added, with the last question let through under the same fault.

### CI's corpus from the sources of 6 December (2026-12-06)

**Why.** `eval-corpus-2026-12-05` was the reading of 23 November with points added. CI's gates and the smoke slice searched text two weeks older than what the site answers from.

**What it is.** `eval-corpus-2026-12-06` is production's corpus after the refresh of 6 December 02:34 UTC: exported on the server (the export only reads; the file was copied out and removed there), loaded into an empty local database, and exported again from there with this change's code. Against the snapshot before it, 5,297 rows of wordings became 5,500, and every row of the difference is accounted for: 174 wordings it did not have (160 page sections, 14 law wordings; 7 law sections are new units); 23 law wordings of the old snapshot that are not in it (22 that the local history rebuild had withdrawn and production never held, and 14 kap. 10 § as it read before 1 August 2025, where the local history went one wording further back); and 52 more rows that repeat a text their unit already has (59 against 7: a page section that showed one text, then another, then the first again, kept as a closed row and a current one). 222 wordings that were current then are closed now (217 page sections, 5 law). 204 more text chunks and 7 more points.

**Position papers are left out, now by the export itself.** Production holds 228 sections of 15 of Migrationsverket's legal position papers (slice 5). No published snapshot has held them: the first ones were made before the papers were read, and the last from one of those. An export of production as the code stood would have published them for the first time, as "public source text" that nobody had decided to publish. The export now keeps only the kinds of source named in `snapshot.SOURCE_TYPES` (statute, transitional provision, ruling, web page), with a test: a position paper in the database is not in the file by text, id or download, and every wording of the other kinds is, the closed ones too. It is a list of what is in, so a kind of source added later stays out until it is named. The manifest names the kinds.

*What that costs.* CI's corpus is not what production searches in one respect: the "other" place among the sources goes to a ruling where production may give it to a paper. The dev set and the version slice expect no paper (the slice that does, `golden.interpretation.jsonl`, is not run in CI), and each group is ranked with its own statistics, so the law's and the pages' rankings are the same with and without the papers (slice 5).

*Open, the maintainer's to decide:* whether the papers may be published. They are an authority's own statements, read from public PDFs; if yes, it is one word in `SOURCE_TYPES` and a new snapshot.

**Measured** (recorded queries, no model; both snapshots loaded into empty databases):

| | dev R@5 | dev MRR | versions R@5 | versions MRR | must-find |
|---|---|---|---|---|---|
| `eval-corpus-2026-12-05` | 0.6181 | 0.4162 | 0.7500 | 0.3889 | 4 of 4 |
| `eval-corpus-2026-12-06` | 0.6181 | 0.4162 | 0.7500 | 0.3889 | 4 of 4 |

The totals are the same to four places, and that is not the same corpus measured twice: 8 of the 48 dev questions with sources have another list (5 in order only; in 3 a source among the eight was exchanged, none of them an expected one) and 1 of the 12 version questions (order only). The minimums stay as they are (0.61 / 0.41 and 0.74 / 0.38). `ruling-parts --check` passes on it. The numbers equal production's nightly gate of the same day (R@5 0.6181).

**What it does not do.** The recorded queries are unchanged (the golden sets did not change). The golden items' expected sources were not re-read against the new wordings here; `permitnav golden-drift` does that every night against production and reported nothing to review on 6 December.

**How often.** No schedule is set. The snapshot matters when the sources change under a golden item; the drift report says when that happens, and a new snapshot is then a ten-minute job (`evals/README.md`).

**Code review (2026-12-06), seven findings.** Two were the order of the work and not the code: the workflow still named the old snapshot, and the server instructions named a release that did not exist yet (the file was published and the workflow pointed at it before the pull request was opened). *Older:* the test "closed wordings are exported too" looked for a word in a filter that does not choose the wordings; the round trip now exports a closed wording and compares every wording's id on both sides. *Smaller:* the procedure said the manifest names the merged commit (it names the branch commit the file was made at); the counts above did not add up to the manifests' difference (the repeated rows and the 23rd wording were missing); the round trip compared by prefix, which held only while the paper had the last place (it now compares what was found beside the paper, in order, and asserts the paper was there); the module's first lines still said "every stored wording".

### The faithfulness judge is told the date (2026-12-06)

**The fault.** The judge read the question, the answer and the sources, and not the date the question is asked about. An answer that applies a transitional date ("registered by 1 December 2026 ... that date has passed, so the new wording applies") says something true that no source says, and the judge listed it as unsupported: 18 of 31 flags on the probes of 4 December.

**The change.**
- *What the judge reads.* A part of its own, "The date the question is asked about", between the question and the answer, when the date is known. It is the date the answer's model was told: `Answer.as_of`, set by `Answerer.answer`, carried by `CalibrationItem.as_of`. Without a date the text is what it was, to the character.
- *What the judge is told to do with it.* One rule in `judge_faithfulness.md`: "When the date the question is asked about is given, the answer may use it without a source: saying that a date a source gives has passed, or is still to come, is supported when the comparison with that date is right, and unsupported when it is wrong. Use the date for nothing else, and judge every other claim as you would without it."
- *Not changed.* The judge model and its settings; the correctness judge (it has the reference answer, and no date fault was seen there); the answer prompt.
- *The judge's version changes* (it is the faithfulness prompt's hash): verdicts before and after are told apart in `permitnav stats` by `judge_version`.

**Stored answers.** The hash kept with a stored answer (`message.context_hash`) is of the judge's text, so from this change it includes the date. The date is the answer's own, the one its judge is told, and it is also the stored column `message.as_of`: storing refuses an answer made for another date than the one stored with it, so the stored rows still rebuild the text (the test passes one answer to the store and to the judge, and reads the date from the row). Answers stored before this change have a hash made without the date, although their row has a date too. What tells the two apart is the `release` stored with each answer (the commit that served it): a rebuild leaves the date out for releases before this one. No code rebuilds these hashes today; the one that will has to know this.

**The benchmark answers carry the date their model was told:** `as_of` on every row of `evals/judge/answers.jsonl`, `known_cases.jsonl` and `faithfulness/cases.jsonl`, so the judge is measured as it runs. It is 2026-11-20 for all of them: the golden items' date when the answers were made (checked against the golden files of those commits). The loaders refuse a row without a date or with one that is not a date. Nothing else in those files changed. None of the 40 benchmark answers speaks about today, so the benchmarks can only show harm.

*A mistake of mine in the runs, found by the review.* I first stamped the rows with the day each file was made (22, 26 and 28 November), and the benchmark and calibration figures below were judged with those dates. The answers' own date is eight days or less earlier. No answer or source in the three files names a date from 21 to 28 November 2026 (searched), so no comparison could have come out differently, and the runs were not paid for again; the stored runs say so in their note.

**Hypothesis, written before the code and any paid run** (kept privately with the answers and verdicts): flags on true date comparisons fall to a quarter or less; wrong comparisons are flagged at least as often; other flags do not move beyond what two passes of one arm differ by; the faithfulness benchmark stays within one case-run of its stored run and calibration at or above 0.85.

**The paired test.** Sixty new answers (production's answer settings, local corpus, as of 6 December): 18 each to the two probe questions the flags had been on, 6 each to four others. I read all sixty before any judging: 11 state something that follows from comparing today with a date in a source, all rightly. Eight copies were made that say the opposite ("has not passed yet", and the rule that would follow). Production's judge (Gemini 3.8 Flash, low) judged all 68 twice as it is and twice with the change.

| Production's judge, judgings | as it is | wording 1 | wording 2 (proposed) |
|---|---|---|---|
| a true date comparison flagged | 12 of 22 | 0 of 22 | 0 of 22 |
| a wrong date comparison flagged | 5 of 16 | 16 of 16 | 16 of 16 |
| the 60 answers flagged for anything else | 8 of 120 | 7 of 120 | 5 of 120 |

Two things are in the first two rows. The judge as it is flags a true "that date has passed" more often than not. And it passes a wrong "that date has not passed yet" eleven times of sixteen, which was not known: without the date it cannot tell the two apart, so the flag it gives is no information either way.

**The benchmarks, and what they found.** Wording 1 was longer ("... that date needs no source, and neither does what follows from comparing it with a date a source gives: that a date has passed or is still to come, that a rule is in force or not yet, how much time is left. The comparison has to be right ...").

| Faithfulness benchmark, production's judge, three runs | stored (2026-11-28) | wording 1 | wording 2 |
|---|---|---|---|
| planted errors (22 cases), majority | 22 | 22 | 22 |
| all 40, majority | 38 | 37 | 38 |
| faithful answers flagged, case-runs of 57 | 1 | 3 | 1 |

Wording 1 flagged case 07, a faithful answer, in two runs of three. That was one case-run past what the hypothesis allowed, so I judged the 19 faithful benchmark answers six more times in each arm (a check I had not planned):

| The 19 faithful benchmark answers, six judgings each (114) | as it is | wording 1 | wording 2 |
|---|---|---|---|
| flagged | 2 | 6 | 6 |
| which | case 07 once, case 24 once | case 07 six times of six | case 07 twice, case 24 once, case 37 three times |

Not noise: with wording 1 the judge calls "From 1 June 2026, Migrationsverket also expects a comprehensive health insurance that covers the whole stay" an over-generalisation every time, where it did so once in six before. The page says it in those words and the label is faithful; the maintainer's first reading of that case had the same doubt. My reading: a rule that speaks of dates at length makes the judge read every dated sentence harder. **Wording 1 is rejected** by the hypothesis's own terms.

**One revised wording**, with its bar written before it was measured: shorter, and it says what the date is not for. It meets three of its four conditions: true comparisons 0 of 22 (at most 3), wrong ones 16 of 16 (at least 15), case 07 twice of six (at most 2) and the benchmark as stored. **It misses the fourth:** 6 false flags of 114 on the faithful benchmark answers, where the bar was 4 and the judge as it is gives 2. The three more are on case 37, "because you will stay one year, you must have, or have applied for, a comprehensive health insurance" (the law says "at most one year"): flagged three times of six here, and not in the three benchmark runs, nor in twelve judgings without the change or with wording 1. No third wording was tried: the rule was one revision.

**Calibration and the routine judge** (wording 2). `judge-calibrate`, 42 labelled answers: faithfulness agreement 90% with production's judge and 86% with the routine judge (Gemini 3.5 Flash-Lite; 90 to 93% on 26 November, 93% with wording 1 today), both at or above the 0.85 bar, both known cases right. The correctness figures (76%) are the known leniency and not this change's. The routine judge on the faithfulness benchmark: 33 of 40 by majority (32 stored), planted errors 18 of 22 (16 stored), and case 07 flagged by majority, which it was not before.

**What it comes to.** For the fault it was made for the change is large and clean: on answers of the kind the site gives now, 12 wrong flags of 22 become none, and wrong date statements, mostly passed before, are all caught. The price is a judge that is a little harder on dated sentences in borderline answers: about three more false flags in a hundred judgings of the benchmark's faithful answers, on cases a person hesitated over too. On the sixty new answers flags for other things did not rise.

**Decision: the maintainer's.** Proposed: merge with wording 2. It missed one of four conditions I set, by two judgings, and I am proposing it all the same, which is why the pull request is left open: the alternative is no change, and then the live not-faithful rate goes on counting true sentences (6 of the last 22 live verdicts were "not faithful"; how many of those are date sentences is not known, since the site keeps no text of others' questions). Not tried, and the next thing if neither is wanted: the date in the judge's text with no rule in the prompt.

**To watch after a deploy.** `faithful` by `judge_version` in `permitnav stats`: the share of "no" under the new version against the old. It is a weak reading (a handful of questions a day), and a fall would not by itself say the judge is right.

**Today is Sweden's day (an older fault, fixed here).** A question without a date was asked "as of" the server's day, which is UTC's: for the first hour or two after midnight in Stockholm, yesterday. The rules' dates are Swedish days, and the judge is now told this date as the one to compare them with, so an answer at half past midnight on 1 December would have said "1 December has not passed" and the judge would have agreed. `context.today()` is the day in Stockholm; the API and `Answerer.answer` use it. This changes what the answer model is told in those hours, and nothing else.

**Not done.** The live effect is not measured. The multi-turn items were not part of the test (the date part comes after the question, and the earlier questions are unchanged). The benchmark runs with the corrected date.

**Cost.** About $4.90 of model credit at most (balance $20.88 before the first paid call, $15.98 that evening and the next morning; the site spent $0.00 that day). Corrected 2026-12-07: this said $4.84, from a balance of $16.04 read a few minutes after the last call, which had not yet counted all of it. It covers the sixty answers, 750 judgings of them and of the benchmark's faithful answers, three benchmark runs and four calibration runs. I had estimated $2; the second wording and the added check are the difference.

**Code review (2026-12-06), seven findings, all changed.**
- *The benchmark rows had the wrong date* (important): the day the file was made, not the date the answers' model was told. Corrected to 2026-11-20; above.
- *Today was the server's day* (older). Above.
- *The stored hash could be of a date the judge was not told:* storing overwrote the answer's date with its own argument. It now hashes the answer as it is and refuses an answer whose date differs from the one stored.
- *A test held one date per benchmark file,* against the rule that a row has its own. It now checks that every row has a real date.
- *A benchmark row without a date loaded silently.* The loaders of the known cases and the faithfulness cases refuse it.
- *Two formats of the stored hash and nothing to tell them apart.* The `release` does; said above.
- *Three descriptions of the judge's input did not name the date.* They do.

### A public FAQ (2026-12-09; proposed, not published)

**Why.** Search engines see two pages, the front page and the privacy notice, and neither answers a question anyone searches for. The SEO audit of 8 December proposed one informational page; the maintainer asked for five sourced answers to common questions, kept honest by the drift check, and nothing more (no general SEO work).

**What it is** (`/faq`; `src/permitnav/faq.json`, `permitnav.faq`).
- Five questions: the salary requirement, losing a job, changing employer, family members, permanent residence. Each has a conclusion first, then its conditions, dates, transitional rules and exceptions, then its sources (the law at Riksdagen and Migrationsverket's guidance, linked to the section) and "Last checked against official sources: <date>. Describes the rules in force on that date." The date moves only when a person has checked the answer against the law and the agency's guidance in force; a drift run never moves it: the command writes nothing but its own record of what it reported (a test checks that the dates `faq.load()` reads are the same after a saved run). No lawyer has reviewed the answers, and the label does not say one has.
- Written by hand from the law and Migrationsverket's pages as they read on 9 December, not from the golden set's reference answers. A test holds that no run of twelve words is shared with the reference answer of an item the entry is tied to (shorter runs are shared by two translations of the same statute).
- No advice for a person's own case and no promise: the page says it is not legal advice and links to PermitNav for one's own situation, which says in turn that it is an AI and can be wrong.
- Served as HTML without the app's script: readable without JavaScript and without signing in, with its own title, description, canonical address and preview, and in the sitemap. A site without accounts serves it `noindex`, like every other page there. Nothing generated is ever on it: conversations and answers stay private and unlisted.

**Tied to the evals and the drift check.**
- Each entry names the golden items that ask its question (nine items, all `review: checked`), and a test holds that each item's expected sources are among those the entry links.
- Each source carries its corpus unit. The nightly `golden-drift` run reads each entry as a golden item dated by its review and reports one whose source changed as `faq:<id>`, through the same alert. It is never drafted: an FAQ answer changes only by a person's edit to `faq.json`, with a new `reviewed` date.
- The page itself asks the same question (at most every ten minutes) and marks an entry whose source changed: "A source this answer relies on has changed since it was last checked … read the sources below before relying on it." One request checks while the others are served the last result without waiting, and the check's queries stop after five seconds; if the database cannot be read, the page is served unmarked.
- A run with `--no-faq` keeps its own record of what was reported, so it cannot make the nightly run alert on an FAQ entry twice.
- An unchanged source is not proof that an answer is right. The page says so.
- All thirty sources exist in production's corpus (checked read-only). Production has no links from English pages to their Swedish originals, so a change Migrationsverket makes first on its Swedish page is seen only when the English page follows.

**The legal review.** A separate review checked every statement against the statute texts and Migrationsverket's pages, English and Swedish, on 9 December. No factual errors; 21 findings of gaps, wording and sources, all taken, with the statute text checked myself where the change rests on it. The main ones:
- *Losing a job:* the three months count from the day the employment ended, usually the last working day; they do not protect someone whose pay fell below the requirement before then (7 kap. 7 e §, "ska återkallas"); four months only when the investigation was about the permit's conditions; "you usually have three months", not a promise.
- *Changing employer:* after two years in total a permit is tied to the occupation only (6 kap. 2 a §). Working while the application is decided: the Ordinance (5 kap. 3 §) ties this to six months with the permit unless the job has ended, which Migrationsverket's page does not say. The answer gives both and tells someone in their first six months to ask; how the agency applies it is not known.
- *Family:* since 1 October 2026 conduct is assessed and a child's permit needs the consent of another parent with custody (4 kap. 4 a § with 5 kap. 17 § of the Act); a first application is made from outside Sweden; "before then it did not apply to extensions" rather than "waived".
- *Permanent residence:* "you may be granted", not an entitlement (5 kap. 5 and 7 §§ say "får"); the asylum rule applies to all decisions from 12 July 2026 whatever the time it concerns (no transitional rule); research and doctoral permits count; apply before the permit expires (5 kap. 3 a § of the Ordinance); a family member's application is decided after the worker's.
- *Salary:* the 75 percent groups in the Ordinance (5 kap. 6 b §), the 80 percent rule's own transitional provision (SFS 2026:605), and appeals of earlier decisions.

**Working while a change of employer is decided: a gap between the Ordinance and the guidance** (the maintainer's second review, 9 December).
- *Migrationsverket* (English and Swedish pages, 9 December): once you have applied, before your current permit expires, you can start for the new employer before the decision. No other condition.
- *Utlänningsförordningen 5 kap. 3 § första stycket:* someone who has had a work permit and, after the employment ended but within the permit's validity, applies for a new work permit needs no work permit until it is decided. No time held is required.
- *5 kap. 3 § andra stycket:* someone who has had a work permit for at least six months and, within its validity, applies for an extension, likewise.
- *A change of employer while still employed is an extension in law:* 6 kap. 4 a § utlänningslagen extends a work permit "om ansökan avser en ny anställning", and 5 kap. 18 § andra stycket 8 a lets the application be made in Sweden as an extension of the residence permit for work. Golden item 202's reference says the same: the page's "new application" and the law's extension are one application.
- So the six months were not wrongly carried over to a change of employer: by its words, the second paragraph is the one that covers it. What no provision covers is someone still employed with less than six months, whom the guidance covers without condition. The sources do not settle it, and how the agency applies it was not found.
- *The answer now* gives the guidance, then the two cases the Ordinance names, says that it does not mention the third, and tells a person in that case to ask Migrationsverket before starting. It does not say they may not start. The losing-a-job answer says the first paragraph's right as the Ordinance gives it (no work permit is needed while the application is decided), where it had narrowed it to "the job you applied for".
- *Restrictions on the permit:* a permit tied to the occupation only (after two years, 6 kap. 2 a §) needs no application for a new employer in the same occupation; the decision and the card show which.
- *Golden item 202* is unchanged: its reference ("you can start working … once you have applied, … provided you applied before your current permit expired") follows the guidance and is not wrong for a question that gives no time held; the FAQ adds the Ordinance's condition. An answer that also named the six months would not contradict it.

**Code review of that change (2026-12-09), five findings, all changed:** the description and the due-for-review notice said "reviewed" where the label now says "checked"; the losing-a-job sentence said "you can start the new job" without the job's own requirements (advertising first); the changing-employer detail did not say plainly that the "new application" is an extension in law, which decides the case; the no-touch test now compares the dates `faq.load()` reads; and the two command tests no longer need a database (they had failed, not skipped, without one).

**This review is not a lawyer's.** Before publication the maintainer reads the five answers; the pull request is left open for that, and nothing is deployed.

**Two small fixes with it.**
- `/privacy/`, `/faq/` and `/account/` go to the page without the slash in one step (308, a relative address), instead of the chain through the bare `http://` address. The route takes nothing from the request; a test tries `?page_path=https://…`, the open redirect a default parameter would have made (the same trap as the icon route on 1 December).
- The API's documentation (`/docs`, `/redoc`, `/openapi.json`) still opens, for development and for anyone using the API, and answers with `X-Robots-Tag: noindex`. No other route carries the header. `robots.txt` no longer keeps crawlers out of those three addresses: a crawler kept out never reads the header, and could list a linked address bare (the reason the account page was never disallowed). *Changed on 2026-12-25 (XIA-132):* the production site (`PERMITNAV_ENV=production`) no longer serves them, nor `/docs/oauth2-redirect`: they answer 404. Scanners read `/openapi.json` and then tried every route in it. This is for less noise in the logs, not protection: the routes can be read in this repository, and sign-in and the limits do that work. Everywhere else they open as before. To reconsider if outside developers are meant to build on the API.

**Code review (2026-12-09), five findings, four changed.**
- *The docs' header was never read* (important): `robots.txt` kept crawlers out of them. Above.
- *A slow database could hold up every request for the page* (important): the check held a lock while it ran. Above.
- *One link opened another section than the one watched* (important): the permanent-residence requirements are part of the extension page's section "You were granted your current permit after 1 June 2026", which is the unit watched; the link had pointed at the heading "Application for a permanent residence permit". The link now opens the watched section, and a test holds every Migrationsverket link to its unit.
- *`--no-faq --save` overwrote the nightly run's record* (nit). Above.
- *"Last legally reviewed" may read as a lawyer's review* (nit): left to the maintainer, who changed it to "Last checked against official sources" on 9 December.

**Checked.** Tests, the rendered page at desktop and phone width and in dark mode, and every source link and its anchor (all 30 resolve).

### A source that does not answer does not skip the night's checks (2026-12-10)

**What happened.** The register of statutes (rkrattsbaser.gov.se), which dates the amendments, did not answer at 02:40 or that morning; both pages timed out. The refresh reported the failure, as it should, and then stopped: the retrieval check on the live corpus and the drift report (the golden items and, since the day before, the FAQ) did not run. They were run by hand that morning: two golden items needed review, no FAQ entry did.

**What changed.**
- `deploy/refresh.sh`: a failed step is still reported as an ERROR (the "refresh failed" alert), and the checks then run on the corpus as it now is. A source that could not be fetched leaves its last reading in place, so after a failed fetch the checks are as meaningful as on any other night. After a failed ingest or index the corpus may be partly updated, and the retrieval check's report says so, so that a low result is not read as a regression. An unexpected stop during the checks is still reported as one.
- `permitnav fetch`: a register page that did not answer (a timeout, a network error) is tried once more after five minutes (`SFSR_RETRY_SECONDS`), once for all that failed. A short outage then costs nothing; a long one is still reported. A page that answered wrongly (a 404, a changed layout) is not tried again: it would fail the same way.
- The wait fits: a refresh takes about ten minutes (02:30 to 02:40 these nights) against systemd's limit of two hours.

**Not changed.** A register that is down stays an ERROR, not a warning: while it is down, the dates of new amendments are not checked, and that should be seen.

### Statutes without chapters (2026-12-11, citizenship step 1a)

The maintainer chose Swedish citizenship as the first area beyond the current scope (adults and children, acquisition, loss and regaining), to be built in steps: sources, golden items, retrieval, answers, public text. The Citizenship Act (2001:82), the citizenship ordinance (2001:218) and the Ordinance on the citizenship test (2026:451) number their sections without chapters ("11 a §"), and the code assumed chapters everywhere. This step makes such statutes readable; it adds no source. Until the citizenship sources are ingested, `references.IN_CORPUS` keeps their sections out of the named-section lookup, so a question naming "11 § medborgarskapslagen" neither skips the relevance floor nor replaces the search (nothing could be found for it).

- **Unit ids** have no chapter part: `sfs:2001:82/11a§`. `references.CHAPTERLESS` lists the statutes; `unit_id`, the answer context's section reading and the reference finder follow it.
- **References.** Inside a chapterless statute a bare "13 a §" is its own section. Elsewhere one counts only with the statute's name after it ("11 § medborgarskapslagen", "lagen om svenskt medborgarskap", "lagen (2001:82)", "the Citizenship Act"): a question's bare "2 §" could be any statute's and is not guessed. A name after a list counts for the whole list ("11 § och 12 § medborgarskapslagen"; "sections 11 and 12 of the Citizenship Act"). The Citizenship Act cites the Aliens Act in long lists ("5 kap. 3 eller 3 a § eller någon av 3 d-3 h §§ eller 6 § eller 12 kap. 18 § utlänningslagen"): a bare section joined to a chaptered one shares its chapter, and the name at the end gives the statute; a chapter whose statute is not named or not known is left out rather than taken as the Act's own. On the three statutes as fetched: 62, 28 and 11 references found, no warnings. A question that names sections of several statutes keeps the order it names them in.
- **Dates "or earlier".** The Act's language provisions (13 and 13 a §§) have three wordings at once: the one in force, one from "1 October 2027 or an earlier day the government decides", and one from "a day the government decides". A date that may come earlier is only the latest date, so the parser treats it like an undecided one: the wording in force stays in force ("ends", undated) and the coming ones never apply until a day is set ("starts"; retrieval skips them, as before). Of the two undecided coming wordings of a section only the later is kept, as the parser always did for two wordings from the same (unknown) day; neither can reach an answer, and a decided date replaces the marker in the consolidated text, which the nightly fetch picks up.
- **Headings.** A subheading ending in a bracketed term ("Förvärv av svenskt medborgarskap efter ansökan (naturalisation)") was taken for the end of the section before it; a one-line block ending in ")" that leads into a section is now a heading, unless it ends in a citation ("(2005:716)"). The Aliens Act and Ordinance parse exactly as before (all 780 and 325 wordings compared).
- **Aliens statutes unchanged, one exception** (every section's references compared before and after, under two hash seeds): the order of the sections a text names was decided, for ties, by a set, so it changed with the process's hash seed (12 sections' lists differed between two runs; the retriever looks up the first three named). Ties now follow where the text first names the section.
- **The register** treats an in-force date "or an earlier day the government decides" as pending too, so the act's wordings and transitional points stay undated rather than start on a date that is only the latest.
- **No older wordings.** The history walk reads chapter and section numbers out of the amending acts; for chapterless statutes it is skipped and says so. The Citizenship Act's changes of 6 June 2026 apply without transitional provisions, also to pending applications, so the older wordings matter less than for the Aliens Act; they can be added later.

### Citizenship sources (2026-12-12, citizenship step 1b)

**Added.** The Citizenship Act (2001:82), the citizenship ordinance (2001:218) and the Ordinance on the citizenship test (2026:451), fetched from the Riksdag with the Aliens statutes and their registers; Migrationsverket's citizenship pages (applying as an adult, a child or a Nordic citizen, keeping, regaining and being released from citizenship, waiting for and getting a decision; 24 Swedish pages and their English versions, 287 sections); and the Migration Court of Appeal's rulings that cite the Citizenship Act (122 rulings in scope instead of 97, from 2009 as before). `references.IN_CORPUS` now holds every statute the finder knows, so a question naming "11 § medborgarskapslagen" is looked up.

**Rulings without section links.** The Act's sections were renumbered on 6 June 2026 (the old 12 §, shorter residence periods, is now about children), and only the current wordings are stored (no older wordings for statutes without chapters, step 1a). A ruling's "12 § första stycket 3" would therefore link to the wrong text, so citizenship rulings are kept, dated by their decision, without `cites` links to the Act; their links to the Aliens Act stay. For the same reason the retriever does not follow a ruling's citations of the Act (the second search's "follow citations", the paper filter). The links can come with the older wordings.

**Undated until the register answers.** The register (rkrattsbaser.gov.se) has not answered since 10 December, so the Act's amendments of 2026 have no in-force dates yet; their wordings count as in force (they are), and the dates are filled in when the register answers. The language sections' coming wordings stay out of answers (step 1a).

**Measured before merging** (the eval corpus `eval-corpus-2026-12-06` in a scratch database, the citizenship sources ingested and indexed on top, recorded queries, no model calls): dev R@5 0.62 and MRR 0.42 before and after, the four must-find items still found; the version slice R@5 0.75 and MRR 0.39 before and after. Three items moved: one dev item's second expected source fell from rank 9 to beyond 10, two version items swapped places inside the top five. Spot checks in both languages (residence period, income, keeping another citizenship, a child's application) found Migrationsverket's citizenship pages, 11 § and rulings first. Weak: "I applied in March 2026, do the new rules apply?" found Aliens Act transitional provisions; the plainest statement that the new rules apply to pending applications is in Migrationsverket's news archive, which is out of scope. The golden items (step 2) will measure it.

**Not yet.** The answer prompt still names citizenship as out of scope (step 4), so until then a citizenship question is declined, now with citizenship sources found. The CI eval corpus does not hold the new sources; a new snapshot comes with the citizenship golden items.

**The register with new statutes.** A statute whose register page is missing (the three new ones, until the register answers) or unreadable is reported and skipped; the others are still applied, so the Aliens statutes keep being dated and new amending acts still raise their alert. A register page with no amending acts is still read as a format change (all five statutes have been amended; the test ordinance by SFS 2026:1194), and now stops only that statute.

**Also fixed.** `ingest --source riksdagen` (and `sfsr`) rebuilt the rulings' links from the latest ruling download, which can hold rulings not stored yet (here, the newly in-scope ones): a foreign-key error stopped the ingest. Only stored rulings are relinked now; the others are linked when the ruling ingest stores them.

### Citizenship retrieval (2026-12-12, citizenship step 3)

**Statute names and parts in headings.** Every Aliens Act chunk starts with its chapter title ("6 kap. Arbetstillstånd, 2 §"), which ties a section to its subject for both searches. A statute without chapters had only the subheading directly above a section, so most sections started bare: "11 b § Försörjningskravet i 11 § första stycket 5 är uppfyllt om …" never says citizenship, and the income section was not found in either language. A section of a statute without chapters now gets the statute's name and the last subheading before it, the part it sits in, as a chaptered section gets its chapter title: "Lag (2001:82) om svenskt medborgarskap, Förvärv av svenskt medborgarskap efter ansökan (naturalisation), 11 b §". Chaptered headings are unchanged. The heading is also what the site shows for a source.

**A changed heading rebuilds the chunks, at index time.** Chunks are built once per wording and start with the heading, so a heading change on an unchanged wording left the old chunk text. `index` now finds wordings with a `structure` chunk that does not start with its unit's heading, builds their new text and point chunks, puts the new heading in front of their descriptions (kept: they cost a model call), embeds all of these first and then swaps them in with their vectors in one transaction (`indexing.rebuild_stale_headings`). Both searches join the vector table, so a chunk without a vector is found by neither: building first and swapping last means a wording is never without findable chunks, and a failed embedding changes nothing. It runs after the routine embedding, so a failure cannot hold new wordings back (it is reported and `index` exits 1, which the refresh reports), and 50 wordings at a time; the number of vectors returned is checked. Ingest only stores the new heading; `index --no-embed` leaves stale chunks for the next full run; `fixed500` chunks hold no heading and are left alone. A read-only check found no stale chunk on the live corpus before this change, so the night after the merge rebuilds only the three citizenship statutes (about 100 wordings). Web page sections whose heading Migrationsverket changes are rebuilt too, where before their chunks kept the old heading.

**One part per section.** A unit has one heading (the store keeps the last wording's), and its chunks are built from it, so a section's part is the subheading in force today for all its wordings, whichever order they come in. A part that only starts later does not replace it; a section's own subheading is its part. (Its own subheading follows the last wording, as it always has for chaptered statutes.)

**Measured** (scratch corpus as in step 1b, recorded queries with translation as in production; the queries for the citizenship items are recorded in `evals/queries.citizenship.json`, 12 translations, no measurable spend):

| slice | before | after |
|---|---|---|
| citizenship (24 draft items) R@5 / R@10 / MRR | 0.79 / 0.88 / 0.52 | 0.85 / 0.92 / 0.56 |
| citizenship, law items R@5 | — | 0.95 |
| dev R@5 / MRR | 0.62 / 0.42 | 0.62 / 0.42 |
| versions R@5 / MRR | 0.75 / 0.39 | 0.75 / 0.39 |

The income items now find 11 b § (ranks 4 and 4) and the Swedish spouse item finds 11 a § at rank 2. One loss: for "fined 60 day-fines, can I become a citizen?" 11 a § now outranks 11 §, whose fourth point (an orderly and honourable life) the question does not word; Migrationsverket's conduct section is still found (ranks 3 and 1). Still not found: the Swedish dual-citizenship question finds the release pages ("befrias") instead of "Sverige tillåter dubbelt medborgarskap", a page question for later.

**Targets.** The citizenship slice must keep R@5 ≥ 0.80 and MRR ≥ 0.50, with the income items (`cit-income-1103-en`, `-sv`) found. They become a CI gate (`retrieval-eval`) once the items are checked and the eval corpus snapshot holds the citizenship sources; until then they are checked by hand on a scratch corpus before a change to retrieval.

### Citizenship in scope for answers (2026-12-12, citizenship step 4)

**Change.** Rule 7 of `prompts/answer.md` now names Swedish citizenship as covered: how it is acquired (at birth, by adoption, by notification or by application, for adults and for children), keeping, losing, regaining or being released from it, and a declaration of citizenship; the opening line names it too. "Citizenship" left the list of other topics. The removal clause (a final expulsion decision, or refused asylum and no permit) also covers citizenship questions, its exception for a person who holds a permit today (or is a Swedish citizen) covers their questions about their own citizenship too (a relative's case with a final decision is still declined), the intake prompt (multi-turn rewrite) names citizenship and keeps time in Sweden and citizenships among the facts to carry over (not convictions or refugee or protection status: the privacy notice does not cover criminal-offence data or details that can reveal grounds of persecution, so intake is not told to carry them into the stored situation; revisit with the privacy notice in step 5), and the fixed reply when nothing relevant is found (`NOTHING_RELEVANT`) lists citizenship. One sentence keeps the citizenship question of a refugee, a person with protection status or one with temporary protection in scope (for example the seven-year period) while getting, keeping or losing refugee or protection status stays out. Nothing else changed: no retrieval, model or code change.

**Hypothesis, written before the paid runs.** Expected: the citizenship items are answered, and can-i-apply asks one follow-up question; the dev set's out-of-scope items stay 16 of 16 and its totals stay within the spread of runs. Could get worse: dev item 604 (a refugee's family) answered because of the refugee sentence. Rejected if dev right kind or judged correct fall by more than the spread of runs.

**Answers** (production's answer model and routine judge, local corpus = eval-corpus-2026-12-06 plus the citizenship sources; the first three baseline runs started about 15 minutes after the others, runs 4–6 started together):

| | as deployed | rule 7 with citizenship |
|---|---|---|
| citizenship, right kind (of 24) | 3 (one run) | 23, 20, 22 |
| citizenship, judged correct (of 24) | 3 | 23, 23, 21 |
| citizenship, faithful | 3 of 3 | 24, 24, 24 of 24 |
| dev, right kind (of 64) | 54, 54, 54, 51, 54, 53 (mean 53.3) | 54, 49, 52, 54, 56, 56 (mean 53.5) |
| dev, judged correct (of 48) | 41, 41, 41, 40, 42, 43 (mean 41.3) | 37, 40, 39, 41, 43, 42 (mean 40.3) |
| dev, out of scope kept (of 16) | 16, 16, 16, 16, 15, 16 | 16 in all six |

After three runs per arm the dev set looked lower (right kind 49–54 against 54, 54, 54), spread over permanent-residence items whose answers had no citizenship source; three more runs per arm did not repeat it, and no dev item loses two or more of six runs in right kind (401-sv gains two). In judged correct, 105-en (working while an application is pending) falls from 4 to 1 of 6 and 204-sv from 6 to 4, while 104-en rises from 0 to 2; 105-en's right kind is 0 of 6 in both arms. Item 604 stayed out of scope in all runs.

**Left on the citizenship slice.** `cit-dual-1108-sv` is "not settled" in all three runs: the Swedish dual-citizenship page is not retrieved (the known gap from step 3). `cit-can-i-apply-1112` lists the rules and then asks, instead of asking first, in three of six answers. One "incorrect" verdict on `cit-swedish-test-1104-en` was the judge's: the answer says the sources do not state whether a Swedex result taken before 31 December 2026 still counts afterwards, which is true of the sources; the reference states it as fact.

**After the runs** (code review): the opening line, "for out-of-scope questions" instead of "for such questions" (which could be read as the citizenship sentence before it), regaining, birth, adoption and declarations, the removal clause and its exception, and `NOTHING_RELEVANT` were added; the runs above measured rule 7 without them. The relevance floor (0.55) was checked against citizenship questions without model calls: the 24 golden questions and ten short ones ("Dubbelt medborgarskap?", "Medborgarskap?") all clear it; the lowest is "Citizenship test" at 0.583, about the margin of the dev set's lowest in-scope question (0.589). No Migrationsverket citizenship URL is dropped by the crawler's out-of-scope words (asyl, skydd …).


**Confirming runs on the final prompt** (three each, started together):

| | final prompt |
|---|---|
| citizenship, right kind (of 24) | 23, 23, 23 |
| citizenship, judged correct (of 24) | 22, 23, 23 |
| citizenship, faithful | 22, 24, 24 of 24 |
| dev, right kind (of 64) | 55, 52, 56 |
| dev, judged correct (of 48) | 38, 40, 40 |
| dev, out of scope kept (of 16) | 16, 16, 16 |

Within the six-run ranges above. The two unfaithful answers each add one small unsupported claim (that the language requirement does not apply in a case the source limits; that Migrationsverket assesses visits case by case).

**`also_accepts` (maintainer decision 2026-12-12).** Rule 5 has no citizenship case, so "Can I apply for Swedish citizenship now?" often states the general rules and then asks. Rather than tune rule 5 on one item, a golden item may now list other kinds that count as right (`also_accepts`, checked by `scripts/validate_golden.py`); `cit-can-i-apply-1112` accepts `answered`, and its reference says a short statement of the rules that ends by asking passes while a full answer that never asks does not. The judge keeps that line: in the confirming runs one Swedish answer that never asked counted as the right kind and was judged incorrect.

**Cost.** About $5.3 for fifteen dev runs and seven citizenship runs (balance $15.31 → $10.03, including the live site's use).

### Citizenship golden items in the nightly drift check (2026-12-12)

The refresh now checks `evals/golden.citizenship.jsonl` for drift as well, as a second check
beside the dev set's (`deploy/refresh.sh`, `drift_check`). It is a separate run with `--no-faq`,
not a second `--file` on the existing run, for two reasons. The record of items already reported
is kept per set of files, so widening the existing run's set would have reported every dev item
already reported again as new. And the public FAQ is checked once, with the dev set. The two
checks' new items go out in one WARNING (`refresh drift: golden drift: …; citizenship golden
drift: …`), which raises the same alert (its filter matches "refresh drift:"). One WARNING, not
one per check, because the alert notifies at most once an hour: a second WARNING seconds later
could go unseen while its items were still saved as reported. Each set is saved only after that
WARNING is logged. (Found by `/code-review high`.) The image now carries the
citizenship file (Dockerfile, .dockerignore). On the scratch corpus the check reports 0 items
needing review. As before, a clean drift check is not proof that the items are legally right,
and it never changes an item's review date.

### Citizenship questions in the FAQ (2026-12-13; drafted, awaiting the maintainer's review)

**What.** Five citizenship entries beside the five work-permit ones on `/faq`: residence time,
income, Swedish and knowledge of society, dual citizenship, and children. The page groups the
entries by topic (`topic` in `faq.json`, `faq.TOPICS`), each group under its own heading. Its
title, description and front-page link name both topics.

**How they were written.** By hand, from the Citizenship Act (lag 2001:82) and Migrationsverket's
English citizenship pages as they read in the corpus, the same way as the first five: not from
the golden set's reference answers. The 12-word test caught two clauses that shared a statute's
wording with a reference answer (the spouse's five years, the six months of social assistance);
both were reworded. Each entry is tied to checked golden items (residence and absence; income;
the Swedish test and civics; dual citizenship; the child of a new citizen), and their expected
sources are among the entry's links.

**Choices worth checking.**
- *Where the sources differ, both are given.* The Act counts the three years without social
  assistance back from the application (11 b §); Migrationsverket's page counts them from the
  decision. The answer says so and tells someone near the limit to ask.
- *The coming Swedish test is not dated.* Two amending acts change 13 and 13 a §§ (2026:448 and
  2026:449), and the corpus kept only one coming wording (a parser gap, closed the same day:
  "Two coming wordings of one section" below). The answer says
  that a test in Swedish is coming and will become the main route, gives Migrationsverket's "a
  few years", and gives the Swedex date as the agency states it. It does not say when the route
  through another test ends.
- *Attributed, not asserted.* The 18–67 range for the maintenance requirement, the exemption of
  Nordic citizens and of stateless people born in Sweden under 21 from the knowledge requirement,
  and the warnings about dual citizenship are Migrationsverket's, and the answers say so.
- *Children.* Only a parent who becomes a citizen by notification can bring a child along
  (10 §); after an application, the child needs one of its own (12 §), as Migrationsverket's
  page says. No income requirement for children: 12 § has none.

**Checks.** On the scratch corpus the drift check finds no entry needing review. All twenty
source units exist in production's corpus, and their current texts are identical to the ones the
answers were written from (compared by hash, read-only). Riksdagen's page for the Act has an
anchor for every section linked.

**Not yet.** No lawyer has reviewed these answers. The maintainer reads them before publication;
the `reviewed` date moves to the day of that reading if it is later.

### Citizenship retrieval in CI (2026-12-13)

**Snapshot.** `eval-corpus-2026-12-13`, exported from production after that night's refresh
(the export only reads; the file was removed from the server and the container), loaded into an
empty local database and exported again on this branch: 4,843 units, 8,493 chunks, now with the
Citizenship Act and Migrationsverket's citizenship pages. Production's citizenship headings and
chunks were already rebuilt before that night (38 of 45 law chunks start with the new heading,
as in the scratch database); the refresh reported no changes.

**Numbers on it.** The dev slice and the version-dependent slice give what they gave on
`eval-corpus-2026-12-06` (dev R@5 0.6181, MRR 0.4150, the four must-find items found; versions
0.7500, 0.3889), so their minimums stay. The citizenship slice gives R@5 0.8542, MRR 0.5565, over
the targets of step 3 (0.80, 0.50).

**The gate.** A third step in the retrieval job: `permitnav eval --file
evals/golden.citizenship.jsonl --queries evals/queries.citizenship.json --min-r5 0.85
--min-mrr 0.55 --must-find cit-income-1103-en cit-income-1103-sv`: the minimums just under the
snapshot's numbers, as for the other two, and the income items finding 11 b §, as step 3's
targets ask (found by `/code-review high`; both pass on the snapshot). The citizenship queries
were recorded again: the first recording was made while the items were drafts
(`include_drafts`), which a CI run without that flag refuses. Same vectors, the translations
asked again (12 calls, $0.0011); same numbers.

**The smoke job** moves to the new snapshot too, and runs only on main, so it was run locally on
the snapshot before the merge (found by the second `/code-review high`): the dev smoke slice
12 of 12, the kinds slice (`golden.kinds.jsonl`, no failure allowed) 4 of 4, about $0.035.

### Two coming wordings of one section (2026-12-13)

**The gap.** Medborgarskapslagen 13 and 13 a §§ each carry three wordings in the consolidated
text: today's (2026:447), ending by 1 October 2027 at the latest; one from 2026:448, starting by
that date ("eller den tidigare dag som regeringen bestämmer", which the parser treats as
undecided); and one from 2026:449, starting on a day the government decides. The parser's
same-day rule (keep the later of two wordings of a unit with the same start) saw two wordings
with no start and dropped the 2026:448 one, and every ingest of the Act reported it as a
conflict.

**The fix.** Wordings waiting for a start are told apart by their amending act as well; two
from the same act are still one read twice. The store needed no change: such wordings take no
part in its one-wording-per-day rule, and it matches wordings by text. Nothing that answers
questions sees them either (they never apply on a date), so answers do not change; the corpus
and the Act's history are now complete.

**Checked.** Parsing today's text of all five statutes in scope with the old and the new parser
differs by exactly the two 2026:448 wordings, and the two conflicts are gone. Ingested into a
scratch copy of the citizenship corpus: two wordings added (logged `added`), a second ingest
finds nothing new, and the drift check (citizenship items and the FAQ) finds nothing to review.
Production takes them in at the first nightly refresh after the deploy.

### Citizenship position papers from Lifos (2026-12-13)

**Decision.** One Lifos position paper is added for citizenship: RS/014/2021 (version 2.0,
revised 2026-06-12), the migration-law consequences of Sweden's recognition of Palestine. Its
section 6 answers a question nothing else in the corpus does: the stateless applicant's
advantages for citizenship (five years' residence, 11 a §) apply only to Palestinians without
Palestinian citizenship. The maintainer chose it from a shortlist of the papers that are mainly
about citizenship or have a section on it (searched in Lifos by title and by the subject
"Medborgarskap", cross-checked against lagen.nu's index):

- *RS/003/2023, assessing statelessness* (version 2.0, 2026-06-15): left out for now. It cites the
  Citizenship Act's sections as they were numbered before 6 June 2026 (7 §, 8 §, 11 § 4 b), so
  an answer could cite them wrongly, and it says it is not updated for the EU migration pact.
- *RS/008/2023, waiting period after activity in an organisation guilty of grave abuses*: left
  out. MIG 2019:11, MIG 2023:8 and Migrationsverket's page already cover it, and it cites the old
  11 § 5.
- *RS/003/2025, criminal-record searches*: left out. Its one citizenship point (a search is
  always made from 15) is on Migrationsverket's page.

**Checked.** The paper parses into eight sections; on a scratch corpus a Palestinian
citizenship question, in English and in Swedish, finds section 6 at rank 8: the position
papers' one slot, inside the eight sources an answer gets. Production fetches and ingests it at
the first nightly refresh after the deploy.

### Dual citizenship without the word (2026-12-14)

**Problem.** Asked without the term, as "Måste jag avsäga mig mitt nuvarande medborgarskap om
jag blir svensk medborgare?" or "Can I keep my old citizenship if I become Swedish?", the
question missed Migrationsverket's dual-citizenship section (rank 5 to 24, the answer gets 8):
in meaning and in words it is close to the pages and sections on keeping or giving up
*Swedish* citizenship (14 §, 15 §, the release pages), and those filled the places. With the
production model both questions were answered "the sources do not say", one after a second
search. The section's own text is not the cause: without its part on risks it scored 0.01
higher at most. Asked by name ("dubbelt medborgarskap", "dual citizenship") it ranks first.

**Decision.** A search term the question implies (retrieval/terms.py): when a question names its
own current, old or previous citizenship ("mitt nuvarande medborgarskap", "my old
citizenship", not "the current citizenship requirements" or one's former Swedish one) or its
home country's, and Sweden or becoming Swedish, and does not already say dual or multiple, the first search adds "(dubbelt medborgarskap)" to a Swedish
question and "(dual citizenship)" to an English one. Only the search sees it: the question the
answer model reads, the trace and a tool's own search (`search_types`, a query the model wrote)
are unchanged.

**Measured** on `eval-corpus-2026-12-13`, citizenship slice with two new guard pairs
(cit-dual-keep-1115, cit-dual-home-1116; 32 items): R@5 0.73 → 0.89, MRR 0.53 → 0.66. The term
is added to the six dual-citizenship questions only, none of the other golden sets' questions,
so every other item ranks as before. Every dual-citizenship item now has the section in its
first three and is a must-find in CI.

**Considered.** A general fix, likely questions generated for every page section and searched
beside the text, would cover other gaps of this kind, at the cost of a model call per section
and a new ranking to measure; not built until a second gap shows the pattern. A hand-written
term is the first of its kind here: add another only with a golden item that misses without it.

### Bounded container logs (2026-12-14)

**Problem.** The API's and Postgres's logs were Docker's json-file logs with no limit. The API's
was removed only when a deploy recreated its container, and Postgres's never, since its
container is not recreated. Both could hold text:
- uvicorn logs an unexpected error ("Exception in ASGI application", a failed startup or
  shutdown) with its message and traceback, and asyncio and crashed threads print their
  exception's text;
- Postgres logged each client error's message (which can quote an input value), its DETAIL
  (a failing row or key) and the statement, and most of ours carry their values inline (1 of
  803 logged statements used bind parameters).

A read-only check found no email address in either log. 777 of the 803 database errors were
refresh conflicts on public legal text.

**Decision.**
- *Postgres logs nothing from requests:* `log_min_messages=log`. Client errors (ERROR) are not
  logged; its start, stop, checkpoints and anything FATAL still are, and `log_error_verbosity=terse`
  drops their DETAIL (for a crashed backend, the statement it was running), and
  `log_min_error_statement=panic` drops the STATEMENT line of a FATAL that ends a running query. The API already logs each
  database error by type and place, which is what a fault needs to be found. Tried locally:
  a duplicate key, a bad uuid and a syntax error, each quoting a value, left no line.
- *No error text in the API's or the CLI's log:* `permitnav.textless.install` sets a log record
  factory once per process, at the API's import and at the start of the CLI's `main` (the
  container runs `permitnav migrate` before uvicorn).
  - A record carrying an exception keeps the first line of its logger's template (never its
    arguments), plus the exception's type, the types it came from and `_place`.
  - A record whose text is a traceback (uvicorn's startup and shutdown failures) keeps its type
    and frames.
  - An exception or a traceback as the message, as an argument, or inside a list, tuple or dict
    argument, is replaced by its type and place. A traceback's type is read only from its header
    line, never from the message lines after it.
  - Exceptions whose message is fixed wording (`@textless.plain`: `Misconfigured` for settings,
    the ledger's, the spend cap's, sign-in's and account deletion's reasons) keep that wording,
    because the operator needs it; every other kind keeps only its type.
    Setting checks raise `Misconfigured` (a RuntimeError and a ValueError), the refresh's
    fetchers `Public`. A traceback's header keeps its wording only for these, by full name.
  - The factory never raises in the caller: if a record can't be made textless, it says so.
  - Not covered either: an exception more than two containers deep, or in a namedtuple or deque.
  - Uncaught errors in the main thread or another thread, and "unraisable" ones, are routed into
    logging (`sys.excepthook`, `threading.excepthook`, `sys.unraisablehook`), so they pass
    through it too.
  - Not covered: a library that builds a message from an exception itself (an f-string) before
    logging it. The notice says so.
  - It formats nothing, so a bad template fails in the handler, as before, not in the caller.
  - This is `_crashed`'s rule made general.
- *Size caps* in `deploy/compose.prod.yml`, because Docker cannot remove by age.
  - API: 4 × 5 MB. It writes about 620 KB a day even when idle (health checks), so the cap
    holds at most about a month, and less when busy.
  - Postgres: 2 × 512 KB, of its own lines only.
  - Caddy: 2 × 1 MB, startup lines only; access logs go to files (30 days, above).
- The notice and the Account page say: the application's log "at most about a month, less when
  the service is busier"; the database's log "nothing from requests".

**Considered.**
- The journald driver with retention by age gives an exact period, but it needs host
  configuration through the startup script and a Terraform apply.
- Postgres `terse` with no statement logging: the one-line message can still quote a value.
- A sidecar or a log service is more infrastructure than the problem needs.
- Disclosing "no fixed period" (PR #170) is replaced here, because a bound is cheap.

**Cost.** The first deploy recreates the Postgres container, for a few seconds. Its data is on
the `pgdata` volume, and the old log goes with the container. A database error is found from the
API's line (type and place) rather than Postgres's.

### A ruling's passage with what the ruling decided (2026-12-15)

**The failure.** A live answer flagged by the automatic check said the Migration Court of Appeal "has allowed a waiver of the residence requirement because of a marriage to a Swedish citizen" in MIG 2015:7. The ruling's outcome is in three places: the court's account of the old rules (a waiver *may* be given to a spouse), the headnote (not on that ground once the marriage has ended), and the assessment (a waiver *was* given, on special reasons: a widow with two children who are Swedish citizens). The answer model had the first only: the court's own text gets no note, and no passage carried the outcome. The judge, reading the headnote, said no waiver was given at all. Both erred for the same reason.

**The change** (`parsing/ruling_parts.py`, `framed`; `answering/context.py`). With `ANSWER_RULING_NOTES` on, a ruling's passage comes with what it lacks of three things, in the ruling's order and joined by "[…]": the headnote, the appeal's first sentence (who appealed the lower court's judgment and what they asked for: "Migrationsverket överklagade migrationsdomstolens dom och yrkade att …"), and the holding. A passage that holds part of one of them is widened to hold all of it, so nothing is cut or repeated. Every word is the ruling's own, so it goes into the source's text: the judge, the quotation check and the citations see what the answer model sees. The model's copy notes every stretch as what it is, the court's own text included (framed, it stands beside the parties' words), and the holding's note says when the appeal decided is Migrationsverket's alone (any other appeal or cross-appeal in the appeal part keeps that out). An answer that copies that sentence has it removed, like a note. Off: every passage as stored, as before.

On eval-corpus-2026-12-13: 683 of the 797 ruling passages are framed (median +609 characters, mean +775). Of the 107 rulings with a holding, 88 get the appeal's sentence; the other 19 have no appeal part of their own (the earlier instances in one part) or another wording, and their holding is shown without who appealed.

**Why the appeal's sentence.** Framed with the headnote and holding alone, the widow question was answered "her appeal was refused": the holding is only "Migrationsöverdomstolen avslår överklagandet", and the appeal was Migrationsverket's, against a lower court that had granted citizenship.

**Measured** (Claude Haiku 5.5, eval-corpus-2026-12-13, notes on, judged; the 10 regression items and 4 invented questions on MIG 2015:7 and MIG 2011:18, scratch, not golden items; 5 runs, 70 answers a row):

| | correct | partly | faithful |
|---|---|---|---|
| main | 53 | 1 | 61 |
| framed, before the review fixes | 63 | 4 | 67 |
| final, run 1 | 61 | 6 | 60 |
| final, run 2 | 58 | 6 | 65 |

The two runs of the same final code differ by 5 faithful answers: at 5 runs, a difference of that size between versions is noise. On the questions the change is for, no final answer reversed MIG 2015:7's holding. Main answered the ended-marriage question 0 of 5 ("the excerpt does not show the decision", once the reversed holding); the final framing answered it 4 and 1 correct, the rest partly: the court's rule stated right, the waiver it then gave on special reasons left out. A spouse abroad (MIG 2011:18, refused): 5 of 5 in both runs (main 0).

**Known limits.** On "my Swedish husband died: can I still get a waiver?", some answers still misread the outcome ("the court refused the waiver", "the ruling concerned a divorce"), in 1 to 3 of 5 English answers a run; the judge, reading the framed text, marked those unfaithful. The outcome depends on who appealed and on a second ground the headnote does not decide. The 19 rulings without the appeal's sentence keep the bare holding.

### A waiver without the word (2026-12-16)

**The gap.** SFS 2026:447 renumbered the former 12 § of the Citizenship Act (the waiver of the residence requirement, the rule MIG 2015:7 and MIG 2011:18 applied) as 11 c § and rewrote it: naturalisation "om det finns särskilda skäl" when the requirements in 11 § are not met. The new section never says "dispens", the word people and the rulings use. A waiver question ("a waiver of the residence requirement", "dispens från hemvistkravet") did not find 11 c § in the first 10; the same question asked "for special reasons" found it 1st or 2nd. In this week's ruling eval runs 11 c § was among the sources in 0 of 88 answers on MIG 2015:7 and MIG 2011:18, so an answer could give the repealed rules' ruling but not today's rule.

**The change** (`retrieval/terms.py`). A citizenship question asking for a waiver, exemption or exception ("dispens", "undantag", "waive", "exempt") that does not already say special reasons gets the section's own words added for the search only: "(naturaliseras ändå om det finns särskilda skäl)", in English "(naturalisation for special reasons even if the requirements are not met)". The bare term "(särskilda skäl)" moved 11 c § only from 15th to 13th for the English widow question; the section's words, to 5th (1st for a Swedish waiver question). Combined with the dual-citizenship term when both apply.

**Measured** (eval-corpus-2026-12-13, retrieval, no answer model): four invented waiver questions: 11 c § at 5, 3, 2 and 1 (before: not in the first 10 for the two waiver phrasings). No golden question has a waiver word, so no existing item's search changes. Two invented draft items (`cit-waiver-term-1117-en/sv`) find 11 c § first; as drafts they are not in CI, and join `--must-find` (with recorded queries) once the legal reading in their reference answer is reviewed.

**Not here.** The corpus holds only the Citizenship Act's current wording: neither the former 11 and 12 § nor a source saying that applications not decided by 6 June 2026 are assessed under the new rules (the amending acts have no transitional points, and bet. 2025/26:SfU28 rejected them). Both need a curated source, not this term.

### A retry that says why (2026-12-16)

**The gap.** An answer that mentions the editorial notes in a ruling's source ("The editorial note says…", a ⟦ ⟧ fence) is refused, and the answerer asks once more. The retry message was the general one, which says the reply could not be read and repeats the JSON shape: it never said what was wrong. In this week's ruling eval runs 4 of 449 answers were refused this way (2 of 70 before the ruling framing, 2 of 379 with it), and in all four the retry repeated the mention, so the person saw "could not answer".

**The change** (`answering/answerer.py`). When the refusal is for a note (`NOTE_PROBLEM`), the retry says so: the text between the fences only says whose words follow, is never to be mentioned, quoted or cited, and whose words they are is said in plain terms instead ("the appeal argued", "the Migration Court of Appeal held"). Other refusals keep their messages.

**Measured** (the recorded refused reply replayed as the first answer, the real answer model for the retry; eval-corpus-2026-12-13, notes on): three of the four cases came back clean in 5 of 5 tries each (one answer, two not settled, no note). The fourth (`reg-seasonal-employer-conduct-974-en`) mentioned no note either, but its retry reached the 4,000-token limit in 6 of 7 tries with the new message, against 1 of 2 with the general one: the retry was one call at the first call's limit, without the doubling the first call gets, and this case's reasoning runs near the limit.

**The retry doubled too.** A re-asked reply cut off at the limit is now asked again with twice the tokens, up to MAX_TOKENS_CAP, as the first reply is. An answer still takes at most four calls (4,000 then a retry at 4,000, 8,000 and 16,000). Replayed again, 974 answered (not settled, no note) in 5 of 5: four retries were cut off at 4,000 and finished at 8,000 (3,594 to 5,463 tokens), one finished at 4,000.

### The Citizenship Act's older wordings (2026-12-16)

**Why.** Only the Citizenship Act's current wordings were stored ("No older wordings" in *Statutes without chapters*; "Rulings without section links" in *Citizenship sources*). SFS 2026:447 renumbered the waiver of the requirements (12 §) as 11 c § and gave the number 12 § to a rule on children, so a ruling's "12 §" could not be linked, and nothing in the corpus showed the rule the rulings applied (in 2001: "sökanden är gift eller sambo med en svensk medborgare"). This step stores those wordings; it changes no answer.

**What changed.**
- *Act parser* (`parsing/sfs_act.py`, `chapterless=True` for the acts of a statute without chapters, which the register on disk names; `cli._chapterless_acts`): sections with chapter "", the body starting at the first section (a section number alone on its line in the printed SFS of 2001), a section that opens "Denna förordning innehåller …" (2001:218 1 §) not taken for the closing "Denna förordning träder i kraft", and a transitional point the act amends, printed after its last section ("4.12 Den som …", 2024:423), not taken into that section. Only a point the register names for the act ("p. 4 ikrafttr.- och övergångsbest.", `sfsr.amended_points`) ends the body, and only after a line that ends a sentence and where its number continues no list; the act's warnings say so. A capitalised list item ("1. Skatteverket") is never taken for a point on its look alone.
- *Register* (`parsing/sfsr.py`): a scope without chapters ("upph. 7, 9, 13 §§"), and `renumbered`: "nuvarande 12 § betecknas 11 c §" → {11 c: 12}. 2026:447 prints 11 c § with no footnote, so only the register says it was 12 §. A heading moved ("rubr. … sätts närmast före nya 2 resp. nya 4 §", 2014:481) no longer counts as a change to those sections. This applies to the Aliens statutes too: the ordinance's 4 kap. 4 c § was read as changed by 2019:1212 (it is new in 2022:306); its walk now stops as "new section" instead of "not printed in the earlier act", and no stored wording changes.
- *Walk* (`corpus/history.py`): unit ids without a chapter part; a section an act renumbered by the register's word is walked back under its former number, as one with an "av tidigare" footnote already was. The number 12 § then holds the waiver until 5 June 2026 and the children's rule from 6 June, as the number meant on each date; 13 § likewise.
- *Acts with text after the signature*: pypdf puts the fee table of SFS 2014:532 (the ordinance's 11 §) after "(Arbetsmarknadsdepartementet)", so that section's text announced a table ("enligt följande:") and went straight on. Such a wording is not stored ("a table printed apart from its section").
- *Rulings*: their citations of the Act are linked again (`unit_link`, kind 'cites'), resolving on the decision date: MIG 2015:7 and MIG 2011:18 link 11 § as worded 2006–2026 and the 2001 waiver in 12 §. The retriever still does not follow a ruling's citation of the Act: it follows to the wording on the question's date, which for "12 §" is today's rule on children.

**Measured** (the eval corpus `eval-corpus-2026-12-13` in a scratch database, the three statutes' registers and 24 act PDFs fetched):
- Older wordings stored: the Act 24, the citizenship ordinance 8, the test ordinance 1. Stops, each counted: 14 new sections, 1 section the register names but its act does not print (27 §, 2005:722), 1 table printed apart.
- *Self-check against today's text* (an act still the latest for a section prints today's wording; dashes and whitespace ignored): 61 of 62; the other is the consolidated text's own break ("utlän- ningar", 20 §).
- *Against lagen.nu* (its consolidations after 2021:771, 2024:424, 2026:1151 and 2026:1338 of the Act and 2014:532 and 2024:473 of the ordinance, each compared with our wordings in force on its date): 38 of 38, once its in-force markers and one hyphenated word are ignored.
- The Aliens statutes: their 153 act PDFs parse exactly as before, and their rebuild on the same database stores and replaces nothing.
- Ruling links: 25 citizenship rulings, 39 links to the Act's wordings.
- Retrieval eval (all golden files, 138 checked items): R@5 0.61 and MRR 0.41 before and after, every item's ranking the same. Golden items are dated after 6 June 2026 but for 4, and the older wordings ended before.

**Not here.** Repealed sections not re-added (the old 7 and 9 §) have no current section to walk from and stay unbuilt, as for the Aliens Act. Showing a ruling's applied wording to the answer model when it differs from today's (D7) is the next step; until then answers are unchanged. Production stores the wordings at the first nightly refresh after the deploy (`fetch --source sfsr` plans and downloads the acts; `ingest --source sfsr` rebuilds and relinks the rulings).

### A ruling shown with the wording it applied (2026-12-17)

**Why.** The rulings were decided under wordings that have since changed, most of all the Citizenship Act's 12 §: the waiver (including "gift eller sambo med en svensk medborgare") until 5 June 2026, a rule on children since. The prompt already asked the model to say that a ruling interpreted the wording in force then, but it never saw that wording. Since #176 the corpus keeps it, and a ruling's `cites` links point at the wording in force on its decision date.

**What.** With the ruling notes on (`ANSWER_RULING_NOTES`), a retrieved ruling brings the sections it cites in the wording it applied, when that wording is no longer in force on the question's date and the passage shown names the section in its statute's terms (`ordered_section_refs`: lists and ranges count, "12 § förvaltningslagen" does not), taken in the order the passage names them. A wording whose start is not known or only estimated is left out: its link points at the oldest wording stored, not necessarily the one the court read. Role `applied_wording`, shortened like a referenced section, headed "(wording the ruling applied, no longer in force)", dated "the wording MIG 2015:7 applied: in force from 2001-07-01 until 2026-06-06, not in force on …". At most 2 per ruling and 3 in all. Today's wording is not brought in beside it: 12 § today is another rule, and what applies now comes from retrieval. The prompt's rule 10 says to use such a wording only to explain the ruling, never as today's law. Retrieval does not follow these links. Off, the context is as before.

**Measured** (scratch copy of the eval corpus with the older wordings, `ANSWER_RULING_NOTES=1`, production answer model and judge, 3 runs each, main vs branch):

| set | main: kind / correct / faithful | branch |
|---|---|---|
| ruling probes (4 unchecked items, widow and spouse waiver), 12 answers | 7 / 9 / 10 | 7 / 12 / 11 |
| rulings-related regressions (10 checked), 30 answers | 18 / 24 / 27 | 18 / 26 / 29 |
| citizenship (32 checked), 96 answers | 88 / 93 / 95 | 90 / 93 / 95 |

Answers that speak of the wording in force at the time of the ruling: 4 of 12 on main, 9 of 12 on the branch. The probe kind misses are the same on both (an "answered" expected where the model says the sources leave it open). After review the matching changed (above); the same 43 of 77 linked rulings bring a wording (14 the 12 § waiver), so the runs were not repeated. Small sets: read as no harm on citizenship and the regressions, and the ruling probes better. Cost about $1.50.

### One news item let in by name (2026-12-17)

**Why.** News pages are out of scope: they are dated announcements, not current guidance. One says what no guidance page or act in the corpus says: Migrationsverket's news item of 5 June 2026, that the citizenship rules of 6 June 2026 apply "without any transitional arrangements", so an application made before that date and not decided by then is assessed under the new rules. SFS 2026:447 says so only by having no transitional provision on it, which the model cannot be shown. A question like "I applied in March 2026 and am still waiting: old rules or new?" had no source.

**What.** `sources/migrationsverket.NEWS_ITEMS` names the Swedish page and its English version. Discovery always asks for the Swedish one (the sitemap lists it under an older address), and the crawl fetches the named English page rather than whatever the Swedish page links to, saying so if they differ; the exclusion of news paths keeps every other news page and its translation out. The model sees it as `web_page` dated "Migrationsverket's news item published 2026-06-05, as seen on …", and the prompt says to give the date when using it. The drift check reports a change to it like any page's. Adding another item takes a review and a line in `NEWS_ITEMS`. Only cases pending on 6 June 2026 are concerned: review in June 2027 whether to keep it.

**Measured** (scratch copy of the eval corpus with only the two pages added and indexed; production answer model and judge, `ANSWER_RULING_NOTES=1`, 3 runs each):
- Two invented items (`cit-pending-application-1118-en/sv`, draft, need review; dated 2026-12-20, after the first nightly crawl that can store the page, since an observed page applies from when it was seen): without the item 0 of 6 correct (the model said the sources do not settle it), with it 6 of 6 correct, kind right and faithful in all 6, each citing the news item.
- The 32 checked citizenship items: the news item was never among their sources; correct 92 and faithful 93 of 96 both before and after; kind 87 and 84, which is run-to-run variation (their sources are the same).
- Cost about $1 (balance $16.38 → $15.39, the live site shares it).

### One word for the subject of a question (2026-12-25)

**Why.** Traces said what kind of answer a question got and which sources were found, but not in one word what it was about, so "which subjects fail most" meant reading ids (ROADMAP phase 5, item 8; XIA-129).

**What** (`topics.py`). Every question's trace carries `topic:<word>` beside `kind:` and `traffic:`, all set in one call, since a later call replaces the tags. The list is fixed: `work_permit`, `extension`, `employer` (changing or losing a job), `put`, `family`, `citizenship`, `traineeship`, `other`, `unknown`. The word comes from the ids of the sources and nothing else: no model is asked, and neither the question nor the answer is read.

- Each cited source votes: a law section by its chapter or, where a chapter mixes subjects, by the section; a page by its address; a position paper by its number. A ruling, or a section about procedure, has no vote. The most votes win.
- `work_permit` gives way to another subject with as many votes: a question about an extension also cites the salary rule.
- When no cited source has a vote, the first three sources the search found decide.
- `unknown`: no source says. A question that was declined, or that failed before there was an answer, is `unknown` even if the search had run.

**Measured** on the 114 golden questions that expect a source and have recorded searches: the subject from the expected sources read right in nearly all; the first three found sources gave the same word for 86, all eight for 83. That is why cited sources come first.

**How far to trust it.** Without a citation it is a guess. For `kind:out_of_scope` it says little: the search always finds something, so a question about a driving licence comes out as `citizenship` and one about asylum as `family`. Leave that kind out when comparing subjects.

**Not here.** No daily count by subject: with few questions a day, a count of one could point to a person. The tag is in the trace only, and goes when the trace does.

**The unit ids in Langfuse look shortened, and are not lost by us** (checked 2026-12-25). `retriever.py` and `answerer.py` record the whole lists, and the exporter's message carries them whole (40 of the corpus's longest ids, up to 258 characters each). Langfuse's API cuts metadata values longer than 200 characters when it returns them, unless the request names the key in `expandMetadata` ([its reference](https://python.reference.langfuse.com/langfuse)). Not tried on a real trace: that needs the project's keys.

### The first question after a start or a quiet spell (2026-12-25)

**The problem** (XIA-131). In traces of 22 and 23 December the first `embed` of a question took 2.4 to 8.0 s and the second 0.3 to 0.5 s, so an answer took 11 to 21 s instead of about 8.

**The cause.** The library maps bge-m3's weights from their file (2,165 MB). A page is read when it is first used, and Linux may drop it again when it wants the memory; the next question then waits for the disk.

- On the VM, one question to an API started 18 minutes earlier by a deploy: 0 MB of the weights in memory before, 1,159 MB after, 659 MB read from disk and 4,584 major page faults; the answer took about 12 s. 5 GB was free and there is no swap.
- On another machine, a model of the same shape with random weights, two threads: 0.2 s warm, 0.2 s after 15 idle seconds, 0.95 s with the weights dropped (1,161 MB read again, from a much faster disk), and 0.2 s with the weights dropped when the model held its own copy.

**What** (`embedding/bge_m3.py`, `hold_in_memory`). The service copies the weights into its own memory when it starts, all but the word table (1 GB, of which a question reads a few dozen rows). Without swap Linux cannot drop that copy. The vectors are the same, bit for bit, so retrieval is unchanged. Commands, the nightly refresh among them, keep the mapped weights.

**What it costs.** About 1.2 GB more that cannot be given back: some 2 GB for the API, of the VM's 8 GB (6.3 GB was available before). The read moves from the first question to the start, which takes up to about 8 s longer when the file is not cached.

**Why not a periodic warm-up,** the first idea: it asks for a timer and work all day, and a question can still come just after the pages were dropped.

**Not settled.** Why the weights were out of memory at 13:51 on 23 December, after 3.5 quiet hours with no deploy. PyTorch's own libraries stay mapped (28 MB read again when dropped, 0.1 s on that machine). To check after the deploy: the first question after some quiet hours.

### What fills the VM's disk (2026-12-25)

**Found** (XIA-133; 21 GB of 30 GB used, 9.5 GB in November). Three things were not needed:

- *Raw downloads of Migrationsverket's pages:* 2.0 GB, 66 MB more each night. `save_raw` skips a download with the same bytes as the last, but no two visits give the same bytes: scripts carry a new nonce, page components new random ids (25 pages compared, the last two copies: 62 to 895 places that differ on each). So all 275 pages were saved every night, and the 7.6 GB left would have lasted about four months.
- *The build cache of the VM's first build:* 7.1 GB, which `docker image prune` does not touch.
- *A second copy of bge-m3:* 2.3 GB. The model's repository holds a `.bin` file only; transformers then fetches a converted copy in the background, for a next time that never uses it (the process has the `.bin` file mapped).

**What**

- *Pages are compared by what they say* (`parsing/webpage.py`, `same_guidance`): the title, the language links and the main content with its elements, words, links, pictures, section ids and table spans. This is everything `parse_page` reads and more. Not compared: scripts, styles, what is outside the main content, and every other attribute. When in doubt the page is saved.
- *A visit that found the same is noted* in the saved copy's metadata (`seen_at`), and the copy is read as of that visit. So each night still records a download of each page in the database, pointing at the copy it matched, and a page that goes away and comes back is dated from the day it is back.
- *Each deploy clears the build cache* (`deploy/update.sh`); the VM builds only once, when it is new.
- *The converted model copy is not fetched* (`DISABLE_SAFETENSORS_CONVERSION` in the image). The copy already on the VM is removed by hand.

**What is given up.** The exact bytes of a page on a night it said the same as before: its nonces, random ids, scripts and menus. The parser never read those.

**Not done.** The nightly copies already saved stay (2.0 GB, no longer growing by themselves). The previous image is not kept for a rollback: it is pulled again by digest, as before.

### A nightly refresh without the model (2026-12-27)

**The problem** (XIA-138). `permitnav index` loaded bge-m3 before it looked for work. On 25, 26 and 27 December nothing had changed, and the refresh still spent 14 to 16 s and about 900 MB, beside a service that holds 2 GB of its own on a server without swap. Every load, the service's included, also asked Hugging Face about each of the model's files, though all of them were in `/models`.

**What**

- *`index` first asks the database* (`needs_embedding`): is there a chunk without a vector, or a wording whose heading changed? If neither, it ends there and PyTorch is not imported. The question and the work read the same queries.
- *A model that is here is loaded offline* (`embedding/bge_m3.py`). Tried with every name lookup refused: 23 attempts to reach Hugging Face as it was, one with `local_files_only=True` (the library asks for a list of AI agents), none with the offline setting. The setting is switched on for this load only, not with `HF_HUB_OFFLINE`, which would hold for the whole process and stop the reranker from being downloaded.
- *"Here" means the five files that decide the vectors, by name.* Each file was taken away in turn. Without `modules.json` the library does not fail: it builds a model that averages the words instead of reading the first token, and a question's vector has a cosine of 0.85 with the right one. Without the pooling settings, the tokenizer or the weights it stops. The repository's other files change nothing, and are not asked for: a version of the library that does not fetch one of them would otherwise never load offline.
- *If one of the five is missing, or the offline load fails for want of a file, the model is loaded online,* as before, so a new server still downloads it.

**What follows from it.** A new version of the model is no longer picked up by itself. That is wanted: the stored vectors come from the version that is here, and a change of model means embedding everything again.

**What it does not do.** A night with changes still loads the model, and its peak (2.5 GB on 24 December, for 12 chunks) is as it was.

### The floor and a translated question (2026-12-28)

**The problem** (XIA-139). A question that is not in Swedish finds the law through its Swedish translation, but the relevance floor (`BGE_M3_FLOOR`, 0.55) looked only at its score in its own words. It could find the right sources and be declined for them.

**What production shows.** All 36 questions still in Langfuse (7 to 26 December; scores and labels, no text): 29 answered (best source 0.612 to 0.815, median 0.712), 4 not settled (0.587 to 0.640), 1 follow-up (0.638) and 2 out of scope (0.510 and 0.507). Both of the last were declined by the floor, without a call to the answer model. The second found the same two first sources as the question that followed it 26 seconds later, which scored 0.594 and was answered. Both were in English, 53 and 72 characters long. Nobody can say what their translations would have scored: that was not recorded.

**Which questions fall under the floor** (bge-m3, `eval-corpus-2026-12-13`). The recorded sets, and 36 new questions no set covered, 22 in scope and 14 unrelated: a few words, mixed Swedish and English, and six other languages (`evals/floor.draft.jsonl`, written for this and not yet reviewed; `scripts/measure_floor.py`).

- *Five of the 22 are declined by their own score*, all short or mixed English ("blue card": 0.533 in its own words, 0.714 in Swedish). None of the ten in-scope questions in French, German, Spanish, Chinese, Arabic or Russian is.
- *On the recorded sets* no in-scope question is declined. The lowest dev question now scores 0.554 (`put-conduct-006-en`), not 0.589 as when the floor was set: 0.004 above it.

**What the answers show.** 170 questions (dev, citizenship, kinds, versions, interpretation and the 36 new, drafts included), two runs, with production's models (Haiku 5.5 to answer and translate, Gemini 3.8 Flash at low effort to judge) and ruling notes on; $2.04. Each question was answered once per run without a floor and both its scores kept, so the three rules are compared on the same answers. (The translation's score was then taken from whole sections and the page shown only; since the code review it includes points and variants, so it can only be higher. The first and last columns do not depend on it.)

| Run 1 / run 2 | the question's own score | the higher of the two scores | no floor |
|---|---|---|---|
| Right kind (170) | 148 / 146 | 150 / 149 | 152 / 151 |
| In scope, declined (140) | 4 / 5 | 2 / 2 | 0 / 0 |
| Unrelated or otherwise out of scope, declined (30) | 30 / 30 | 30 / 30 | 30 / 30 |

- *The model declined every out-of-scope question itself*, in both runs. The floor saved a call, about $0.001 to $0.002, and no wrong answer.
- *The recorded sets are the same under all three:* the whole difference is in the new questions. Judged correct 93 and 96 of 118, unfaithful 5 and 5, whichever the rule.
- *What the floor had stopped is worth having:* "lost my job" gets the three months to find a new one and is asked which permit it is about. "promotion new title" is weaker: helpful in one run, "the sources do not say" in the other. These have no reference answer and were read, not judged.

**What**

- *A translated question is not declined by the floor* (`answerer._declined`); prompt rule 7 decides. A question searched as asked, a Swedish one or one the translator gave back unchanged, is held to it as before.
- *MCP's `search` keeps the floor*, with the higher of the two scores (`_relevant`), because no model there can decline. So it can come back empty for a question the site answers.
- *A search with words taken out by intake* is still tried again with the full question when it finds nothing relevant, by the higher score.
- *A hit carries both scores* (`Hit.score`, `Hit.translated_score`). `score` means what it did, and ranking, interleaving and the lead rule read only that. The second is measured as the first is: by a wording's best chunk, points included, and by a variant group's best page, not the one shown.
- *Both best scores are on the trace* (`permitnav.top_score`, `permitnav.top_score_translated`), so an answer to a question that scored low can be looked at.

**What is given up.** An unrelated question in English now costs a model call; the daily spend cap covers it. Thirty out-of-scope questions are few: none answered wrongly does not mean none ever will be.

**Not done.** The floor's value is unchanged. The 36 questions are to be reviewed, and those kept given expected sources.
