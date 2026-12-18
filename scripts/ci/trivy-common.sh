# Shared by the Trivy scans (sourced). Expects: trivy, cache, scratch, report.
scan_error() {
  echo "::error title=Security scanner error::$1" >&2
  exit 1
}

# A private, fresh OCI DB cache for this job only; never restore a PR-writable cache. Run away
# from the checkout, so that Trivy cannot load a trivy.yaml from it.
fetch_database() {
  "$trivy" --cache-dir "$cache" image --no-progress --skip-version-check --timeout 4m \
    --db-repository ghcr.io/aquasecurity/trivy-db:2 --download-db-only >"$scratch/scanner.log" 2>&1 \
    || scan_error 'Could not download the Trivy vulnerability database.'
  db=$(python3 "$report" database "$cache/db")
}

same_database() {
  [[ $db == "$(python3 "$report" database "$cache/db")" ]] \
    || scan_error 'The Trivy DB snapshot changed during the scan.'
  printf 'Trivy DB (updated UTC and SHA-256): `%s`\n\n' "$db"
}
