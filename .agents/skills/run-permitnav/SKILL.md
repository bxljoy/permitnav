---
name: run-permitnav
description: Run, start, drive, test and screenshot PermitNav locally - the FastAPI API, the React chat UI, MCP and direct calls into the pipeline. Use when asked to run the app, see a change working, take a screenshot of the UI, ask it a question, or try retrieval or answering code without API keys, model downloads or the developer's database.
---

PermitNav is a FastAPI service over Postgres (pgvector) that also serves its built React UI.
`driver.py` starts all of it on a small corpus (the test fixtures: a law excerpt and one
Migrationsverket page) and talks to the API; `ui.mjs` drives the UI in headless Chrome.
Retrieval, citations, SQL, streaming and the UI are the real code. Only the embedding model
and the language model are stand-ins, so **this shows that a change works, not whether answers
are good** (that is `docs/EVALS.md`).

Paths are relative to the repository root. Every checkout has its own container, ports,
virtual environment and UI build (in `~/.cache/permitnav-run/`), so two can run at once. The
app gets no shell settings, and `.env`, `.venv`, `web/dist` and the development database are
neither read nor changed. `web/node_modules` is installed again when it is not what
`package-lock.json` asks for.

## Prerequisites

Docker running, `uv`, Node 22 or later, and Chrome (or `CHROME=/path/to/chrome`). Verified on
macOS only.

## Run (agent path)

```bash
python3 .agents/skills/run-permitnav/driver.py up
```

About 5 s once packages are cached. Run it again after any change, in `src/` or `web/`: it
restarts everything with a fresh database. It prints the address (port
8010, or another when that is taken) and the file that holds the access token, new each time;
the drivers read it themselves. Then:

```bash
python3 .agents/skills/run-permitnav/driver.py ask "När får arbetstillstånd ges enligt lagen?"
python3 .agents/skills/run-permitnav/driver.py ask "Gäller det min fru?" --history "Jag har arbetstillstånd." --as-of 2028-02-01
python3 .agents/skills/run-permitnav/driver.py mcp "arbetstillstånd två år"
python3 .agents/skills/run-permitnav/driver.py psql "SELECT authority, count(*) FROM unit GROUP BY 1"
python3 .agents/skills/run-permitnav/driver.py logs
```

Put `kind:follow_up`, `kind:not_settled` or `kind:out_of_scope` in a question to get that kind
of answer, and `kind:broken` for an unreadable model reply (a 502). The scripted model is
`reply` in `driver.py`: change it there when a case needs another answer.

The UI, one command per line:

```bash
node .agents/skills/run-permitnav/ui.mjs <<'EOF'
login
ask När får arbetstillstånd ges enligt lagen?
click .source
gone text=Loading…
text aside.panel
shot source
EOF
```

It prints each screenshot's path; look at the picture. On a failure it exits 1 and leaves
`failed.png`, when the page can still be drawn. Errors in the browser are printed at the end.

| command | what it does |
|---|---|
| `login` | opens the site and gets past the access-token form |
| `ask <question>` | asks and waits for the answer; fails if the page shows an error |
| `goto <path>` | `/privacy`, `/faq`, ... |
| `click <target>`, `wait <target>`, `gone <target>`, `text <target>` | target: a CSS selector, or `text=Copy answer` (visible text or label) |
| `type <text>`, `press Enter` | into what has the focus: `click textarea` first |
| `size 390x844`, `dark` | a phone; dark mode (before `login`) |
| `shot <name>`, `eval <js>` | a screenshot; an expression's value |

To see an error state, avoid `ask`, which stops there:

```bash
node .agents/skills/run-permitnav/ui.mjs <<'EOF'
size 390x844
dark
login
click textarea
type kind:broken
press Enter
wait [role=alert]
shot error-phone
EOF
```

Stop everything:

```bash
python3 .agents/skills/run-permitnav/driver.py down
```

## Direct invocation

Most changes are inside the pipeline. `py` runs Python in the server's environment, with
`DATABASE_URL` set to the running corpus:

```bash
python3 .agents/skills/run-permitnav/driver.py py - <<'EOF'
import os, psycopg
from permitnav.embedding.fake import FakeEmbedder
from permitnav.retrieval.retriever import Retriever

with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
    retriever = Retriever(conn, FakeEmbedder(model_id="BAAI/bge-m3"))
    for hit in retriever.search("6 kap. 2 a §", k=3):
        print(hit.unit_id, hit.heading)
EOF
```

## Test

With the driver up (the tests make databases of their own in its container; about 2 minutes):

```bash
python3 .agents/skills/run-permitnav/driver.py py -m pytest -q
```

One test is skipped here. The UI's checks:

```bash
cd web && npm run typecheck && npm test
```

## Gotchas

- **Nothing scores high enough with the fake embedder.** The service declines a question whose
  best source is under 0.55, a floor set for bge-m3. Without the driver's
  `service.BGE_M3_FLOOR = 0.0`, every question that names no section is `out_of_scope`. So
  the driver cannot show that floor working.
- **The fake embedder must be called `BAAI/bge-m3`.** A vector table belongs to one model, and
  `embed_chunks` raises `ValueError` for any other name.
- **The app hides the text of its own errors** (`textless.py`): `an uncaught error ended the
  program [ValueError at corpus/indexing.py:237]` is all a crash says. The driver switches that
  off for its server, so `logs` has the traceback; the `permitnav` CLI still does it.
- **A follow-on is searched with the earlier questions written into it**, so in one UI
  conversation the last `kind:` counts.
- **`uv sync --extra api` in the normal `.venv` removes PyTorch** when it was installed with
  `--extra embed`. Use `py`, or `uv run --no-sync`.
- **`web/dist` can be weeks old.** The driver builds the UI into its own folder at every `up`.
- **CI's `ruff check .` covers this folder too.**
- Not covered: accounts, stored conversations and guest limits (they need `AUTH_ENABLED` and
  Google's identity service; their tests use fakes), and real models.

## Troubleshooting

- **`nothing is running for this checkout`** or **`no server at ...`**: run `up`.
- **``another `up` or `down` is at work``**: one at a time for each checkout. `up` gives
  up at once, `down` after a minute. If the process it names is stuck, `kill` it: it
  cleans up after itself. After `kill -9` it cannot; run `down` then.
- **`the server stopped:`** followed by a traceback: the code under test failed at start.
  `up` has then stopped its database too; `server.log` stays.
- **`bge-m3 needs the embed extra`** from `py -m permitnav.cli index`: the driver's environment
  has no PyTorch, on purpose. `up` has already indexed the corpus.
