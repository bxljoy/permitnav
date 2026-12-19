#!/usr/bin/env bash
# Everything a Caddy image must pass before production may name it, on exactly that image:
#   verify-caddy-image.sh TRIVY REPOSITORY@DIGEST
# Prints a report for the job summary.
set -euo pipefail

trivy=${1:?Pass the path to the verified Trivy executable}
image=${2:?Pass REPOSITORY@DIGEST}
[[ $image =~ @sha256:[0-9a-f]{64}$ ]] || { echo "::error::Pass the image by digest." >&2; exit 1; }
# The official image it is built on, by digest
official=$(awk '$1 == "FROM" && $3 ~ /^caddy:/ {print $3}' deploy/caddy/Dockerfile | sort -u)
[[ $official =~ ^caddy:[0-9.]+@sha256:[0-9a-f]{64}$ ]] \
  || { echo "::error::The Dockerfile does not name one official image." >&2; exit 1; }
docker pull -q --platform linux/amd64 "$official" >&2
docker pull -q --platform linux/amd64 "$image" >&2

printf '## Temporary Caddy image\n\n`%s`\n\nCompared with `%s`.\n\n' "$image" "$official"
python3 scripts/ci/check-caddy-binary.py "$official" "$image"
printf '\n### Behaviour with the production Caddyfile\n\n'
python3 scripts/ci/check-caddy-image.py "$official" "$image"
printf '\n'
bash scripts/ci/scan-caddy-image.sh "$trivy" "$image" "$official"
