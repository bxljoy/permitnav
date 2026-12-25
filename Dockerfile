# PermitNav API: the answering pipeline behind FastAPI, bge-m3 on the CPU (phase 3).
# The model weights are not baked in: they download once into the /models volume.

# The chat UI (phase 6), built once and served by the API itself (same origin as /ask).
FROM node:22.24.0-alpine AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM python:3.12-slim

# Debian security updates that the base image does not have yet: only the packages with a High
# finding that has a fix (docs/SECURITY.md). The versions are the least that will do, so that a
# newer update, or a base image that has them, is fine too; with anything older the build
# fails. Remove this once python:3.12-slim comes with them.
RUN set -eu; \
    fixed="libc6=2.41-12+deb13u6 libc-bin=2.41-12+deb13u6 \
      openssl=3.5.10-1~deb13u1 libssl3t64=3.5.10-1~deb13u1 \
      openssl-provider-legacy=3.5.10-1~deb13u1 libzstd1=1.5.7+dfsg-1+deb13u1 \
      passwd=1:4.17.5-0+deb13u1 login.defs=1:4.17.5-0+deb13u1"; \
    apt-get update; \
    apt-get install -y --only-upgrade --no-install-recommends \
      $(for one in $fixed; do echo "${one%%=*}"; done); \
    rm -rf /var/lib/apt/lists/*; \
    for one in $fixed; do \
      has=$(dpkg-query -W -f '${Version}' "${one%%=*}"); \
      dpkg --compare-versions "$has" ge "${one#*=}" \
        || { echo "${one%%=*} is $has, older than ${one#*=}" >&2; exit 1; }; \
    done

COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /uvx /bin/

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    HF_HOME=/models \
    DISABLE_SAFETENSORS_CONVERSION=1 \
    PYTHONUNBUFFERED=1

# Dependencies first (cached while only the code changes). On Linux, torch is the CPU-only
# build (pyproject.toml, [tool.uv.sources]).
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-dev --extra embed --extra api --extra mcp --no-install-project

COPY src ./src
COPY migrations ./migrations
# The public dev golden set and its recorded questions: the daily refresh checks retrieval
# against the live corpus with them, and both golden sets for drift (deploy/refresh.sh).
COPY evals/golden.dev.jsonl evals/golden.citizenship.jsonl evals/queries.dev.json ./evals/
# Which Lifos position papers are in scope: a person's decision (phase 4, slice 5)
COPY curation/position_papers.csv ./curation/
# The built chat UI; api.py serves it at / (PERMITNAV_WEB_DIR defaults to /app/web)
COPY --from=web /web/dist ./web
RUN uv sync --locked --no-dev --extra embed --extra api --extra mcp

RUN useradd --create-home --uid 10001 app \
 && mkdir -p /models /app/data/raw \
 && chown -R app:app /models /app/data
USER app
ENV PATH=/app/.venv/bin:$PATH

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=600s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=4)"

# The commit this image was built from (CI passes it): named on traces and in the daily
# counts, so a change in a quality rate can be set against a change of code. Last, so a
# new commit rebuilds nothing above.
ARG PERMITNAV_VERSION=unknown
ENV PERMITNAV_VERSION=$PERMITNAV_VERSION

# Migrations are idempotent; then serve. One worker: bge-m3 takes ~2–3 GB of memory.
CMD ["sh", "-c", "permitnav migrate && exec uvicorn permitnav.api:app --host 0.0.0.0 --port 8000 --workers 1 --lifespan on"]
