#!/usr/bin/env bash
# Scan the PermitNav API image as published, read from the registry by digest: nothing is
# built, run or loaded into Docker. Report only: findings do not fail this, a scan that is not
# complete does.
#   scan-image.sh TRIVY COMMIT   the image of exactly this commit (after a merge)
#   scan-image.sh TRIVY          the latest published from the checked-out history (scheduled)
set -euo pipefail

trivy=${1:?Pass the path to the verified Trivy executable}
image=bxljoy/permitnav-api
ci=$PWD/scripts/ci
report=$ci/security-report.py
umask 077
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
cache=$scratch/cache
# shellcheck source=scripts/ci/trivy-common.sh
source "$ci/trivy-common.sh"

if [[ -n ${2:-} ]]; then
  commits=$2
else
  commits=$(git rev-list --first-parent --max-count=20 HEAD)
fi
# shellcheck disable=SC2086 # one argument for each commit
found=$(python3 "$ci/resolve-image.py" "$image" $commits)
read -r commit behind tag_digest digest <<< "$found"

cd "$scratch"
fetch_database
scan_remote "ghcr.io/$image@$digest"
summary=$(python3 "$report" image "$scratch/image.json" "$digest")

if [[ -n ${2:-} ]]; then
  which="the published image of commit \`${commit:0:7}\`"
elif [[ $behind == 0 ]]; then
  which="the latest published image, of commit \`${commit:0:7}\`"
else
  which="the latest published image, of commit \`${commit:0:7}\`, **$behind commits behind** the one checked out, which has no published image"
  echo "::warning title=Image scan::The newest commit has no published image; an older one was scanned." >&2
fi
cat <<EOF
### PermitNav API image (report only)

- Scanned: $which. **Not checked against what the VM runs.**
- Image digest (the VM names it by this): \`$tag_digest\`
- Scanned for linux/amd64: \`$digest\`

$summary

EOF
same_database
