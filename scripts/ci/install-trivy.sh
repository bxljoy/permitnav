#!/usr/bin/env bash
# The one place Trivy is fetched: pinned by hash, and its signature checked to be of Aqua's own
# release workflow with a hash-pinned Cosign. Leaves the program at DIRECTORY/trivy.
set -euo pipefail

mkdir "${1:?Pass a new directory for Trivy}"
cd "$1"
fetch() {
  curl --fail --silent --show-error --location --retry 2 --max-time 90 \
    --proto '=https' --proto-redir '=https' --output "$2" "$1"
}
fetch https://github.com/sigstore/cosign/releases/download/v3.1.7/cosign-linux-amd64 cosign
echo '51c91de4d1a42872db0067b48518175e8cb08f6c1d53c21bdc8cb1c552f53afe  cosign' | sha256sum --check --strict
chmod +x cosign
archive=trivy_0.77.0_Linux-64bit.tar.gz
release=https://github.com/aquasecurity/trivy/releases/download/v0.77.0
fetch "$release/$archive" "$archive"
fetch "$release/$archive.sigstore.json" "$archive.sigstore.json"
echo "c9504e6ff8184b91e8e7266c84ad8538f76347f1e5488e07cb083855883cd9a6  $archive" | sha256sum --check --strict
./cosign verify-blob "$archive" --bundle "$archive.sigstore.json" \
  --certificate-oidc-issuer=https://token.actions.githubusercontent.com \
  --certificate-identity 'https://github.com/aquasecurity/trivy/.github/workflows/reusable-release.yaml@refs/tags/v0.77.0'
tar -xzf "$archive" trivy
