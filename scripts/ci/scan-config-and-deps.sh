#!/usr/bin/env bash
set -euo pipefail

trivy=${1:?Pass the path to the verified Trivy executable}
root=$PWD
umask 077
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
input=$scratch/input
cache=$scratch/cache
report=$root/scripts/ci/security-report.py
# shellcheck source=scripts/ci/trivy-common.sh
source "$root/scripts/ci/trivy-common.sh"

# Stage only declared public inputs; never scan .env, state, private data, or caches.
stage() {
  local file=$1
  [[ -f $file && ! -L $file ]] || scan_error 'Missing or symlinked scan input.'
  mkdir -p "$(dirname "$input/$file")"
  cp -- "$file" "$input/$file"
}
for file in uv.lock pyproject.toml web/package.json web/package-lock.json Dockerfile \
  docker-compose.yml deploy/compose.prod.yml deploy/Caddyfile; do
  stage "$file"
done
git ls-files -z -- ':(glob)infra/**/*.tf' > "$scratch/iac-files"
while IFS= read -r -d '' file; do stage "$file"; done < "$scratch/iac-files"
[[ -f $input/infra/main.tf ]] || scan_error 'No Terraform root to scan.'

cd "$scratch"
fetch_database
"$trivy" --cache-dir "$cache" fs --no-progress --skip-version-check --timeout 2m \
  --scanners vuln --include-dev-deps --skip-db-update --offline-scan --ignorefile '' \
  --format json --output "$scratch/locks.json" "$input" >"$scratch/scanner.log" 2>&1 \
  || scan_error 'Trivy lockfile analysis failed.'
same_database
python3 "$report" locks "$scratch/locks.json"

# Embedded rules are pinned with the binary. Static HCL only; no real plan or tfvars.
"$trivy" --cache-dir "$cache" config --skip-version-check --skip-check-update --timeout 2m \
  --include-non-failures --misconfig-scanners dockerfile,terraform --ignorefile '' \
  --format json --output "$scratch/iac.json" "$input" >"$scratch/scanner.log" 2>&1 \
  || scan_error 'Trivy Dockerfile/Terraform analysis failed.'
python3 "$report" iac "$scratch/iac.json"

cd "$input"
printf '%s\n' 'DOMAIN=permitnav.invalid' 'POSTGRES_PASSWORD=ci-fixture-only' > "$scratch/compose.env"
# Render only, with an empty environment and dummy interpolation; never start services.
env -i PATH="$PATH" docker compose --env-file "$scratch/compose.env" \
  -f docker-compose.yml -f deploy/compose.prod.yml config --no-env-resolution --format json \
  > "$scratch/compose.json" 2> "$scratch/compose.log" \
  || scan_error 'Could not render the production Compose configuration with dummy settings.'
python3 "$report" compose "$scratch/compose.json"
