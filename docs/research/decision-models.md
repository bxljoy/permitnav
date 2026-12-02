# Decision models (TypeSafe Jev) for PermitNav: architecture review and experiment proposal

Checked on **2026-12-02** against the code at `fdc5326`, `docs/DESIGN.md`, and TypeSafe's public
documentation, legal pages, PyPI and GitHub. Nothing was installed, no API was called, no
dependency was added and no production setting was changed.

**Both proofs of concept were run the same day; the results are in §13.** In short: as a
re-ranker, Jev ranked better than the deployed order and somewhat better than the local bge
re-ranker, but failed the stability and calibration criteria. As a faithfulness screen, it
fell short of the live judge and changed its verdict with the wording of the question. Both
are a no-go for a shadow phase.

Every finding carries one of three marks:

- **[code]**: verified in this repository (file and line given) or in a measurement recorded in `DESIGN.md`.
- **[docs]**: stated in TypeSafe's official documentation or legal pages (URL given).
- **[hypothesis]**: needs an experiment; nothing here supports it yet.

## 0. The short answer

A dedicated decision model is **unlikely to improve PermitNav's answers** in the places where
its answers go wrong. It is **worth two cheap offline experiments**, chosen because they teach
the most and risk nothing, not because a production gain is expected.

- **The decision that matters most is the answer kind** (answered, follow-up, not settled, out
  of scope). It is made inside the answer prompt, and its errors are mostly *caused by
  retrieval*: with every expected source in the context, 35 of 42 answers were good; with one
  missing, 11 of 26 [code: DESIGN "Step 1: where plain RAG fails"]. A separate classifier
  reading the same incomplete context inherits the same blind spot.
- **Two bounded judgments were already tried with generative models and failed, and the
  format was not the cause.** An "is more retrieval needed?" check found more law (67 → 85 of
  112 expected groups) but answers stayed flat (71 → 70 correct). A "does the cited rule fit?"
  verifier caught 2 of 7 bad answers and flagged 6 to 9 of 15 good ones [code: DESIGN "Step
  2", "Step 4"]. In both cases the failure was choosing between neighbouring legal rules
  (4 kap. 4 a § utlänningsförordningen against 5 kap. 3 a § utlänningslagen). That is a
  matter of legal applicability, not of output format.
- **Cost and latency are not PermitNav's constraint.** A question costs about $0.002 and the
  live judge about $0.004 per answer [code: DESIGN]. The judge runs after the answer has gone
  out, so its latency is invisible to users.
- **Jev's documented properties collide with this domain in three places** [docs]:
  - it reads dates as text and is unreliable at comparing them;
  - it is hosted in the United States, with zero data retention only on enterprise plans;
  - repeated identical requests change a decision 3.8% of the time on average, with no seed
    or temperature setting.
  Its Swedish quality is undocumented.
- **What is worth trying:**
  - **(1) Jev as a re-ranker** of retrieved candidates. The labels already exist, there are
    enough judgment pairs (about 960) to measure calibration, the data is public,
    and the measure (R@5, MRR) needs no LLM judge.
  - **(2) Jev as a faithfulness screen** on the existing 40-answer benchmark, against three
    judges already measured on it.
  - Together the two cost well under $1.

## 1. PermitNav's decision architecture today

The production pipeline [code: `answering/answerer.py:298`, `service.py:99`]:

```
spend cap, quota (code) → intake if there is history or a "not" (LLM) → language (code)
→ hybrid search: vector + BM25 on the translated question (LLM translation) + named sections (code)
→ RRF fusion, interleaving of law and guidance, variant collapse, ruling slot (code)
→ relevance floor (embedding score + threshold) → context for the as-of date (code, SQL)
→ answer model (LLM): text + kind + quotes → parse, citation and quotation checks,
  re-asks (code)
→ after sending: live faithfulness judge (LLM), scores and counts (code)
```

PermitNav already uses all three kinds of component the brief describes:

- **deterministic code** for dates, citations and limits;
- **non-generative scoring models**: bge-m3 similarity with a threshold, and a bge
  cross-encoder re-ranker that is built but switched off;
- **generative models** for rewriting, answering and judging.

What it lacks is a *probabilistic* decision node whose output code acts on. The relevance floor
is the nearest thing to one.

## 2. Inventory of decision points

### 2.1 Deterministic, and staying that way

| Decision | Where | Why it stays code |
|---|---|---|
| Which wording of a rule applies on the as-of date | `retrieval/retriever.py:700` `units_applying_on`; `answering/context.py` | Legal applicability by date is exact. Jev's docs: it "reads dates as text, not as ordered quantities … unreliable" [docs: model-jaggedness.md] |
| A section named in the question ("6 kap. 2 §") | `parsing/references.py:157` `named_units` | An exact parse beats any probability |
| Question language | `retrieval/translate.py:57` `language_of`; `answerer.py:527` `single_language` | Word evidence; an undetectable language gets no verdict, by design |
| Whether a question rules something out | `negation.py:27` `rules_out` | Deliberately broad regex. A false match costs one intake call; a miss misleads the search |
| Whether to run intake | `answerer.py:331` (`history or rules_out`) | Cheap and exact |
| Which page variant to show | `retrieval/variants.py:275` `collapse_variants`, `named_variants`, `preferred_siblings` | Measured rules; the variants score within hundredths of each other, so a model adds noise |
| Interleaving law and guidance; ruling and paper slots | `RetrievalConfig.mix`, `other_slots` (`retriever.py:99`) | Measured against crowding-out |
| Citation markers and quotation fidelity | `answerer.py:594` `parse_answer` | Exact string checks: a quotation is in the source or it is not |
| An unusable or wrong-language reply, re-asks | `answerer.py:550` `wrong_language`, `:561` `unusable_answer`, the loop at `:438` | Fixed lists and detectors, tested |
| Spend cap, per-person quota, burst limit | `spend.py`, `quota.py` | Hard limits |
| Which answers the live judge reads | `online.py:67` `JUDGED_KINDS`, `:111` `judge_share` | Sampling policy |

### 2.2 Non-generative scores with a threshold

| Decision | Where | Status |
|---|---|---|
| "Nothing relevant": decline before answering | `answerer.py:514` `_relevant`, floor `BGE_M3_FLOOR = 0.55` (`:156`) | **On.** In-scope questions' best source scored 0.589–0.809, unrelated ones 0.491–0.641. The ranges overlap, so the floor only catches clearly unrelated questions and the prompt does the rest |
| Re-ranking candidates | `reranking/bge.py`, `RetrievalConfig.rerank` | **Off.** R@5 0.55 → 0.61 measured, but about 4 s per question; off for hosting reasons |

### 2.3 Generative, explicit

| Decision | Where | Status |
|---|---|---|
| Rewrite a follow-on question; write the search question; extract the situation | `agent/intake.py:85`, `prompts/intake.md` | On. Generation, not a decision |
| Translate for keyword search | `retrieval/translate.py:94` | On. Generation |
| "Is the deciding rule in the sources? If not, which tool?" | `agent/second_search.py:117`, `prompts/evidence_check.md` | **Off: measured no gain** |
| Faithfulness verdict (live) | `online.py:375`, `evals/judge.py`, `prompts/judge_faithfulness.md` | On, 100% of answers, Gemini 3.8 Flash. Returns a verdict, the quoted claims and a reason |
| Correctness verdict (offline only; needs a reference answer) | `prompts/judge_correctness.md` | Evals only |

### 2.4 Generative, implicit: decisions inside the answer prompt

`prompts/answer.md` decides, in one call with the answer:

- **the answer kind**: rules 5 (ask back), 6 (not settled) and 7 (out of scope, including
  the rule for a person with a removal decision in force);
- **whether a source is law or practice** (rule 3);
- **whether an exception applies to this person** (rule 11).

The kind is the only one of these with a small, fixed output space, so it is the only one
that could be pulled out as a separate decision node. It is also the most consequential
decision on the site.

### 2.5 Human

- The review queue for consented feedback (`feedback.py`), and reading a stored conversation
  for a stated purpose, which is recorded (`review.py`).
- What sends a case to a person today: `faithful = false`, a rating, a report. All of these
  are deterministic rules over scores.

## 3. The brief's use cases against this system

"No such node" means PermitNav has no decision of that type to replace.

| Use case | Applies? | Verdict |
|---|---|---|
| Intent classification, query routing, retrieval strategy, tool selection | **No such node.** One fixed pipeline. The only tool loop (second search) is off because more search did not help | Not worth adding. A router can *silently exclude* a legal domain, which the interleaving was built to prevent |
| Legal domain classification | No node | Same risk: a wrong domain drops the rule that applies. Not recommended |
| Out-of-scope detection | Yes: the floor (2.2) plus prompt rule 7 | **Candidate, offline only.** Out-of-scope answers are *not judged* (`JUDGED_KINDS`), so a false decline from a new gate would be invisible in production. The removal-decision rule is high-stakes and stays in the prompt |
| Is clarification needed? | Implicit (rule 5) | Diagnostic only: few labels (10 follow-up items in the golden sets) |
| Is more retrieval needed? | Built, off | **Measured negative** with LLMs; the problem was rule choice, not the decision format |
| Context relevance | Yes: fusion, plus the off re-ranker | **Best first experiment** (§6, PoC 1) |
| Context sufficiency, answerability | Implicit (rule 6, "not settled") | Diagnostic only. Sufficiency needs reading the law against the situation: legal reasoning, not a bounded judgment |
| Answer faithfulness | Yes: the live judge | **Second experiment** (§6, PoC 2), as a screen beside the LLM judge and never instead of it: Jev returns no quoted claim or reason, and those are what make a verdict reviewable |
| Does a citation support a claim? | Code checks markers and quotations exactly; the verifier probe was negative | Exact checks stay. Per-claim support needs claim extraction (an LLM) first |
| Is an agent task complete? | No agent | Not applicable |
| Is human review required? | Rules over scores | Keep as code over the scores that exist |

**Use cases specific to PermitNav, not in the brief:**

- **Variant group membership.** Code already handles this well.
- **Whether a question describes a removal decision in force.** High-stakes; stays in the
  prompt and in intake, where it is tested.
- **Whether two golden items drifted apart.** Code (`golden-drift`).

None of these is a better candidate than the two chosen.

## 4. What Jev is, verified

All of this comes from https://docs.typesafe.ai/ (pages named) and typesafe.ai, read
2026-12-02. "Not documented" means looked for and not found.

### What Jev is and how it answers

- **What it is** [docs: models.md]: "the first System One model". It returns typed decisions
  and probabilities, not text. The versions are `jev-1.14.0` and `jev-1.13.0`, plus aliases
  `jev-latest` and `jev-preview`. An alias moves when a release ships, so a version must be
  pinned.
- **Architecture:**
  - Only the vendor's blog speaks to it: "outputs all probabilities in parallel instead of
    autoregressively generating by token", with a "parallel sampler" [docs: launch blog].
  - The ML primer describes post-training of a pretrained language model "for calibrated
    decisions".
  - The base model, its size, and whether there is a classifier head are **not documented**.
  - There is no technical paper from TypeSafe.
- **Decision types** [docs: primitives.md, OpenAPI]:
  - **Choice:** 1–255 named options, each with an optional description; it always picks
    one, even when none fits.
  - **Score:** 1–10 ordered levels.
  - **Noul:** the probability that a statement is true.
  - **Box:** an image region.
  - Multi-label and ranking are not native; they are built as one Noul per label or
    candidate, which the docs' own re-ranking cookbook does.
- **Input** [docs: models.md, concepts/state.md]: a text string, a JSON object or an array,
  plus images. There are no chat messages.
  - Limits: **64k tokens per request and 32k per question.** A "danger zone" header raises
    both to 262k, which the docs call "slower and less accurate".
  - Many questions can be asked against one state in a single request, each evaluated
    independently.
- **Output** [docs: OpenAPI, confidence.md]:
  - Choice gives `choice`, `confidence` and `probabilities`; Score gives `score`,
    `confidence`, `legend` and `probabilities`; Noul gives a single probability.
  - **Confidence is computed from the probabilities**, not by a separate model. For a
    Choice it is `(p_max − 1/n)/(1 − 1/n)`, and the docs say checking both adds no
    independent evidence.

### How reliable it is

- **Calibration** [docs: concepts/system-one.md]:
  - It is *claimed* ("trained for calibrated decisions … measured across groups").
  - **No calibration measurement is published by TypeSafe.**
  - The docs themselves say "score levels are weak in numerical calibration".
  - A third-party paper reports Choice probabilities "well calibrated" on English benchmarks
    and degradation "on low-resource languages" (arXiv 2609.37647, abstract only read).
- **Known weaknesses, stated by the vendor** [docs: model-jaggedness.md]:
  - it leans toward the option listed first;
  - it is unreliable with dates and numeric closeness;
  - it is distracted by a large state full of irrelevant detail.
- **Known weakness, from a third-party paper:** decisions follow an option's *name* more
  than its definition (arXiv 2609.26758, abstract).
- **Reproducibility** [docs: OpenAPI, consistency cookbooks]:
  - There is no seed or temperature setting.
  - Measured by the vendor: the least stable decision per item changes **3.8% of the time
    on average, at most 8.4%**.
- **Languages:** the 1.14 changelog says "better multilingual support". **Swedish is not
  documented.**

### Practical terms

- **Price** [docs: models.md]: **$0.042 per million input tokens**; output is free.
- **Latency:** the vendor reports 70–500 ms end to end, measured from the US West Coast,
  and a 97 ms mean in one cookbook.
- **SDK** [PyPI]: `typesafe-sdk` 0.7.6 (2026-11-25), MIT licence, Python 3.11 or later,
  pre-1.0 with breaking changes in 0.6 and 0.7.
  - REST: `POST https://api.typesafe.ai/v1/systemone` with a bearer token.
  - Errors: 429 and 529 are retried with backoff.
  - Rate limits are per organisation and not published. There is no SLA; the status page
    showed 99.889% over 90 days.
- **Data** [docs: privacy policy, verified directly]:
  - "The Services are hosted in the United States." Sub-processors are in the US or
    worldwide; no EU region was found.
  - There is a DPA with standard contractual clauses (SCCs).
  - Customer data is not used for training.
  - **Zero data retention only for enterprise customers.** The retention period on standard
    accounts is not stated.

### What this means for PermitNav

- **Dates stay in code**, which they already are.
- **Option order must be shuffled** and option names chosen with care in every experiment.
- **Every measurement must be repeated** to see run-to-run variation.
- **Long legal context is a risk.** A question's eight sources fit in about 6,400 tokens,
  well inside 32k.
- **Swedish is the open risk.** The sources the decisions would read are mostly Swedish
  statute text.
- **Production use would send people's questions to a further US processor.** Under PermitNav's privacy notice
  that needs a decision, a notice change and the DPA, as OpenRouter did. **Offline
  experiments on the public golden set raise no such issue:** the items are generic and hold
  no personal data.

## 5. A hybrid architecture, and where it would sit

The brief's shape (validate, decide, policy in code, fall back) fits PermitNav only at **two
points**, and only as an *additional signal*, never as a gate in front of the answer:

```
search → [candidate relevance: Noul per candidate] → policy (code): reorder the top 20,
         keep interleaving and slots; low margin → keep fusion order
answer → [faithfulness screen: Noul or Score] → policy (code): flag for the LLM judge's
         explanation and human reading; never changes the answer
```

What it should *not* become:

- **A pre-answer kind classifier that routes.** "Not settled" and "out of scope" are legal
  conclusions about the evidence. Taking them out of the reasoning call means deciding them
  with less reasoning than today.
- **A router that picks which sources to search.**

A fallback to a stronger model is a cost decision, and it does not make an outcome correct.

## 6. Recommended proofs of concept

### PoC 1: Jev as a re-ranker (context relevance)

**Why first:**

- **Labels already exist.** The golden items' expected source groups say which candidates
  answer each question.
- **The measure needs no LLM judge.** R@5 and MRR are computed exactly, and the CI retrieval
  eval already replays frozen queries against a frozen public corpus.
- **There are enough pairs to measure calibration.** The 48 dev questions with expected sources × 20
  candidates is about 960 labelled pairs.
- **It tests Jev on Swedish legal text directly.**
- **It has a real baseline to beat:** the bge cross-encoder (R@5 0.55 → 0.61).
- **It is cheap.** About 960 pairs × ~600 tokens ≈ 0.6M tokens, about **$0.03 a run**.

**Contract.**

State, one per question and candidate:

```json
{"question": "<the search question, as the retriever got it>",
 "as_of": "2026-11-20",
 "passage": {"source_type": "law|ordinance|web_page|ruling|position_paper",
             "title": "<unit heading>", "text": "<the chunk as the retriever has it>"}}
```

Question, a Noul:

```
"Does this passage state a rule, condition or practice that decides the question asked,
 for the situation the question describes? A passage on a related topic that does not decide
 it is false."
```

Output consumed by code: `p` per candidate. Policy:

- reorder each ranking's top 20 by `p` within the existing interleaving and slots;
- if the top two are within a margin δ, keep the fusion order;
- record `p`, the margin and whether the policy accepted.

**Compared arms** (same frozen candidates, the dev set, three runs for each stochastic arm):

1. fusion only, as deployed;
2. the bge cross-encoder;
3. Jev Noul;
4. Jev with the margin fallback to fusion order;
5. as an optional reference, a generative LLM scoring each candidate 0–1 with structured
   output (Haiku 5.5).

**Measures:**

- R@5, R@10 and MRR overall, for law items and for situational items, with a paired
  bootstrap 95% CI;
- whether the known trap is avoided (4 kap. 4 a § ranked above 5 kap. 3 a § for a worker's
  family);
- per-pair Brier score, ECE (10 bins) and a reliability diagram;
- top-k agreement over repeated runs;
- P50 and P95 latency, and cost per question.

**Thresholds** (δ) are tuned on the dev set only, then checked once on the version slice and
the situational slice. Neither is tuned on.

### PoC 2: Jev as a faithfulness screen

**Why:**

- The benchmark exists, with 40 answers, human labels, planted claims and three judges
  already measured on it [code: `evals/judge/faithfulness/`; DESIGN, "The live judge
  measured on faithfulness alone"].
- `permitnav judge-faithfulness` already stores runs and recomputes every figure from stored
  verdicts.
- There is no production risk.

**Baseline to beat:** Gemini 3.8 Flash at low effort, the live judge: accuracy 38/40,
precision 100%, recall 19/21, F1 0.95, one unstable case, about $0.004 per answer.

**Contract.**

State:

```json
{"question": "…", "earlier_questions": ["…"],
 "answer": "…", "sources": [{"marker": "S1", "text": "…"}]}
```

Questions, in one request:

- **Noul `unsupported`:** "The answer states at least one factual claim that no source states
  or directly implies. Statements of uncertainty, general advice and accurate statements of
  legal hierarchy do not count."
- **Optionally Choice `kind_of_error`:** {invented requirement, unsupported detail, rule
  applied to another category, wrong conclusion, false statement about the sources, none}.
  It is only for analysis; it is never used as a verdict.

**What would make it useful:** a screen with recall at least that of the live judge, at
negligible cost. The policy would send `p ≥ t` to the LLM judge for its quoted claims and
reason.

**What would rule it out:**

- it misses the modality errors ("får ges" against "får inte ges") that the old judge
  missed;
- its recall depends on option order;
- it varies by more than one case between runs.

**Limits to state up front:**

- 40 items cannot support an ECE (calibration error) figure; report the reliability diagram
  descriptively.
- Jev quotes nothing, so the "right reason" measure (did it flag the planted claim?) cannot
  be computed. A hit could be for the wrong reason, and that stays unknown.

### Not recommended now: a diagnostic answer-kind classifier

An offline Choice over {answered, follow_up, not_settled, out_of_scope}, given the question
and the frozen context, compared with the golden expected kind and with the answer model's
kind, would show whether a separate judgment of "answerability" disagrees with the generator
in useful places.

It is not recommended now because the minority classes are tiny: 10 follow-up, 8 not
settled and 16 out of scope among 124 checked items. Any rate would carry a confidence
interval of ±15–30 points. It is worth doing only after the beta has produced new,
human-labelled items. Agreement with the answer model would prove nothing either way.

## 7. Evaluation methodology, common to both

- **Frozen inputs.** PoC 1 uses the candidates recorded from the CI eval corpus and the
  replayed queries. PoC 2 uses the benchmark's stored answers and sources. Nothing is
  retrieved or generated again.
- **Pinned model.** `jev-1.14.0`, never `jev-latest`. The response's `model` field is
  recorded for each item.
- **Repeats.** Three runs per stochastic arm. Report per-item stability; three runs are not
  three times the data.
- **Option order and names.**
  - Shuffle the order of Choice options with a recorded seed per run.
  - Use descriptive option names; for a Noul, also test the negated wording, because Jev
    follows option names more than their definitions.
- **Data split.** Tune the threshold and margin on the dev set. Confirm on a slice that was
  not tuned on. The private hold-outs are not used in these PoCs, and no threshold is chosen
  on them.
- **Ground truth.** Golden expected groups (PoC 1) and human labels (PoC 2). **Agreement with
  an LLM judge is never treated as correctness.**
- **Reporting.**
  - Per-item tables beside the totals.
  - High-confidence errors listed by name (p ≥ 0.9 and wrong).
  - Accuracy against coverage at thresholds 0.5–0.95.
  - Every run's settings, prompt text hash, model version, cost and latency, recorded the
    way `runs.json` already does.
- **Privacy.** Only public golden items and public source text are sent. No production
  question goes to TypeSafe in any phase until the privacy decision in §9 is taken.

## 8. Observability (if anything ever reaches shadow)

Use one span, `decide`, under `answer` or `live_judge`, with attributes from a fixed
vocabulary and no text:

| Attribute | Value |
|---|---|
| `decision.name` | `candidate_relevance` or `faithfulness_screen` (fixed list) |
| `decision.type` | `noul`, `choice` or `score` |
| `decision.provider` | `typesafe` |
| `decision.model_version` | from the response's `model` field |
| `decision.policy_version` | hash of the question text, thresholds and margin |
| `decision.p` | rounded to 0.01, or probabilities keyed by the fixed option names |
| `decision.accepted` | boolean |
| `decision.fallback_reason` | `low_margin`, `error`, `timeout` or `capped` |
| `decision.latency_ms`, `decision.cost_usd` | |

- **No state, no question text, no passage text.**
- The daily counts gain one measure per decision (`accepted`, `fallback`, `error`), in the
  same fixed-vocabulary table.
- A screen's flag becomes a Langfuse score only if it is acted on.
- This makes two comparisons possible: rates per model version and policy version, and the
  share of high-confidence screens that the LLM judge or a person overturned.

## 9. Risks and trade-offs

- **Cascading errors.** A gate before generation turns one wrong probability into a wrong
  answer kind. Out-of-scope answers are not judged, so its false declines would go unseen.
  This is the main reason to keep any node advisory.
- **Relevance is not applicability.** Neighbouring rules (the family rules) are semantically
  closest and legally wrong. PoC 1 measures exactly this; a gain in R@5 that misses the trap
  is not a gain.
- **Swedish.** Undocumented, with reported degradation on low-resource languages. This could
  end PoC 1 by itself.
- **Nondeterminism without a seed.** About 4% of decisions flip between identical requests,
  which is comparable to the run-to-run variation PermitNav already fights in the answer
  model.
- **Privacy and transfer.** US hosting, enterprise-only zero retention, retention otherwise
  unstated. Production use means a privacy-notice change and a DPA review. The existing rule
  "only the maintainer's own questions go to a second model" (the shadow-judge precedent)
  would apply to any shadow phase.
- **Vendor maturity.**
  - The SDK is pre-1.0 with recent breaking changes; aliases move; there is no SLA.
  - Any integration needs a time-out and a fallback to the present behaviour, and the
    experiments should call REST through `httpx` rather than take the SDK as a dependency.
- **Explainability.** Jev gives a number and no quoted claim. PermitNav's review loop depends
  on reading *why* a verdict was given.
- **Complexity.** One more processor, key, failure mode and version to pin, for a
  cost saving of about $0.004 per answer at today's volume (cents a day).

## 10. Success criteria and go/no-go

**PoC 1 goes to a shadow proposal only if all of these hold:**

- R@5 on the dev set improves on fusion by at least +0.05, with the paired 95% CI above 0;
- it is not below the bge cross-encoder;
- law-item and version-slice R@5 are not lower;
- the 4 kap. 4 a § trap is not made worse;
- per-pair ECE is at most 0.10;
- the top-8 set agrees across runs for at least 90% of questions;
- P95 latency is under 1 s for 20 candidates in one request.

**Otherwise stop.** If Jev scores below fusion on Swedish law items, stop at once.

**PoC 2 goes to a shadow proposal only if all of these hold:**

- recall on the 21 unfaithful answers is at least 19 by majority of three;
- precision is 100%;
- no planted modality error is missed in every run;
- no verdict changes with option order or negated wording.

Matching the live judge is not enough. The screen is only useful if the LLM judge then
needs to run on fewer answers *without* missing any. If it needs to run on all of them,
there is nothing to gain.

**Neither PoC can produce a production change by itself.** A shadow phase needs the privacy
decision first, and a switch-on needs the maintainer's decision, a flag that is off by
default and a tested rollback, as every change has had.

## 11. Roadmap

| Phase | What | Cost | Changes production? |
|---|---|---|---|
| 0 | This review | none | no |
| 1 | PoC 1 and PoC 2 as a script in the scratch area, with REST via `httpx`, no new dependency, a TypeSafe key in `.env` only; results recorded in DESIGN.md | under $1 of Jev usage, plus about $0.10 of OpenRouter for the optional LLM arm | no |
| 2 | If a go: a privacy decision; then shadow on the maintainer's own account only, recorded as counts with no text, like the shadow judge | small | no answer changes |
| 3 | If the shadow shows a real gain: behind a setting that is off by default, with a time-out, a fallback, regression evals and a rollback | small | only when switched on |

## 12. What is worth learning from it either way

The broader goal (clear responsibilities between code, decision models and generative models)
is already PermitNav's practice: exact things in code, open-ended things in the model, and
every choice measured. The two PoCs add what PermitNav has not measured yet:

- **calibration of a probability against labels** (ECE, Brier score, reliability diagram);
- **accuracy against coverage under a threshold policy.**

Both carry over to any later decision node, from any vendor or a local model. The
re-ranking PoC can be rerun with the local bge cross-encoder's scores turned into
probabilities, which would answer the same question with no data leaving the server.

## 13. Results (2026-12-02)

Both proofs of concept were run offline, on public golden data only, with `jev-1.14.0` (the
version every one of the 10,731 calls reported; `/v1/models` offers only the moving aliases
`jev-latest` and `jev-preview`, so a version cannot be pinned by name). Total cost **$0.46**
of TypeSafe credit; no OpenRouter credit. The scripts, every cached answer and every arm's
per-item results are kept outside the repository (`private/jev-poc/`); a rerun of the
reports makes no call.

### PoC 1: Jev as a re-ranker

**Set-up.** Jev was plugged in as a `Reranker`, exactly where the bge cross-encoder goes:
each ranking's top 20 candidates reordered by the Noul's probability. The queries were
replayed from the recorded files, against the local corpus. The harness reproduces the
retrieval eval exactly (dev R@5 0.576, the same as `permitnav eval --queries`; on the CI
snapshot the same configuration gives 0.52). It used 2,880 (question, passage) pairs on dev
and 640 on the versions slice, three runs each: $0.39. Jev counted about 45% more input
tokens than the estimate from characters.

**Ranking** (item-averaged; the CI is a paired bootstrap against fusion, 4,000 resamples):

| Dev set, 48 items | R@1 | R@5 | R@10 | MRR | Law R@5 | Change in R@5 vs. fusion [95% CI] |
|---|---|---|---|---|---|---|
| Fusion (deployed) | 0.264 | 0.576 | 0.755 | 0.407 | 0.579 | |
| bge re-ranker (local) | 0.264 | 0.632 | 0.719 | 0.418 | 0.633 | +0.056 [−0.035, +0.156] |
| Jev, run 1 | 0.316 | 0.679 | 0.741 | 0.466 | 0.690 | +0.102 [−0.010, +0.214] |
| Jev, run 2 | 0.326 | 0.668 | 0.747 | 0.475 | 0.677 | +0.092 [−0.021, +0.207] |
| Jev, run 3 | 0.295 | 0.668 | 0.741 | 0.454 | 0.702 | +0.092 [−0.021, +0.207] |
| Jev run 1, keep fusion order when the top two are within 0.05 | 0.399 | 0.681 | 0.727 | 0.503 | 0.717 | +0.104 [+0.021, +0.198] |

- **Jev against bge, paired:** R@5 +0.04 (CI from about −0.05 to +0.13) and MRR +0.04 to
  +0.06; not significant.
- **The versions slice (12 items, not tuned on):**
  - R@5: fusion 0.667, bge 0.833, Jev 0.833–0.875.
  - MRR: fusion 0.302, bge 0.439, Jev 0.68–0.70. Jev against bge on MRR is +0.24 to +0.26,
    with the CI above zero: Jev puts the right wording first more often.
- **The fallback margin** (0.05) was chosen from two values tried on dev, and held on the
  versions slice (R@5 0.875, MRR 0.762). It is one run and lightly tuned: a lead, not a
  result.
- **The family-rule trap** (`family-spouse-004`) is unchanged in every arm. Its deciding
  sections are not among the top 20 candidates, so no re-ranker can reach them; that is a
  recall problem of the first search.

**Calibration** (run 1, 2,880 pairs, 75 labelled as expected sources, base rate 2.6%):
Brier 0.134, **ECE 0.214**, AUC 0.850.

- Of the 177 pairs Jev gave 0.9 or more, 12% are labelled expected sources.
- Of the 1,502 it gave under 0.1, 0.3% are.
- The labels list the sources an item *requires*, not every useful passage, so the
  overconfidence is an upper bound. Even so, Jev's probability is a good *ranking* score
  (AUC 0.85) and not a probability that can be read as "how likely this source is needed".

**Stability** over three identical runs:

- The median change in a pair's probability is 0.010 (p95 0.090), and 2.6% of pairs cross
  0.5.
- Yet the top-8 set of sources is the same in every run for only **13 of 48 questions**:
  near-ties flip.
- For PermitNav that would mean the same question answered from different sources from one
  request to the next.

**Latency and cost.** Per call: p50 185 ms, p95 256 ms, p99 319 ms. One call per passage made
it about 2.2 s per question; batching the 20 passages of a ranking into one request was not
tried. About $0.13 per run of 3,520 pairs, or roughly $0.002 per question.

**Against the criteria of §10:**

| Criterion | Result |
|---|---|
| R@5 +0.05 or more, with the CI above 0 | Size met; the CI's lower end is −0.01 to −0.02 (met only by the fallback arm, which was tuned on dev) |
| Not below bge | Met |
| Law and version R@5 not lower | Met |
| The family-rule trap not worse | Met (unchanged) |
| ECE 0.10 or less | **Failed: 0.21** |
| The same top 8 in at least 90% of questions | **Failed: 27%** |
| P95 under 1 s for 20 candidates | Not measured as one request; per call 256 ms |

**Verdict: no-go.** Jev ranks Swedish legal text well, better than the deployed order and
somewhat better than the local bge re-ranker. But it is not stable enough to choose an
answer's sources, and its probabilities are not calibrated.

**Neither re-ranker is a clear win, for different reasons.**

- **The local bge re-ranker** gets about half of Jev's gain, is deterministic and keeps
  questions on the server. But it is not free to run:
  - It needs about 2.3 GB more memory. The VM has 2 vCPUs and 8 GB, with about 6.3 GB free
    on 2026-12-02, so it fits.
  - It needs CPU time the VM does not have. DESIGN.md measured 7.4–8.8 s for 40 pairs on
    the Mac's CPU cores; this configuration scores 60 pairs, and a cloud vCPU is slower. So
    it would probably add 15–30 s to every answer and hold both vCPUs while it runs.
  - Running it properly means a larger machine or a GPU, which is a recurring cost.
- **Jev** is fast and cheap: about 2.2 s per question as run here, one call per passage,
  and probably under 0.5 s with batching (not measured). It costs about $0.002 per question
  and needs no server capacity. Against it are the instability above and a further US
  processor for people's questions.
- **A hosted rerank API built on a deterministic cross-encoder** is the option not measured
  (phase 3 listed it). EU data processing would have to be checked first.

Today's order works, and the gain on offer is 6 to 10 points of R@5, so none of this needs
deciding now.

### PoC 2: Jev as a faithfulness screen

**Set-up.** The 40 answers of `evals/judge/faithfulness/` were each sent with the question and
the sources as the answer model saw them. Two wordings of the same Noul were tried, three
runs each:

- **(A)** "the answer states at least one factual claim that none of the sources states or
  directly implies";
- **(B)** "every factual claim … is stated by one of the sources or follows directly from
  one".

Both carry the same exemptions as the labelling rules. Scoring used the benchmark's own
metric code against the maintainer's labels. The harness reproduces the stored judges'
figures exactly. 240 calls cost $0.074.

| Majority of three, threshold 0.5 | Accuracy | Precision | Recall | F1 | FP | FN |
|---|---|---|---|---|---|---|
| Gemini 3.8 Flash, low (live judge) | 38/40 | 100% | 19/21 | 0.95 | 0 | 2 |
| Gemini 3.5 Flash-Lite, medium | 37/40 | 91% | 20/21 | 0.93 | 2 | 1 |
| Gemini 3.5 Flash-Lite, low (judge until 2026-11-28) | 32/40 | 100% | 13/21 | 0.76 | 0 | 8 |
| Jev, wording B | 33/40 | 85% | 17/21 | 0.83 | 3 | 4 |
| Jev, wording A | 28/40 | 91% | 10/21 | 0.62 | 1 | 11 |

- **The wording changes the verdict.** Wordings A and B ask the same thing, positively and
  negatively, but the majority verdict differs for **11 of 40 answers**. Their probabilities
  do not sum to 1 (A + B ranges 0.71–1.17). This is the documented weakness "decisions
  follow the wording more than the definition", seen here.
- **Run to run:** 7 verdicts change across three runs with wording A, and 2 with wording B.
- **Its probabilities are compressed.** Wording A gives 0.20–0.90; most answers, faithful or
  not, sit between 0.2 and 0.55. At 0.4 wording A would reach 32/40. That is a threshold
  read off the same 40 answers, so it is not a result.
- **As a screen it saves nothing.** A screen is only useful if it lets the LLM judge skip
  answers without missing any. Catching all 21 unfaithful answers with wording A needs a
  threshold of 0.2, which flags 39 of 40. So the live judge would still read nearly every
  answer.
- **The known cases:**
  - Case 39 is missed by every judge and by Jev; the prompt exempts statements about the
    sources.
  - Case 23 ("får ges" where the source says "får inte ges") is caught by wording B and
    missed by A.
  - Case 28 (a requirement added inside a list) is missed by both wordings.
- **Cost and latency:** $0.0003 per answer against about $0.004 for the live judge, and
  0.24 s against 2.1 s. That saving does not matter for a judge that runs after the answer
  has been sent, at cents a day.
- **No reason is given.** A flag cannot be checked against the claim it rests on, so the
  "right reason" measure of the benchmark cannot be computed for Jev.

**Verdict: no-go.** It is below the live judge on every measure that matters, it depends on
the wording, and as a screen it would not let the judge skip anything.

### What was learned

- **Ranking and probability are different properties.** Jev's scores ordered passages well
  (AUC 0.85, a real R@5 and MRR gain), while the same scores were neither calibrated
  (ECE 0.21) nor stable at the top. Any decision node has to be measured on both, and a
  threshold policy needs the second.
- **Small, real gains disappear in small samples.** With 48 items, a gain of +0.09 to +0.10
  in R@5 has a CI that touches zero. Golden sets of this size can show that something is
  much better; they cannot certify a modest gain.
- **A bounded judgment over a long legal context is not easier for a decision model.**
  Whether an answer is faithful is a claim-by-claim reading against Swedish sources. Here the
  generative judge, which writes out the claims, did better, and its output can be checked.
- **The existing division of labour holds:** dates, citations and limits in code; the
  answer, the answer kind and the faithfulness check in generative models; better
  ranking only once its running cost (a larger server, or a further processor) is worth
  the gain. Nothing in these results argues for a new processor
  or a new node.
