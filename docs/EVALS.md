# How a change is evaluated

This page is the method: which checks exist, what each one can and cannot show, and the order
a change to answering goes through before it reaches the site. Results and decisions are not
repeated here. They are dated in [`DESIGN.md`](DESIGN.md), which is the record; the golden
set's format and commands are in [`evals/README.md`](../evals/README.md).

## Measures that are kept apart

- **Retrieval:** whether the sources that answer a question are among those found (R@5, MRR;
  [D16](DESIGN.md#d16-golden-items-required-groups-of-alternative-sources)). Needs no model.
- **Behaviour:** whether the answer is of the right kind: `answered`, a follow-up question,
  `not settled`, or out of scope.
- **Correctness:** whether the answer is right, judged against a reference answer written from
  the sources. Only offline, on golden items; a question asked on the site has no reference.
- **Faithfulness:** whether every claim in the answer is stated by a source the model was
  shown. Narrow on purpose. An answer can be faithful and wrong (a real rule applied to a
  permit it does not cover), so a high faithful rate is never reported as "the answers are
  right".
- **The judge itself:** whether the LLM judge agrees with a person. Improving the judge makes
  errors easier to see; it does not make answers better. A judge's verdict is never used as
  a label.

## The checks, from cheap to costly

| Check | When | Model calls | What it guards |
|---|---|---|---|
| Unit tests | every push | none | parsers, citations, quotations, privacy, behaviour kept when a feature is off |
| Retrieval eval (`retrieval-eval` job) | every push and pull request | none | R@5 and MRR on the dev set and the version slice, against minimums; named items that must be found (`--must-find`) |
| Smoke slices (`smoke` job) | merge to main, nightly | answer model, about $0.02 | answer kind, a citation, the reply's language on 12 stable questions; 4 salary questions with no failure allowed |
| Golden-set runs (`permitnav eval-answers --judge`, repeated) | a change to answering, by hand | answer model and judge | behaviour and correctness per item, on the dev set and the slices (interpretation, versions, multi-turn, situational, kinds, regressions) |
| Judge benchmarks (`judge-calibrate`, `judge-faithfulness`) | a change of judge model or prompt | judge | agreement with hand labels; known cases the judge must keep getting right |
| Hold-out | once per milestone | both | whether a gain on the dev set carries over to questions never tuned on |
| Online scores | every answer on the site | live judge | rates per day and per version: answer kind, output and citation validity, language, faithfulness, ratings |

The retrieval eval is deterministic: the corpus is a fixed public snapshot and the questions'
vectors are replayed, so a change in its numbers comes from the code under review.

## The loop

1. **A case is found.** By a live score (`faithful = false` is worth reading; `true` is weak
   evidence), a rating, a report, a failing golden item, or reading answers.
2. **A person confirms it**, against the original source and the context the model was given,
   using the labelling rules in DESIGN.md ("Labelling faithfulness by hand").
3. **The cause is named by layer:** source extraction, retrieval coverage or ranking, context
   assembly, generation, citation, the judge, or a stale version of the law. A judge that
   cannot see what the answer model saw is a judge problem, not an answer problem.
4. **A hypothesis is written before the run:** the one change, the expected effect, what
   could get worse, and the result that would reject it.
5. **Paired runs.** Baseline and candidate on the same questions, corpus, prompts and judge;
   one thing changed. Answers vary from run to run, so important comparisons are repeated
   (three runs is the usual minimum) and read per item, not only as a total.
6. **Regression.** The targeted questions show whether the case is fixed; the dev set and the
   other slices show what else moved, including shifts between answer kinds. A targeted set
   is never presented as a sample of real traffic.
7. **Hold-out.** Before a milestone's result is stated, a hold-out that nothing was tuned on
   is run once. After its failures have been read it is spent, and the next check needs a
   new one ([hold-out run](DESIGN.md#the-hold-out-run-phase-2-result),
   [hold-out 2](DESIGN.md#hold-out-2-and-the-close-of-phase-2)).
8. **Release.** Behind a setting that is off by default, with behaviour when off tested to be
   exactly what it was. It is switched on by the maintainer's decision, with a rollback and a
   stated set of things to watch.
9. **Guarded from then on.** The confirmed case becomes a generic golden item (no detail of
   the person who asked), so the offline suite covers it.

## Rules that keep the numbers honest

- **The dev set flatters.** Everything is tuned on it; the first hold-out scored 20 points
  lower on correctness. A dev result is a direction, a hold-out result is the claim.
- **Repeated runs are not more questions.** Five runs of one question measure its
  variability, not the system.
- **Severity is not averaged away.** A materially wrong legal conclusion is read and named,
  whatever the total does.
- **Rates are read per version.** Every trace and daily count carries the release, the
  answer configuration and the judge version; a rate is compared only within one judge
  version and one sampling share.
- **Planted and edited answers are reported apart** from natural ones, and a natural sample
  is not altered to balance it.
- **Hold-outs and raw questions stay private** (`private/`, never committed). Only generic,
  sanitised items go into `evals/` or to Langfuse.
- **One run of the golden set is not a ship decision.**

## A new experiment

Copy this into DESIGN.md as the experiment's section, filled in before the first paid run:

```
Why: the harm or gap, with the cases that show it and whether a person confirmed them.
Cause: the layer, and the other explanations considered.
Change: the one thing that differs. Baseline and candidate: commit, settings, models.
Held fixed: corpus snapshot, retrieval, prompts, judge, rubric.
Measure: the primary result, and what must not get worse (faithfulness, kinds, cost, latency).
Questions: which sets, how chosen, and their known bias.
Runs: how many per arm; results per item.
Read by a person: which outcomes, and who decides.
Decision: merge off / switch on / reject. Rollback, and what is watched after.
```
