#!/usr/bin/env bash
# Scan PermitNav's temporary Caddy image (deploy/caddy/) as published. Report only, like
# scan-image.sh: findings do not fail this, a scan that is not complete does.
#   scan-caddy-image.sh TRIVY                     the image deploy/compose.prod.yml names by
#                                                 digest; while it names none, the current one
#   scan-caddy-image.sh TRIVY REPOSITORY@DIGEST OFFICIAL   exactly this image, compared with
#                                                 the official one by the same database; here
#                                                 a finding that should be gone is a failure
set -euo pipefail

trivy=${1:?Pass the path to the verified Trivy executable}
ours=ghcr.io/bxljoy/permitnav-caddy
# Any way of writing it, with a tag or quotes; a mention without one digest is an error below
named=
if lines=$(grep -E "^[^#]*$ours" deploy/compose.prod.yml); then
  named=$ours@$(grep -oE 'sha256:[0-9a-f]{64}' <<< "$lines" || true)
fi
reference=${2:-${named:-$ours:current}}
official=${3:-}
ci=$PWD/scripts/ci
report=$ci/security-report.py
umask 077
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
cache=$scratch/cache
# shellcheck source=scripts/ci/trivy-common.sh
source "$ci/trivy-common.sh"

[[ -n ${2:-} || -z $named || $named =~ ^$ours@sha256:[0-9a-f]{64}$ ]] \
  || scan_error 'deploy/compose.prod.yml does not name one Caddy image by digest.'
# It is published as one plain image, without an index: the digest is of exactly what runs.
docker buildx imagetools inspect --raw "$reference" > "$scratch/manifest" 2>/dev/null \
  || scan_error 'Could not read the Caddy image from its registry. Is it published, and public?'
digest=sha256:$(python3 -c '
import hashlib, json, sys
body = open(sys.argv[1], "rb").read()
json.loads(body)["config"]["digest"]
print(hashlib.sha256(body).hexdigest())' "$scratch/manifest" 2>/dev/null) \
  || scan_error 'The Caddy image is not one plain image.'
case $reference in
  *@*)
    repository=${reference%@*}
    [[ ${reference#*@} == "$digest" ]] || scan_error 'The registry gave another image.'
    ;;
  *) repository=${reference%:*} ;;
esac

cd "$scratch"
fetch_database
scan_remote "$repository@$digest"
summary=$(python3 "$report" image "$scratch/image.json" "$digest" caddy)
if [[ -n $official ]]; then
  scan_remote "$official" official.json
  summary+=$'\n\n'$(python3 "$report" compared "$scratch/official.json" "$scratch/image.json")
fi
cat <<EOF
### Temporary Caddy image (report only)

- Scanned for linux/amd64: \`$repository@$digest\`
- **Not checked against what the VM runs.**

$summary

EOF
same_database
