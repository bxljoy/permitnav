# Build and source security

This covers PermitNav's repository and CI, not a penetration test or a claim that the
service is secure. Human-written and AI-generated changes run the same checks.

## Secret scan

`Secret scan` is an existing required GitHub Actions check. On a pull request it scans the
base-to-merge commit range, not just the final diff, so removal in a later commit does not
hide an earlier disclosure. Main pushes scan the event's before-to-after range; scheduled
and manual CI check the selected tip. Maintainers can run a one-time full reachable-history
check with `bash scripts/ci/scan-secrets.sh /path/to/verified/gitleaks "$(git rev-parse HEAD)" --history`.
The workflow pins and checks the Linux release archive hash before extraction. It neither
caches the executable nor hands it a repository write token or a deployment credential.

Findings fail the job; installation, invalid ranges, or scanner errors fail separately.
The scanner uses the packaged rules, not PR-supplied ignore files or inline allow comments.
With full redaction and no reports, the public job log says only whether there was a
finding or a scan error. For a finding, reproduce the range in a **private terminal** with
the pinned CLI and full redaction. Do not copy matches to PRs, logs, or artifacts. A
confirmed credential is revoked and replaced first; deleting the line is not enough.
GitHub secret scanning and push protection remain enabled. Neither check detects every
credential or inspects secrets present only on the VM.

Monitor upstream Gitleaks releases/advisories alongside Action updates. A version bump must
review the upstream release and archive digest, then test a generated non-credential in a
temporary Git repo, scan failure, and redaction before merge. Until a release addresses
[the report-permissions advisory](https://github.com/advisories/GHSA-w4h6-9gpx-7gm5), do not
request any report from this binary in CI. The CLI's license is MIT.
