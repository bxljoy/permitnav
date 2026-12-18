#!/usr/bin/env bash
# This gate deliberately never writes a Gitleaks report or relays scanner output.
set -euo pipefail

usage() {
  echo 'usage: scan-secrets.sh GITLEAKS HEAD [BASE|--history]' >&2
  exit 2
}

[[ $# == 2 || $# == 3 ]] || usage
scanner=$1
head=$2
base=${3:-}
scan_error() {
  echo "::error title=Secret scanner error::$1"
  exit 1
}

validate_commit() {
  [[ $1 =~ ^[0-9a-f]{40}$ ]] && git cat-file -e "$1^{commit}" 2>/dev/null
}

validate_commit "$head" || scan_error 'Scan head is not a local commit.'
case $base in
  --history|0000000000000000000000000000000000000000) range=$head ;;
  '') range="-1 $head" ;; # nightly/manual: the one checked-out commit
  *)
    validate_commit "$base" || scan_error 'Scan base is not a local commit.'
    range="$base..$head"
    ;;
esac

umask 077
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
# Do not load PR-supplied rules, fingerprint ignores, or inline allow comments.
printf '[extend]\nuseDefault = true\n' > "$scratch/config.toml"
: > "$scratch/.gitleaksignore"

status=0
"$scanner" git --config "$scratch/config.toml" --gitleaks-ignore-path "$scratch/.gitleaksignore" \
  --ignore-gitleaks-allow --redact=100 --exit-code 23 --no-banner \
  --log-opts="--diff-merges=first-parent $range" -- . >/dev/null 2>&1 || status=$?
case $status in
  0) echo 'Gitleaks completed: no findings in the selected commit range.' ;;
  23)
    echo '::error title=Potential secret::Gitleaks detected a potential secret. Inspect the selected range locally in a private terminal; rotate any verified credential. Never paste the value into GitHub.'
    exit 23
    ;;
  *) scan_error "Gitleaks did not complete successfully (exit $status)." ;;
esac
