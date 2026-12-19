#!/usr/bin/env bash
# Is there an official Caddy release newer than the one our temporary image is built from?
# Then the image should go (deploy/caddy/README.md). A warning, or with --refuse a failure,
# so that no new temporary image is published. Not being able to tell is always a failure.
set -euo pipefail

ours=$(awk '$2 == "github.com/caddyserver/caddy/v2" {print $3}' deploy/caddy/go.mod)
latest=$(gh api repos/caddyserver/caddy/releases/latest --jq .tag_name) || latest=
version='^v[0-9]+\.[0-9]+\.[0-9]+$'
if ! [[ $ours =~ $version && $latest =~ $version ]]; then
  echo "::error title=Caddy release::Could not compare our Caddy version with the latest release." >&2
  exit 1
fi
if [[ $ours == "$latest" ]]; then
  printf 'Caddy: %s is still the latest official release; the temporary image stays.\n\n' "$ours"
  exit 0
fi
modules=$(gh api -H 'Accept: application/vnd.github.raw' "repos/caddyserver/caddy/contents/go.mod?ref=$latest")
requires() { awk -v name="$1" '$1 == name {print $2}' <<< "$modules" | grep -E "$version" || echo '(unknown)'; }
printf '**Caddy %s is out** (ours is built from %s). It requires golang.org/x/net %s\n' "$latest" "$ours" "$(requires golang.org/x/net)"
printf 'and github.com/klauspost/compress %s.\n' "$(requires github.com/klauspost/compress)"
printf 'See "Going back to the official image" in deploy/caddy/README.md.\n\n'
if [[ ${1:-} == --refuse ]]; then
  echo "::error title=Caddy release::Caddy $latest is out: use it instead of publishing our own build." >&2
  exit 1
fi
echo "::warning title=Caddy release::Caddy $latest is out: see whether the temporary image can go." >&2
