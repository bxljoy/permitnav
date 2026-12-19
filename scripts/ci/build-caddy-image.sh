#!/usr/bin/env bash
# Build PermitNav's temporary Caddy image and push it under each tag given. Prints
# image=REPOSITORY@DIGEST: what the registry holds, and what is to be checked and run.
set -euo pipefail

first=${1:?Pass at least one REPOSITORY:TAG}
tags=()
for tag in "$@"; do tags+=(--tag "$tag"); done
# One plain image: no index and no attestations, so that there is a single digest.
docker build --platform linux/amd64 --provenance=false --sbom=false "${tags[@]}" deploy/caddy >&2
for tag in "$@"; do docker push "$tag" >&2; done
digest=$(docker buildx imagetools inspect "$first" --format '{{.Manifest.Digest}}')
[[ $digest =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "::error::The registry gave no digest." >&2; exit 1; }
echo "image=${first%:*}@$digest"
