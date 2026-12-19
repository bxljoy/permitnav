#!/usr/bin/env bash
# From outside: does the site answer as deploy/Caddyfile promises? A few ordinary requests,
# for use after a change of the web server (README.md). Changes nothing.
#   check-site.sh DOMAIN [extra curl options]
set -uo pipefail

domain=${1:?Pass the domain}
shift
failed=0
check() { # what, got, wanted
  if [[ $2 == "$3" ]]; then echo "ok      $1"; else echo "FAILED  $1: '$2', not '$3'"; failed=1; fi
}
ask() { curl --silent --show-error --max-time 15 --output /dev/null "$@"; }

check 'HTTP goes to HTTPS' "$(ask -w '%{http_code} %{redirect_url}' "$@" "http://$domain/")" "308 https://$domain/"
# curl refuses a certificate that is not valid for the domain
check 'HTTPS with a valid certificate, HTTP/2' "$(ask --http2 -w '%{http_version} %{http_code}' "$@" "https://$domain/")" '2 200'
check 'HTTP/1.1' "$(ask --http1.1 -w '%{http_version} %{http_code}' "$@" "https://$domain/")" '1.1 200'
check 'the API behind it' "$(ask -w '%{http_code}' "$@" "https://$domain/health")" 200
headers=$(ask --dump-header - "$@" "https://$domain/" | tr -d '\r' | tr '[:upper:]' '[:lower:]')
for name in strict-transport-security x-content-type-options referrer-policy content-security-policy; do
  check "header $name" "$(grep -c "^$name: " <<< "$headers")" 1
done
check 'no Server header' "$(grep -c '^server: ' <<< "$headers")" 0
curl --silent --max-time 15 --output /dev/null "$@" -w '%{certs}' "https://$domain/" \
  | grep -E -m3 '^(Issuer|Start date|Expire date):' || true
exit "$failed"
