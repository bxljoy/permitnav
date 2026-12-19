#!/usr/bin/env bash
# Scan the PostgreSQL image docker-compose.yml names by digest (production runs the same), and
# see whether its makers have something newer. Report only, like scan-image.sh: findings and
# newer versions do not fail this, a scan or a comparison that is not complete does.
set -euo pipefail

trivy=${1:?Pass the path to the verified Trivy executable}
ci=$PWD/scripts/ci
report=$ci/security-report.py
umask 077
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
cache=$scratch/cache
# shellcheck source=scripts/ci/trivy-common.sh
source "$ci/trivy-common.sh"

reference=$(sed -nE 's/^ +image: (pgvector\/pgvector@sha256:[0-9a-f]{64})( +#.*)?$/\1/p' docker-compose.yml)
[[ $reference =~ ^[a-z/]+@sha256:[0-9a-f]{64}$ ]] \
  || scan_error 'docker-compose.yml does not name one database image by digest.'

cd "$scratch"
fetch_database
scan_remote "$reference"
summary=$(python3 "$report" image "$scratch/image.json" "${reference#*@}" database)
cat <<EOF
### Database image (report only)

- Scanned for linux/amd64: \`$reference\`
- **Not checked against what the VM runs.**

$summary

EOF
same_database
python3 "$ci/check-database-versions.py" "$scratch/image.json" "$reference"
