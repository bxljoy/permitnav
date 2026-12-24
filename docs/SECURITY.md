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

## Report-only source, dependency and infrastructure review

`Security review` runs on PRs and pushes to `main`. It does not publish an image, deploy,
invoke a model, or use production secrets. Neither job is a required check yet. A
finding is reported without failing the job; failure to download, verify, extract,
analyze, upload CodeQL results, or validate expected reports fails the job. Inspect the
job, not just the PR's overall mergeability.

It also runs **once a day** and by hand (Actions, Security review, Run workflow), so that an
advisory published for unchanged code is found. Those runs do the Trivy checks below and the
image scan, not CodeQL, whose pinned queries say the same of unchanged code. GitHub starts
scheduled runs late, often by hours. The nightly `CI` run keeps the two existing audits.

| Check | What it covers | What it does not establish |
| --- | --- | --- |
| CodeQL | Python, JS/TS and GitHub Actions source using built-in security queries, without building the application. Review native Code Scanning alerts and the full-run job summary; PR annotations alone are not the baseline. | Business rules, correct ownership/access boundaries, runtime data handling, or dependencies. |
| Trivy lockfiles | `uv.lock` and `web/package-lock.json`, including dev, optional Python extras and transitive packages represented in those locks. Report includes package counts. | Whether every locked package ships in production, exploitability, OS or installed packages, provenance, or full license coverage. |
| Image scan | The PermitNav API image as published, read from the registry by digest: Debian packages and the installed Python packages. After each merge (in `CI`, once the image is pushed) and daily. | What the VM runs at that moment, images of PRs, Caddy and PostgreSQL's images, software that is in no package list, or whether a finding can be exploited here. |
| Temporary Caddy image | `ghcr.io/bxljoy/permitnav-caddy` (`deploy/caddy/`): compared with the official image and scanned when built; scanned daily, with a look for an official release that replaces it. | What the VM runs, and PostgreSQL's image. |
| Trivy IaC | Dockerfile and tracked Terraform source, using rules embedded in the pinned binary. | A real Terraform plan, live GCP IAM/firewalls, Caddy policy, or built images. |
| Compose assertions | Render both Compose files with dummy values, without starting services. Check that Caddy publishes only TCP 80/443 and no other service publishes ports. Report privileged mode, extra capabilities/devices, host network/PID/IPC, and direct bind mounts other than the read-only Caddyfile. | Live settings, Caddy routing, host paths behind named-volume driver options, other namespace settings, or general container hardening. |
| Existing audits/Dependabot | Retains the Python all-extras audit, npm runtime audit, dependency alerts and update PRs. | Advisory feeds and package matching differ; matching inventory or zero findings does not prove equivalence. |

### The image scan

- **Which image:** after a merge, the image of exactly that commit. Daily, the latest one
  published from `main`, whether or not a build ran or passed that day; the report says when
  it is of an older commit than the newest. The tag is turned into a digest first, and the
  report names the commit, the digest and the platform. A registry that does not answer fails
  the job: an older image is never scanned in its place.
- **Not the deployed image by itself.** The VM deploys the same image by the same digest, but
  later, and keeps the old one if a deploy fails. To check, compare the report's digest with
  `PERMITNAV_IMAGE` in the VM's `.env`, or its commit with the last line of the
  `permitnav-deploy` log.
- **Three counts:** *CVEs* are different advisories, *packages* are different packages at a
  version, and *findings* are one for each CVE in each installed copy. All Critical findings
  are listed, and the High ones with a fix; the rest are counted.
- **Unsupported Debian** is said at the top and as a warning: without security support,
  missing findings prove nothing. The date is kept in `security-report.py`
  (`SUPPORTED_UNTIL`), because the pinned Trivy has none for Debian 13. A release that is not
  listed there gives a warning too: add it, with its date from debian.org, when the base
  image moves to it.
- **Findings leave the job green**, with a warning on the run. The job **fails** when the
  scan is not complete: Trivy not verified, database missing or older than 24 hours, image
  missing, another image or platform than asked for, or a report that is malformed or lacks
  Debian's packages or the application's. The VM's deploy waits for neither.

### Weekly review

Nobody is notified of a finding: a green run sends no email, so somebody has to look. GitHub
emails about a scheduled run that failed, if the account's Actions notifications are on.

1. Open the newest daily run of `Security review`. **Check its date:** GitHub stops schedules
   after 60 days without activity in the repository.
2. Read the warnings, then the image report: an unsupported system first, then Critical, then
   High with a fix. Compare with last week's.
3. For each new one, ask whether PermitNav uses the affected part, and whether a visitor can
   reach it. Severity alone does not say: a Medium in the web server can matter more than a
   Critical in a tool nobody runs.
4. Act on what matters with a PR, and keep details of how it could be exploited here out of
   public text. The VM deploys new commits only, so a rebuilt base image also takes a commit.

**By 4 January 2027**, after two weeks of daily runs, decide how findings should reach the
maintainer. Until then no job gets a further write permission or an outside service.

Review results using the run URL, commit, and printed DB timestamp/hash. Summaries omit raw
reports, code snippets, secret matches, rendered Compose values, and scanner debug logs.
Only CodeQL uploads native SARIF to GitHub Code Scanning; do not enable debug artifacts or
export databases. The Trivy job has only `contents: read`. CodeQL additionally requests
`security-events: write` for native uploads. Native upload passed on a same-repository PR;
the special upload path for GitHub's downgraded fork PR token has not been verified here.
No `pull_request_target` or cross-workflow artifact processing is used by these checks.
Trivy's IaC report must contain only the pinned version's check statuses (`PASS`, `FAIL`,
`EXCEPTION`). Missing or malformed statuses are scanner errors, not clean results.

### Baseline and triage

Before a blocking rollout, record and review the current findings by tool, repository
commit and DB/bundle version. Compare a future PR with its base under the same advisory
snapshot where possible: an issue present on both sides is existing debt or a new
disclosure, not necessarily a PR regression. Keep both existing audits until explicit
approval after comparing inventory **and advisory matching**, including dev/build, all
Python extras and transitive dependencies.

**A genuine external-fork run is still outstanding and is required before enabling
blocking security gates.** Have a non-maintainer contributor open a docs-only PR from
an external fork and use the normal workflow approval, if prompted. On the exact PR
head, verify that the existing checks and audits run, the security scan jobs get no
secrets or unnecessary write permissions, the build cannot write packages and does not
publish, the model smoke job is skipped, and native CodeQL upload succeeds with the
downgraded token. Record the check URLs and close the test PR without merging. Do not
change fork approval, credentials, or security settings to make the test pass.

For a future gate, confirm and promptly rotate leaked credentials. Prioritize exploited
vulnerabilities and production-relevant Critical/High findings, including packages
running in trusted build jobs. Triage based on exposure, reachability, actual data and
privilege, and available mitigation, not severity alone. Lower severity and local
build/test findings generally report unless their actual exposure warrants escalation.
A scanner failure is never a clean scan. Where a false positive, no-fix issue, or mitigated
finding needs an exception, review it explicitly with a tracking reference, exact affected
scope and version, justification, mitigation, owner, and expiry. Do not blanket-ignore
unfixed findings or make a permanent exception. **The pilot configures no exceptions.**
Use private reporting for sensitive details. Retain the application auth, origin,
conversation ownership, and textless-logging tests: scanners cannot replace them.

### Initial Terraform findings and production review

The owner accepted the current design trade-offs. These are review dispositions, not
scanner exceptions: all five findings remain visible in CI.

| Trivy finding | Classification and live evidence | Residual risk |
| --- | --- | --- |
| `GCP-0031` (High): public VM IP | **Intentional trade-off.** Direct Caddy ingress uses the VM's external IPv4 (no external IPv6 observed). Public TCP 80 redirects to HTTPS, and TCP 443 returned a healthy response directly at that address. The effective firewall did not expose the API or PostgreSQL ports publicly. | The web edge and VM are internet-facing; public ICMP is also allowed. |
| `GCP-0030` (Medium): project-wide SSH keys | **Mitigated.** The VM sets `enable-oslogin=TRUE`; neither the instance nor the project had SSH-key metadata. OS Login ignores metadata SSH keys. TCP 22 is restricted to the IAP path. | Reverify if OS Login, project metadata, or SSH access policy changes. |
| `GCP-0073` (Medium): default firewall rules | **Mitigated for this VM's public SSH/RDP.** Effective NIC rules allow TCP 22 from IAP at priority 900 and deny other IPv4 TCP 22/3389 at priority 1000, ahead of the default allows at 65534. | The default internal rule still permits broad traffic from the default network. PermitNav was the only Compute Engine VM listed there; revisit before adding workloads or network connectivity. |
| `GCP-0033` (Low): no customer key for the VM disk | **Intentional trade-off.** The attached boot disk reported no customer-managed or customer-supplied key and uses Google-managed encryption at rest. | No independent key revocation or key-level control by the operator. |
| `GCP-0066` (Low): no customer-managed key for backups | **Intentional trade-off.** No default customer key was configured on the bucket, and one sampled backup object's metadata showed no customer key. Cloud Storage encrypts at rest; public-access prevention and uniform bucket-level access are enabled. | No independent key revocation or key-level control; sampling did not inspect every backup. |

Evidence is a read-only point-in-time review on 2026-12-18: GCP instance and project
metadata, effective NIC firewall rules, IAP and IAM policy reads, disk and bucket metadata,
one backup object's metadata, and public HTTP/HTTPS health requests. No SSH login or
backup contents were tested. The operator's IAP tunnel permission check passed, but this
was not an exhaustive audit of every principal's effective or inherited IAM access.
Cloud Asset Inventory was disabled and was not enabled for this review.

Customer-managed keys would add independent key control, revocation, and key-use
visibility if required. They do not prevent an already-authorized principal from reading
data. Retain Google-managed keys for this deployment: CMEK would add cost and a key
availability dependency to startup or restore without an identified requirement.

### Initial CodeQL findings

The first full scan of `main` gave four High alerts (2026-12-18). CodeQL's severity is the
rule's, not a measure of the effect here.

**Fixed in the code** ([#182](https://github.com/bxljoy/permitnav/pull/182)); CodeQL closed
both on `main`:

| Alert | What it was | Change |
| --- | --- | --- |
| #3 `py/polynomial-redos`, `feedback.py` | **A confirmed vulnerability, availability only.** The time to look for an email address grew with the square of the text's length, and a match holds up the one server process. Reached by signed-in people. | Pattern rewritten to take time in proportion to the length. |
| #1 `js/incomplete-sanitization`, `App.test.tsx` | **A test's mistake, not a vulnerability.** It builds the expected text of an assertion, and is not in the built app. | All apostrophes replaced. |

**Dismissed as false positives** on 2026-12-18, after #182 was merged and its tests passed on
`main`. CodeQL still finds both patterns; the reasons are below:

| Alert | Why it is not a vulnerability | Change |
| --- | --- | --- |
| #4 `py/polynomial-redos`, `auth/routes.py` | **The dismissal is of the rewritten pattern.** The one before it did have a slow part, in the domain, which the 254-character limit on an address kept harmless. | Pattern rewritten, so that it no longer depends on the limit, which stays. |
| #2 `py/bad-tag-filter`, `site.py` | It filters only our own built page, and is not what makes HTML safe. | None to the code; a test added. |

`tests/test_email_patterns.py` holds both patterns to proportional time, and to accepting
exactly what they did before, addresses ending in a dot (`a@b.se.`) included.

**Alert #4.** The rewritten pattern takes time in proportion to the length:

- **One start:** `fullmatch` tries the match from the first character only. CodeQL 2.27.7
  points at the part before the `@` as if the match could start at any character.
- **One way to split:** the part before the `@` cannot hold an `@`, and only the first dot
  after the domain's first character can be the dot the pattern asks for.
- **Tests:** the old and new patterns agreed on about 156,000 texts, and inputs of a million
  characters finish well inside a limit that the old pattern ran past.
- **Probe:** with the start written out (`\A`), which `fullmatch` does not need, CodeQL
  reported the old pattern for its domain and the new one not at all. The code is not changed
  only to quiet the tool.
- **Reopen the alert if** the pattern changes, or is used with `search`, which may start
  anywhere.

**Alert #2.** `site.page` takes our own script tag out of the FAQ page, so that the app does
not draw the chat over it. It is not a defence against hostile HTML.

- **Trusted input:** the filter reads only `index.html` as our build wrote it, opened from
  the image when the service starts. No request, database text or fetched page reaches it.
- **What keeps markup in an answer from running:** the FAQ's text comes from the reviewed
  `faq.json`, is put in after the filter, and is escaped (`html.escape`). The site's
  Content-Security-Policy also allows no inline script. `tests/test_faq.py` checks the
  escaping with upper-case and oddly closed tags.
- **Reopen the alert if** `site.page` is given an `index` from anywhere else, if its `body`
  can hold text that is not escaped, or if the filter comes to be relied on to make HTML safe.

### Limits on saving and withdrawing feedback

Each signed-in person may send 40 saves in 24 hours and 120 withdrawals in an hour
(`FEEDBACK_SAVES`, `FEEDBACK_WITHDRAWALS` in `api.py`). Past the 40, 20 more may only replace
what is stored under the same code (`FEEDBACK_RETRIES`): the page asks a person whose save
was not confirmed to save again. After that a request is refused before its text is checked
and the feedback table opened.

Where asking without an account is enabled, visitors without an account may also save answers
for review and withdraw them, under separate per-address (IPv4 or IPv6 `/64`) and global caps:
5 saves per address and 50 across all visitors in 24 hours (`GUEST_FEEDBACK_SAVES`,
`GUEST_FEEDBACK_SAVES_ALL`), with 10 replace-only retries per address and 100 across all
visitors (`GUEST_FEEDBACK_RETRIES`, `GUEST_FEEDBACK_RETRIES_ALL`), and 30 withdrawals per
address and 300 across all visitors in an hour (`GUEST_FEEDBACK_WITHDRAWALS`,
`GUEST_FEEDBACK_WITHDRAWALS_ALL`).

- **Who is counted:** for signed-in people, the email address, as for the limit on questions,
  so that deleting an account and making it again does not start the count again; for visitors
  without an account, the internet address (or IPv6 `/64` network) plus the shared cap across
  all such visitors, so rotating addresses cannot fill the 500-row queue.
- **Privacy:** the counts are kept in memory only, under a keyed hash of the email or internet
  address. They hold when requests came, and nothing of what was saved or under which code.
  Nothing is logged. They are forgotten within ten minutes of their time being up, which the
  privacy notice tells people.
- **Who is not limited:** holders of an access token, which is nobody's account (the same as
  for the other limits of an account).
- **What is left:** a refused request still uses a worker (and looks up the session in the
  database for signed-in requests). While registration is open, one person can use several
  addresses, and 13 of them can fill the 500 unreviewed rows in a day; one alone can in 13
  days if nothing is reviewed meanwhile. Visitors without an account are capped globally at 50
  saves a day, so rotating addresses cannot fill the queue in a day or crowd out accounts. A
  limit on one person's unreviewed rows would mean storing whose they are, which the form
  promises not to do. A restart, so also a deployment, starts the counts again. A request
  refused for its form is not counted.

### The browser's copy of the feedback check

`web/src/feedback.ts` looks for an email address as the person types, with the server's
pattern. It had the same slow form as alert #3, which CodeQL did not report here, and could
slow down only that person's own tab. It is rewritten in the same way, and
`web/src/feedback.test.ts` holds it to proportional time and to finding what it did before.

### High findings with a fix in the API image

On 2026-12-18 the image had five such CVEs, in Debian's glibc, OpenSSL, zstd and shadow
packages, and no Critical ones. They came from the base image as its publisher last built it
(24 November 2026), not from a stale cache: our image started with the same layers as the
current `python:3.12-slim`, so building again did not remove them.

The Dockerfile now updates those eight packages, and no others, and fails the build if one is
older than its fixed version. A scan of the image built that way, on 2026-12-19, no longer
found any of the five, or any other High finding with a fix.

When the scan lists a new High finding with a fix, first see
whether a newer base image has it. If not, add the package and its fixed version there. Once
the base image has them all, remove the step.

A build reuses its cached layers: a still newer update of the same packages arrives only when
that step or the base image changes. The daily scan shows when one is needed.

### The database image

Production and CI run one PostgreSQL image, named by digest in `docker-compose.yml` and in the
three jobs of `ci.yml` (`tests/test_database_image.py` keeps them equal). It was named by the
tag `pg17` until 2026-12-19. That tag had moved to another Debian, which can sort text
differently: started on the existing data, it could make text indexes miss rows.

The daily `Security review` scans this image (report only) and says whether its makers have
something newer. The scan alone is not enough: it knows Debian's advisories, not those of
PostgreSQL, which comes from its own project's packages, or of pgvector, which is compiled
into the image. Their fixes come as new versions.

| The report says | What to do |
| --- | --- |
| A newer build of the tag | Debian's updates, with the same pgvector. PostgreSQL's minor version may be another: compare it, and read its release notes if so. |
| A newer PostgreSQL 17 release | Read its release notes first: some ask for indexes to be rebuilt. No dump is needed within 17. |
| A newer pgvector | Read its changes and upgrade notes against how we use it, then add it to `PGVECTOR_READ` in `check-database-versions.py` and note the result below. Until then the report warns: the list seldom says that a fix is one of security. Another first or second number is a change of behaviour: compare retrieval before and after. |
| The end of support, or another Debian | Not with these steps. It needs a plan of its own: dump into a new volume, because text can sort differently. |

**0.8.7 will probably not be built again.** Builds of earlier pgvector versions stopped when the
next one came out, and 1.0.0 came out on 2026-12-08. The next PostgreSQL 17 or Debian update is
then likely to come only with pgvector 1.x. That is a change of behaviour with a comparison of
retrieval, so plan for it before an urgent fix needs it: releases of PostgreSQL 17 come about
every three months. The same Debian (`-bookworm`) keeps it apart from a change of Debian.

**Read so far: 1.0.0** (2026-12-19). None of its fixes asks for an update now. We have one HNSW
index and no IVFFlat one, do not use iterative index scans, and the index was made on an empty
table, so the fix for parallel builds on changed rows does not concern it.

**To change the image**, always in a pull request of its own:

1. Take the index digest of the full tag, such as `0.8.7-pg17-bookworm`, never of `pg17`:
   `docker buildx imagetools inspect pgvector/pgvector:<tag>`. It must have `linux/amd64`.
2. Compare versions inside the old and new image: PostgreSQL, pgvector, and the Debian release
   with its C library (`ldd --version`). Another C library means a plan of its own, see above.
3. Scan both by the same database, and compare.
4. Change the digest in all four places, and the versions in the comment beside it. The tests
   and the retrieval eval then run on the new image.
5. Check that a recent backup can be restored. Merging restarts the database: choose a time
   away from the nightly jobs (02:30 and 03:30 UTC), and look at the site afterwards.
6. A new pgvector also needs `ALTER EXTENSION vector UPDATE`, as a step of its own: after it,
   the old image no longer fits.

**Never go back to a tag.** A deploy that fails goes back to the commit before by itself, with
the image still on the VM. After one that succeeded, the clean-up removes names no container
uses: a revert of the change that brought the digest (2026-12-19) would then download what
`pg17` means that day, another Debian, and start it on the existing data. To undo a change of
image, make a new one that names the earlier digest.

**If the registry no longer has the digest**, the VM keeps running from its own copy, but a new
VM could not start. The daily scan then fails: move to a newer build soon.

### Follow-up: a smaller API image

Open; not a vulnerability by itself. The image holds uv's download cache (a second copy of
most Python packages, with some build tools), the base image's unused `pip`, and `uv` itself.
Leaving them out would shrink the image and remove findings in code that never runs.

### Tool and database maintenance

Review tool and verifier pins monthly and following upstream security advisories. Trivy is
fetched in one place for every scan, `scripts/ci/install-trivy.sh`: validate the official
archive hash and exact Aqua Sigstore release identity with the hash-pinned Cosign binary.
Review [Aqua's March 2026 advisory](https://github.com/aquasecurity/trivy/security/advisories/GHSA-69fq-xp46-6x23)
and newer advisories before changing versions. Review CodeQL Action commit and official
bundle digest together; this pilot uses the fix for [GHSA-r4rr-x8p7-qv2x](https://github.com/github/codeql-action/security/advisories/GHSA-r4rr-x8p7-qv2x).
Before accepting an update, run the focused report fixtures and check a full hosted scan.

The Trivy cache is job-local, not restored from any Actions cache or uploaded. It fetches
one DB from the named upstream GHCR repository, checks the schema and that the DB was
updated within 24 hours, then fingerprints the bytes before and after the offline lockfile
scan. OCI verifies the download against the registry manifest; the fingerprint detects
snapshot changes, not a malicious upstream publisher. Use the embedded IaC rule bundle;
there is no extra rules download. A cache outage or stale upstream DB must not silently
pass. Revisit shared caching only if measured latency justifies the additional trust
boundary. This workflow uses standard public runners and no new service or artifact storage.
