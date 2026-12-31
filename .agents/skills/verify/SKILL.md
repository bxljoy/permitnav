---
name: verify
description: Confirm that a PermitNav change works by running the real app and observing the changed behaviour. Use after changing code in src/, web/ or migrations/, before a commit or pull request, or when asked to verify a change.
---

Read `.agents/skills/run-permitnav/SKILL.md` and use its drivers; it is the only launch recipe.

1. From the diff, name the behaviour that changed and where it shows: API, UI, MCP, database or
   a direct call.
2. Run `up`, then exercise that behaviour, and one failure or edge case near it.
3. Run `down`, also when a step failed. One verification at a time in a checkout: `up` replaces
   and `down` stops whatever runs there. If `up` says another `up` or `down` is at work, run
   neither again: report **not verified**, checkout in use.
4. Report each command, what you observed (for the UI, look at the screenshot) and what was not
   verified.

Unit tests, type checks and lint do not count as verification, and never replace a live run. If
the app cannot run or the driver cannot reach the change, report **not verified** and why.
Always **not verified** here: answer quality (the models are stand-ins; see `docs/EVALS.md`), the
relevance floor (`BGE_M3_FLOOR`, which the driver sets to 0), and what a migration does to
existing rows (`up` migrates an empty database).
