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

# scan_remote REPOSITORY@DIGEST [FILE]: the linux/amd64 image, read from its registry, into
# image.json or FILE. Trivy uses plain HTTP only for a registry on this computer.
scan_remote() {
  mkdir -p "$scratch/tmp" # the image's layers, unpacked while they are read
  TMPDIR=$scratch/tmp "$trivy" --cache-dir "$cache" image --no-progress --skip-version-check \
    --image-src remote --platform linux/amd64 --scanners vuln --pkg-types os,library \
    --list-all-pkgs --skip-db-update --offline-scan --ignorefile '' --timeout 8m \
    --format json --output "$scratch/${2:-image.json}" "$1" \
    >"$scratch/scanner.log" 2>&1 || scan_error 'Trivy image analysis failed.'
}
