---
name: pr-audit
description: Risk-first audit of a PermitNav branch before its pull request - what is risky or hard to undo, what was and was not verified, what was decided without asking, and what a person should check by hand. Use before opening a pull request, or when asked what is unverified or risky in a change. Not for finding bugs; that is a code review.
---

Report risk and evidence, so that a person knows where to look. Do not hunt for bugs: when a
code review ran, cite its open findings, and do not repeat them. Change no files.

Skip it for a change to documentation only, and say so. Prompts (`src/permitnav/prompts/*.md`)
and skills are not documentation.

## Gather

```bash
git fetch origin main
git status --short --untracked-files=all
git diff --stat origin/main...HEAD
git diff origin/main...HEAD
git diff HEAD
```

If the fetch fails, use the `origin/main` there is, and say so. Read untracked files too. Also
read `implementation-notes.md` at the root, if there is one.

A check counts only if it ran in this session, or its output is in front of you (a CI run, a
log), and only for the code it ran on. If the code it covers has changed since, it is not
verified. Do not rely on memory or on what a commit message says. A cheap check that is missing
may be run now; never run a paid one.

## Report

Five sections, in this order, with "None" where there is nothing. Short: the reader has five
minutes. Refer to code as `path:line-line`.

1. **Highest risk, hardest to roll back.** Worst first: what could go wrong, for whom, and how
   it is undone. Migrations, deletion of data, deploy scripts, sign-in, privacy and spending
   come before size of the diff.
2. **Verified.** The exact command or the path through the app, and what was observed (counts,
   exit code, the reply). Say which checks used stand-ins for the models.
3. **Not verified.** Paths no check reached, mocked dependencies, skipped tests, differences
   from production, and every line the rules below add.
4. **Decisions and assumptions.** What was chosen without the user's word: scope, defaults,
   wording, trade-offs, departures from the issue.
5. **Check by hand.** One or two things for a person, each a command to paste or a `path:line`,
   with what to expect. Choose what is most costly if wrong and least covered by section 2. At
   least one is done by a person before the merge: ask for it, and never report it as done.

## Rules for this repository

Apply each one whose files changed.

| Changed | Say |
|---|---|
| `src/permitnav/` `answering/`, `retrieval/`, `agent/`, `reranking/`, `embedding/`, `llm/`, `prompts/` (the judge's aside), `service.py`, `prompting.py`, `negation.py`, `parsing/`, `corpus/` (what is indexed), any other module these import, or a model or answer setting elsewhere | Whether `permitnav eval-answers --judge` ran: baseline and candidate, how many runs each. Usually three (`docs/EVALS.md`). Pull request CI does not call the answer model; the smoke slice does, but only after the merge. If it did not run: not verified, answer quality. |
| `evals/judge.py`, `evals/faithfulness.py` in `src/permitnav/`, `prompts/judge_*.md`, or the judge's model | Whether `permitnav judge-calibrate` and `permitnav judge-faithfulness --run NAME` ran on the changed judge, and the result. Without `--run` the second only recomputes stored verdicts: no evidence for a change. |
| `migrations/`, or SQL anywhere | Whether the full test run through the driver passed: `up`, then `python3 .agents/skills/run-permitnav/driver.py py -m pytest -q` (minutes), then `down`. The stop hook runs no database tests. A migration is only tried on an empty database there: its effect on existing rows is not verified. |
| `deploy/update.sh` | Whether `.venv/bin/pytest -q tests/test_deploy_update.py` passed. The stop hook leaves it out. |

- **Relevance floor:** when a verification with the driver is cited, always list
  `BGE_M3_FLOOR` as not verified. The driver sets it to 0.
- **Paid evals** (`eval-answers`, `judge-calibrate`, `judge-faithfulness --run`, `smoke`): remind the
  user, with the command. Never start one.
- **Privacy:** the report may end up in a public pull request. Nothing from `private/`, no real
  user's question or answer, no secrets, no personal details. Describe such evidence by count
  and kind.
