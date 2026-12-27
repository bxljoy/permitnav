# Deploying PermitNav (phase 3)

One VM in an EU region on Google Cloud, running the same Docker Compose setup as local
development, with Caddy for HTTPS. Terraform creates the VM, a static IP, the firewall
(80/443 open; SSH only through Google's IAP tunnel; GCP's default allow-SSH and allow-RDP
rules outranked by a deny rule for this VM), the VM's service account and an EU
bucket for nightly database backups. Secrets live only in `/opt/permitnav/.env` on the VM.

## Create

```
gcloud auth login && gcloud auth application-default login
cd infra
cp example.tfvars permitnav.tfvars     # set project_id (git-ignored)
terraform init
terraform plan  -var-file=permitnav.tfvars
terraform apply -var-file=permitnav.tfvars
```

Then:

1. **DNS:** an `A` record for the service's subdomain pointing at the `ip_address` output,
   **DNS only** (no proxy: the proxy would see every question in plain text).
2. **Secrets:** open a shell (`ssh` output) and write `/opt/permitnav/.env` (mode 600,
   owned by root):
   ```
   DOMAIN=<the subdomain; the same as `domain` in permitnav.tfvars>
   API_TOKEN=<a new random token, not the local one; leave it out once accounts are on>
   POSTGRES_PASSWORD=<a new random password; the repo's is for local development only>
   OPENROUTER_API_KEY=<a server-only key with its own monthly credit limit>
   ANSWER_MODEL=anthropic/claude-haiku-5.5
   LANGFUSE_PUBLIC_KEY=...
   LANGFUSE_SECRET_KEY=...
   # optional (online evals, see below):
   MAINTAINER_TOKEN=<another random token, 32 characters or more, for the maintainer only>
   JUDGE_MODEL=google/gemini-3.8-flash
   JUDGE_REASONING_EFFORT=low
   LIVE_JUDGE_SHARE=1
   ```
3. **Start:** `sudo google_metadata_script_runner startup` (or reboot) builds and starts the
   containers.
4. **Corpus:** load the newest published eval corpus, the newest `eval-corpus-*` release
   (enough to answer; the daily refresh then reads the sources again):
   ```
   cd /opt/permitnav
   C="docker compose -f docker-compose.yml -f deploy/compose.prod.yml"
   sudo curl -fsSLO https://github.com/bxljoy/permitnav/releases/download/eval-corpus-2026-12-06/eval-corpus.txt.gz
   sudo $C cp eval-corpus.txt.gz api:/tmp/
   sudo $C exec api permitnav import-eval-corpus /tmp/eval-corpus.txt.gz
   ```
5. **Check:** `curl https://<subdomain>/health`, then a question with the token.

## Operate

On the VM, every command starts from:

```
cd /opt/permitnav
C="docker compose -f docker-compose.yml -f deploy/compose.prod.yml"
```

- **Logs:** `sudo $C logs -f api` for the API; `sudo $C exec caddy tail -f /var/log/caddy/access.log`
  for the web server's access log (path, status, timing; no bodies). Caddy's logs are files in
  the `caddy_logs` volume, a new one each midnight UTC, removed after 30 days (`deploy/Caddyfile`).
- **Updates deploy themselves:** every 5 minutes the VM checks `main`; for a new commit whose
  required checks passed, it pulls the API image CI built (`ghcr.io/bxljoy/permitnav-api`,
  run by digest; the VM never builds) and starts it; it is rolled back if it does not become healthy or the site stops answering over HTTPS
  (`deploy/update.sh`; `journalctl -u permitnav-deploy.service`; results in the
  `permitnav-deploy` log). A failed commit is skipped until a newer one arrives. To deploy now:
  `sudo systemctl start permitnav-deploy.service`. Changes to `infra/` (Terraform, the startup
  script) still need `terraform apply`, and the startup script a reboot or
  `sudo google_metadata_script_runner startup`.
- **The image package is public:** the VM pulls without credentials. GitHub made the package
  public on its first push because the image's `org.opencontainers.image.source` label links it
  to this public repository (checked: an anonymous pull works). If a pull ever fails with
  "unauthorized", check the package's visibility (profile → Packages → `permitnav-api`).
- **Rolling back by hand** (e.g. after a failed deploy that migrated the database): restore the
  backup if needed, `sudo git checkout <commit>`, set `PERMITNAV_IMAGE=<that commit's image
  digest>` in `.env` (the alert names it; empty means build from the checkout), then
  `sudo $C up -d` and `sudo $C up -d --force-recreate caddy` (Caddy does not see a changed
  Caddyfile otherwise). **If that commit's `docker-compose.yml` names the database image by
  the tag `pg17`** (before 2026-12-19), first give the image we run that name on the VM:
  `sudo docker tag pgvector/pgvector@sha256:<the digest in main's docker-compose.yml>
  pgvector/pgvector:pg17`. Compose would otherwise download what the tag means now, another
  Debian, which must not start on this data (`docs/SECURITY.md`, "The database image"). Do not
  edit the file instead: the next deploy cannot check out over it.
- **Disk** (30 GB, 21 GB used on 2026-12-25; `df -h /`, `sudo docker system df`): the API image
  3.9 GB, the other two 0.8 GB; the model 2.3 GB (`models`); raw downloads 2.0 GB (`raw`); the
  database 0.3 GB; the system 2.7 GB. Bounded: old images and the build cache (cleared by each
  deploy), container logs (compose files) and access logs (30 days). Growing: `raw`, by what
  changed at the sources; a page that says the same as its last copy is not saved again. To see
  it by source: `sudo du -h -d 1 /var/lib/docker/volumes/permitnav_raw/_data`.
- **Daily refresh (02:30 UTC):** fetches every source (statutes, Migrationsverket, rulings, the
  amendment register, the SFS feed, new amending-act PDFs and Lifos position papers),
  ingests what changed, dates
  undated wordings from the register, rebuilds older wordings from the acts, embeds what
  changed, then
  checks retrieval on the live corpus and golden-set drift (`deploy/refresh.sh`; `journalctl -u
  permitnav-refresh`; results in the `permitnav-refresh` log, failures raise "PermitNav refresh
  failed", newly drifted golden items "PermitNav golden items need review"). What
  changed is in the `change_log` table:
  `sudo $C exec db psql -U permitnav -c "SELECT observed_at, kind, unit_id FROM change_log ORDER BY id DESC LIMIT 20"`.
  New Lifos position papers not yet in `curation/position_papers.csv` are logged as `INFO`
  (`refresh lifos: new position papers ...`); run `permitnav import-lifos-feed` locally, fill
  in `decision` on the new rows, and open a pull request. Papers are matched by RS number only.
  If a new paper is a later version of a row without an RS number, write the number in that
  row's `key` and `rs` first, then run the import: the row and its decision are kept.
  To run it now: `sudo systemctl start permitnav-refresh.service`.
- **After a change to how web pages are read** (`parsing.webpage.READING` raised): the stored
  page sections must be read again before the next refresh, or its ingest refuses the pages
  and the refresh reports a failure. Take a backup (`deploy/backup.sh`), then, holding the
  deploy lock: `sudo flock /run/permitnav-deploy.lock $C run --rm -T api permitnav
  reread-pages --dry-run`, read the counts, and run it again without `--dry-run`. It reads
  each stored section from the HTML downloaded in its own period, withdraws the old reading,
  indexes the new one, all in one transaction, and logs each as `reread` (never `changed`).
- **Backups:** nightly at 03:30 UTC (`systemctl list-timers permitnav-backup.timer`), kept
  30 days. The VM can create, list and read backups, but not delete or overwrite them. Restore
  on the VM. Nobody may be served from the restored data, no backup taken of it and no deploy
  run over it before the deletions made since the backup have been applied to it again. As
  root, holding the deploy lock for the whole of it:
  ```
  sudo flock /run/permitnav-deploy.lock bash -s <<'RESTORE'
  set -euo pipefail
  cd /opt/permitnav
  C="docker compose -f docker-compose.yml -f deploy/compose.prod.yml"
  # The list must be the one the service has been writing to: a place that holds nothing
  # would be found out only if this database had used the list before its backup.
  grep -qx 'DELETION_LEDGER=gs://<backup bucket>/deletions' .env || { echo "check DELETION_LEDGER"; exit 1; }
  systemctl stop permitnav-backup.timer
  gcloud storage cp gs://<backup bucket>/db/<file>.dump /tmp/restore.dump
  $C stop api
  # Into an emptied database, in one transaction: --clean would leave tables the backup
  # does not have (the list's own bookkeeping among them), and a half-restored database
  # must never be what a start finds.
  $C exec -T db psql -U permitnav -d permitnav -v ON_ERROR_STOP=1 \
    -c 'DROP SCHEMA public CASCADE' -c 'CREATE SCHEMA public' -c 'CREATE EXTENSION IF NOT EXISTS vector'
  $C exec -T db pg_restore --single-transaction --no-owner -U permitnav -d permitnav < /tmp/restore.dump
  $C exec -T db psql -U permitnav -d permitnav -c 'TRUNCATE user_session'
  $C exec -T db psql -U permitnav -d permitnav \
    -c 'SELECT id, deletion_requested_at FROM app_user WHERE deletion_requested_at IS NOT NULL'
  $C up -d api
  rm /tmp/restore.dump
  RESTORE
  sudo $C logs api | grep -i "deletion list"
  sudo systemctl start permitnav-backup.timer
  ```
  `TRUNCATE user_session` signs everyone out: a restore brings back sessions that had been
  ended since the backup. An account the last query lists was being deleted when the backup
  was made; the service completes that deletion ten minutes after it has started and applied
  the list. If that is wrong for one of them (the person was told nothing was deleted), clear
  its mark within those ten minutes:
  `sudo $C exec -T db psql -U permitnav -d permitnav -c "UPDATE app_user SET deletion_requested_at = NULL WHERE id = '<id>'"`.
  **After a restore the API normally asks one question before it serves any account**: the
  list's newest object is older than two hours, because the service was down that long.
  `sudo $C exec api permitnav deletions status` shows it with the time that object was
  written. If that time is when the service stopped (up to about 70 minutes before it
  stopped or the database was lost, whichever came first), the list is whole: `sudo $C exec api permitnav deletions accept 'end:<object>' --reason "the service
  stopped at ..."`. If the service ran on after that time, deletions made since are not on
  the list: see the `end:` case below before accepting. The API applies
  the list of deletions each time it starts and logs "the deletion list was applied: N new
  objects, M deletions on them; removed what a restore brought back: X conversations, Y
  accounts". Until it has, it serves no account (signed-in requests answer 503), and
  `permitnav review show` and `find` and every `users` command do nothing (`review flagged`
  and `log` still list ids and times). Start the backup timer again only
  after that line. By hand, with the API stopped:
  `sudo $C run --rm api sh -c "permitnav migrate && permitnav deletions replay"`.
- **Langfuse's records** are removed by rule, not kept (`docs/DESIGN.md`, "How long Langfuse
  keeps its records"): the site's own the night after they are 21 days old (the refresh logs
  "TRACES PRUNED: ..."), and those of a deleted conversation within about ten minutes.
  `sudo $C exec api permitnav traces status` says how many wait and what is kept;
  `permitnav traces prune --dry-run` says what a run would delete.
  - An ERROR "Langfuse's old records were not all removed" gives the reason. Records can be
    listed from 29 days back only, so after eight failed nights the oldest are out of reach:
    do not leave it. "records say neither plainly ..." means a record without an environment,
    or with two: look at it in Langfuse and delete it there by hand if it is the site's.
  - The records named in the table `trace_kept` are never deleted (the shadow-judge
    comparison's 33). The site says which list that is in `.env`, and nothing is deleted
    unless the list in the database is that one. For this site (a count and a digest of the
    ids, which gives none of them away):
    `LANGFUSE_KEPT=33:b451362df4f5275f905adb1667b8754106c788cf60e4f7978fc818e58f942c2c`
    (`none` for a site that keeps none.) `permitnav traces status` says "KEPT LIST OK",
    "DIFFERS" or "NOT CONFIRMED".
    - After a restore, or on any "DIFFERS": **do not change the setting.** Put the list
      right from the copy of the ids kept outside the server,
      `sudo $C exec api permitnav traces keep --why "<reason>" <id> <id> ...`, until it
      says OK. A setting made to match a short list would let the missing records be deleted.
    - On a rebuilt server whose `.env` is new: put the line above back.
    - Emptying `judge_shadow` (`permitnav shadow clear`) does not touch the list.
    - A later shadow round's records are NOT kept by themselves: they go at 21 days like
      any other. Finish its review before then, or add them:
      `permitnav traces keep --new-records --why "<reason>" <id> ...` prints the new
      setting; put it in `.env` and here, then `sudo $C up -d api` (the running service
      reads the setting at its start) and check that status says OK.
  - Only `PERMITNAV_ENV=production` deletes. On a developer's machine the command refuses
    anything but `--dry-run`.
- **The list of deletions** (`DELETION_LEDGER=gs://<backup bucket>/deletions` in `.env`):
  every deletion of a conversation or an account is also written there, as an id and a time,
  so that a restore does not bring it back. `permitnav deletions status` says how many are
  not written yet (normally 0) and whether the list is verified. A bucket that does not
  exist or may not be used stops the API's start, and so does starting a database that has
  kept a list with `DELETION_LEDGER` unset (`DELETION_LEDGER=off` to do without on purpose).
  Never set, the API says so at each start and a restore brings back what was deleted
  after the backup; the privacy notice says which is the case.
  **If accounts answer 503 "signed-in use is paused"**, the list could not be applied or is
  in question: `sudo $C logs api | grep -i "deletion list"` says which. Unreachable mends
  itself. A question needs you: `sudo $C exec api permitnav deletions status` prints each
  open question with its id and what it means:
  - `unreadable:<object>`: look at it (`gcloud storage cat gs://<bucket>/deletions/<object>`)
    and make sure what it lists is deleted.
  - `absent:<object>` or `gap:<object>`: first check that `DELETION_LEDGER` names the right
    bucket and prefix (an `absent` question closes by itself once the object is found). If
    it does, recover the missing objects from the bucket's 7 days of soft delete
    (`gcloud storage ls --soft-deleted`, `gcloud storage restore`), or restore a newer
    backup.
  - `end:<object>`: the list's newest object is more than two hours old, and one is written
    every hour while the service runs. First check `DELETION_LEDGER` (a wrong place can end
    here too). If the service stopped at about the time shown, that is the list's end and
    nothing is missing. If it was running after that time, writing to the list had failed
    (the API's log says "deletions not written to the list yet"; the nightly job reports it)
    and the deletions made since are on no list: accepting means they may be back. If
    accounts were closed over another question since that time, nothing was written and
    nothing could be deleted: that is the list's end too. The answer holds for two hours;
    if the list still ends there at a later start, it is asked again. While the list is
    more than two hours stale, `review`, `users` and `deletions push` also stay closed
    until this is answered, even on a service that is running. Not asked about: the loss of
    the list's last two hours, and a restore made within two hours of its newest object.
  - `foreign:<object>`: the place named holds another list than this database's. Check
    `DELETION_LEDGER`; do not accept this unless you know why that object is there. If the
    place is right and this database was first started against a wrong or empty one (it
    then began a list of its own), restore the backup again with the right setting; do not
    accept.
  - `gap:<object>` saying "two writers": two objects were given one number (an upload that
    arrived late). Both were applied; accept it.
  When a question cannot be put right:
  `sudo $C exec api permitnav deletions accept '<question id>' --reason "<what you found>"`.
  That accepts the list as it is in that respect, including that deletions it no longer
  shows may be back; the reason is kept. Accounts are served again at the next try (within
  ten minutes. A restart is sooner but is a start: if the list's newest object is by then
  more than two hours old, it asks about the end as well).
- **Daily spend cap:** the site declines questions once a day's model spend reaches
  `DAILY_SPEND_CAP_USD` (default 5, Stockholm days; set it in `.env` to change it, then
  `sudo $C up -d`). It limits what a leaked access token can cost; normal use is a few cents
  a day. `sudo $C exec api permitnav spend` shows the last days. If questions were declined,
  the next daily refresh reports each such day in the `permitnav-refresh` log as an error
  (alert "PermitNav reached its daily spend cap", up to a day later; a day stays unreported
  until its error is logged). The cap does not cover a leaked OpenRouter key:
  that is what the credit limit on the server's key at OpenRouter is for.
- **Online evals:** every question is counted per day (`sudo $C exec api permitnav stats`:
  answer kinds, questions without an account and addresses that met a limit there, accounts
  that met theirs, second
  model calls, the live judge's verdicts, ratings; counts only) and its
  trace in Langfuse gets quality scores (`output_valid`, `citation_id_valid`, `language_match`,
  `second_call`, `judge_status`, `faithful`, `helpful`), the tag `kind:<answer kind>`, and the
  release (commit) and answer-configuration version it ran on. `faithful` means only that
  every claim is in a source the model was shown, not that the answer is right; an answer
  the judge did not judge has no `faithful` score at all (`judge_status` and the `judge`
  count say why). Two settings
  in `.env`, both off unless set, applied with `sudo $C up -d`:
  - `MAINTAINER_TOKEN` (off on this site since 2026-12-01, commented out in `.env`: no question
    text goes to Langfuse; see `docs/DESIGN.md`, "The maintainer's token"). Where it is set:
    requests sent with this token instead of `API_TOKEN` are traced with their text
    (Langfuse: user "maintainer"). Nobody else's are. (The page has no place to type a token
    while accounts are on: a token is for requests to the API, and for the page of an
    installation without accounts.)
    Keep it to yourself: whoever holds it has their questions recorded. Before other people
    get access, remember that these traces are your own data only as long as only you use it.
  - `LIVE_JUDGE_SHARE` (0 to 1) with `JUDGE_MODEL`: the share of answers the eval judge checks
    against their sources after they are sent. About $0.004 per judged answer with
    Gemini 3.8 Flash at low effort (more than the answer itself), counted towards the daily spend cap. It sends the question, answer and
    sources to the judge's provider: fine for your own questions, to be decided again before
    others use the site.
  - `ANSWER_RULING_NOTES=1`: the answer model reads a ruling's passage with notes on which
    part of the ruling it is (on since 2026-11-28). The judge still reads the sources' own
    text. A trace's answer step says whether it was on (`permitnav.ruling_notes_enabled`) and
    how many of its ruling sources (`permitnav.ruling_sources`) got notes
    (`permitnav.ruling_notes`); the daily counts have `ruling_notes`
    (`applied`/`ruling_without_note`/`none`). To switch it off: set it to `0` or remove the line,
    then `sudo $C up -d`.
  - `OPENROUTER_DATA_POLICY=zdr`: every model call (answer, translation, judge) is sent with
    the instruction to use only endpoints with zero data retention that neither store nor
    train on it; a call no such endpoint can serve fails. Unset (as now): the OpenRouter
    account's own privacy settings decide. Built 2026-11-29, not switched on.
  - **Accounts** (`AUTH_ENABLED=1`; built 2026-11-29, off). People sign in by a link sent
    to their email address or with Google, through Google Cloud Identity Platform; the
    server makes every call to it and the browser holds only a session cookie. The access
    tokens keep working beside it. Set up once, in the Google Cloud console of the project:
    1. Enable **Identity Platform**; add the providers **Email/Password with email link
       (passwordless) sign-in** and **Google**.
    2. Settings: keep **Link accounts that use the same email** (never switch it off: when
       an address signs in under a new id, the account here under its old id is deleted,
       which is only right while one address has one account there); turn on **email
       enumeration protection**; add the site's domain to **Authorized domains**.
    3. A **billing account** on the project: without one the provider sends 5 sign-in
       emails a day (25,000 with one).
    4. Credentials: an **API key** restricted to the Identity Toolkit API, and an **OAuth
       client** (web application) with the redirect URI `https://<site>/auth/google/callback`.
    5. In `.env`: `AUTH_PUBLIC_URL`, `AUTH_SECRET` (`openssl rand -base64 48`),
       `IDENTITY_PROJECT_ID`, `IDENTITY_API_KEY`, `GOOGLE_OAUTH_CLIENT_ID`,
       `GOOGLE_OAUTH_CLIENT_SECRET`, and `AUTH_ALLOWED_EMAILS` (your own address) while
       `AUTH_REGISTRATION` stays `closed`; then `sudo $C up -d`.
    6. Sign in once, then give your account the maintainer's role on the server:
       `sudo $C exec api permitnav users role <your address> maintainer`, and sign in again.
    `AUTH_REGISTRATION=open` lets anyone register, and is what production runs since
    2026-11-30 (the maintainer's decision; docs/DESIGN.md). Unset or `closed`, new accounts
    are made only for `AUTH_ALLOWED_EMAILS` and existing accounts keep working: the way to
    stop new sign-ups in a hurry without locking anyone out.
  - **The privacy notice** (`/privacy`, linked from the sign-in screen and beside every
    conversation). It names who runs the site and where to write, from `OPERATOR_NAME` and
    `OPERATOR_CONTACT` (an email address or an https address) in this file. Both are public
    once set; until they are, the notice says they are missing. `OPERATOR_POLICY` (optional,
    an https address) links your own general privacy policy and says the notice is the one
    that applies to PermitNav. Its wording describes what
    this deployment does: if you change a provider, a model, where backups go or how long
    they are kept, change `web/src/Privacy.tsx` and its date in the same change.
  - **A limit per person** (with accounts on): each account may ask
    `USER_DAILY_QUESTIONS` questions per Stockholm day (30 when not set; `0` for no limit
    per person; anything else that is not a whole number stops the start), and at most 6
    in a minute. The maintainer's role is not limited, and an access token is nobody in
    particular: for it, and for the site as a whole, `DAILY_SPEND_CAP_USD` is the limit.
    A person's count for today: `usage_day`, under a key that names nobody.
  - **Questions without an account** (off unless set, and only with accounts on):
    `GUEST_DAILY_QUESTIONS=5` lets a visitor ask that many questions per Stockholm day from
    one internet address without signing in, and `GUEST_DAILY_TOTAL` (100 when not set)
    bounds all such questions in a day together. The address is the one Caddy saw, so the
    per-address limit holds only behind the proxy as deployed here; the total holds
    everywhere. Set it in `.env` and restart the API; `0` or no value switches it off.
    How many were asked that way each day:
    `SELECT day, questions FROM usage_day WHERE subject_key = 'guests' ORDER BY day`.
    The privacy notice describes this only where it is switched on.
  - **Reading a conversation** (only for a reason the privacy notice gives; every reading is
    recorded before anything is shown). `sudo $C exec api permitnav review flagged` lists what
    the automatic check flagged (ids, no text). To read one:
    `sudo $C exec -e PERMITNAV_OPERATOR=<your name> api permitnav review show --message <id>
    --purpose flagged --reason "<why, in words>"`. Purposes: `reported`, `flagged`,
    `incident`, `security`; `--conversation <id>` for a whole conversation (not with
    `flagged`); `--who` for the account's address (only `reported` and `security`).
    For a report by email or a fault, find what to read first: `permitnav review find --trace
    <trace id>` (names nobody) or `review find --address <email> --purpose reported --reason
    "..."` (recorded). `permitnav review log` prints the record, which is kept a year. Write
    the reason as why, not who: no names or addresses in it. Do not read the tables with
    `psql`: that goes around the record, and the notice tells people it is not done.
  - **Deleting an account and exporting its data.** A signed-in person does both at
    `/account`. For someone who writes in and cannot sign in:
    `sudo $C exec -e PERMITNAV_OPERATOR=<your name> api permitnav users export <address>
    --out /tmp/copy.json --reason "<why>"` (recorded like a reading) (one file per account with that
    address, readable by its owner only; `sudo docker cp` it out, send it to them and
    remove it) and
    `sudo $C exec api permitnav users delete <address>`. Deleting removes the account at the
    sign-in service too, with the VM's own credential; that needs the one-permission role
    in `infra/main.tf` (`firebaseauth.users.delete`), applied with
    `terraform apply -target=google_project_iam_custom_role.delete_sign_in_accounts
    -target=google_project_iam_member.vm_delete_sign_in_accounts` (applied 2026-11-30).
    Without it, deleting answers "could not be deleted just now", deletes nothing, and the
    API's log says "the server may not remove accounts at the identity provider". A deletion
    that did not finish (the log says "account deletion not finished, will be completed")
    is completed by the API itself at its next start and every ten minutes; nothing needs
    doing by hand, and `sudo $C restart api` does it at once.
  - **Stored conversations** (`CONVERSATION_STORE=1`; built 2026-11-30, on in production
    since that day). With accounts
    on, a signed-in person's questions and answers are kept in PostgreSQL and come back on
    any device; without it, or with an access token, a conversation lives in its browser.
    It needs `AUTH_ENABLED` (the service refuses to start otherwise) and the page that
    shows stored conversations. Switching it off again stops storing and hides what is
    stored; it deletes nothing. A deleted conversation is still in the nightly backups
    until they age out (30 days): docs/DESIGN.md, "Step 4".
  - **A shadow judge, to try another judge before switching to it** (off unless set):
    `SHADOW_JUDGE_MODEL` (with `SHADOW_JUDGE_REASONING_EFFORT`, `SHADOW_JUDGE_LIMIT`, default
    100 answers, and `SHADOW_JUDGE_BUDGET_USD`, default 1). After the deployed judge has
    judged one of *your* answers (asked with `MAINTAINER_TOKEN`; nobody else's is ever
    shadowed), the second judge is asked about the same answer and sources. It sends no
    score, changes no count and nothing on the site; both verdicts go to the `judge_shadow`
    table (no text) and a `shadow_judge` step on the trace. It stops by itself at the limit
    or the budget, and at the daily spend cap. About $0.004 an answer.
    - How far it has come: `sudo $C exec api permitnav shadow status` (places taken, budget held,
      and how many answers were left out and why)
    - The review, with your questions and answers read from Langfuse (read it within
      Langfuse's 30 days): `sudo $C exec -T api permitnav shadow report > shadow-review.md`.
      The file holds your own questions; keep it out of the repository.
    - When the review is over: remove the three or four `SHADOW_JUDGE_*` lines, `sudo $C up -d`,
      then `sudo $C exec api permitnav shadow clear --yes` (removes every row).
- **If the access token or a key leaked:** with accounts on, leave `API_TOKEN` unset (accounts
  are the way in; see `docs/DESIGN.md`, "No access token beside accounts"). Where one is set:
  put a new random one in `.env` and run `sudo $C up -d`. For the OpenRouter key:
  delete the key at OpenRouter, create a new server-only key with a credit limit, put it in
  `.env`, `sudo $C up -d`. To let questions through again the same day after a capped day,
  raise `DAILY_SPEND_CAP_USD` for that day or wait for midnight in Stockholm.
- **Security updates** install daily by themselves; a reboot, when needed, at 04:30 UTC.

## Costs and the free trial

`e2-standard-2` in Stockholm is about $55 a month plus a few dollars for the disk, IP and
bucket: roughly half of the $300 trial credit over its 90 days. The trial credit does not
cover Vertex AI or partner models; the answer model runs through OpenRouter. Before the
trial ends (90 days), either upgrade the billing account or move: the setup is Docker
Compose, so moving means a database dump, a new VM and a DNS change.

## Tear down

`terraform destroy -var-file=permitnav.tfvars`. The backup bucket is kept unless emptied
first (`force_destroy = false`), so a destroy never deletes the backups by accident.
