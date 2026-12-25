#!/bin/bash
# Deploy on merge, pull-based (phase 3): a systemd timer runs this every 5 minutes. When
# origin/main has a new commit whose required checks passed, the VM checks it out (for the
# Compose files and the Caddyfile), pulls the API image CI built for that commit and runs it
# by digest, waits until the API is healthy and the site answers over HTTPS through Caddy, and
# rolls back to the previous commit and images if not. The VM never builds: it runs exactly
# what CI built.
#
# Pull, not push: GitHub needs no credentials for the VM, and nothing outside can reach in;
# the VM only reads the public repository. The ruleset on main already requires the checks;
# checking them again here guards against a push that bypassed the ruleset.
#
# Results go to Cloud Logging (log "permitnav-deploy"); an ERROR raises the "deploy failed"
# alert (infra/monitoring.tf). Every failure path reports: explicit reports below, an EXIT
# trap for anything unexpected, and the service's OnFailure unit for a killed run.
# Terraform changes (infra/) are applied by hand, not here.
set -euo pipefail

APP=/opt/permitnav
REPO=bxljoy/permitnav
REQUIRED=("Secret scan" "Lint, types and tests" "Retrieval eval (no models)" "Build image")
IMAGES=ghcr.io/bxljoy/permitnav-api # pushed by CI's "Build image" job, tagged sha-<commit>
STATE=/var/lib/permitnav
FAILED=$STATE/failed-deploy  # a commit that failed to deploy: skipped until main moves on
NOTED=$STATE/noted-check     # a commit whose check problem was already reported once
CHECK_WAIT=3600              # a required check still missing after this is reported
C=(docker compose -f docker-compose.yml -f deploy/compose.prod.yml)

report() {
  gcloud logging write permitnav-deploy "$2" --severity="$1" --quiet || true
  echo "$2"
}

# One run at a time, shared with the startup script's build (infra/startup.sh).
exec 9>/run/permitnav-deploy.lock
flock -n 9 || exit 0

# Run from a private copy: a deploy checks out new code, which may include a new version of
# this file, and bash reads a script while it runs. The lock (fd 9) is inherited.
if [ "${PERMITNAV_UPDATE_COPY:-}" != 1 ]; then
  copy=$(mktemp /run/permitnav-update.XXXXXX)
  cp "$0" "$copy"
  PERMITNAV_UPDATE_COPY=1 exec bash "$copy" "$@"
fi

reported=0
finish() {
  local status=$?
  rm -f "$0"
  if [ "$status" -ne 0 ] && [ "$reported" = 0 ]; then
    report ERROR "deploy run failed unexpectedly (exit $status); see journalctl -u permitnav-deploy"
  fi
  exit "$status"
}
trap finish EXIT
fail() { # report, then exit non-zero without a second, generic report
  report ERROR "$1"
  reported=1
  exit 1
}
note_once() { # report a check problem once per commit
  if [ "$(cat "$NOTED" 2>/dev/null)" != "$1" ]; then
    mkdir -p "$STATE" && echo "$1" > "$NOTED"
    report ERROR "$2"
  fi
  exit 0
}

cd "$APP"
git fetch -q origin main
current=$(git rev-parse HEAD)
target=$(git rev-parse origin/main)
[ "$current" = "$target" ] && exit 0
short=${target:0:7}
[ "$(cat "$FAILED" 2>/dev/null)" = "$target" ] && exit 0

# The required checks must have passed for exactly this commit.
if ! runs=$(curl -fsS "https://api.github.com/repos/$REPO/commits/$target/check-runs?per_page=100"); then
  echo "cannot read the checks for $short; trying again later"
  exit 0
fi
age=$(($(date +%s) - $(git show -s --format=%ct "$target")))
for check in "${REQUIRED[@]}"; do
  conclusion=$(printf '%s' "$runs" | python3 -c '
import json, sys
name = sys.argv[1]
runs = [r for r in json.load(sys.stdin).get("check_runs", []) if r["name"] == name]
run = max(runs, key=lambda r: r.get("started_at") or "") if runs else None  # the latest run
print("missing" if not run else run["conclusion"] if run["status"] == "completed" else "pending")
' "$check")
  case "$conclusion" in
    success) ;;
    pending) exit 0 ;; # still running
    missing)
      [ "$age" -lt "$CHECK_WAIT" ] && exit 0 # not started yet
      note_once "$target" "deploy of $short waiting: required check '$check' has not run after an hour (renamed job?)"
      ;;
    *) # failure, cancelled, …: not deployed; a re-run that passes is deployed then
      note_once "$target" "deploy of $short skipped: required check '$check' is $conclusion"
      ;;
  esac
done

# The image for the target commit, by digest (immutable, unlike a tag).
if ! docker pull -q "$IMAGES:sha-$target" >/dev/null 2>&1; then
  built=$(printf '%s' "$runs" | python3 -c '
import datetime, json, sys
runs = [r for r in json.load(sys.stdin)["check_runs"] if r["name"] == "Build image"]
done = max(r["completed_at"] for r in runs)
print(int(datetime.datetime.fromisoformat(done.replace("Z", "+00:00")).timestamp()))
')
  [ $(($(date +%s) - built)) -lt "$CHECK_WAIT" ] && exit 0 # just pushed: try again next run
  note_once "$target" "deploy of $short waiting: cannot pull $IMAGES:sha-$target after an hour (is the package public?)"
fi
new_image=$(docker inspect --format '{{index .RepoDigests 0}}' "$IMAGES:sha-$target")
old_image=$(sed -n 's/^PERMITNAV_IMAGE=//p' "$APP/.env")

set_image() { # the image Compose runs, kept in the VM's .env so a reboot runs it too
  local tmp
  tmp=$(mktemp "$APP/.env.XXXXXX")
  # grep exits 1 when no line is left (fine) and 2 on an error: never replace .env then.
  grep -v '^PERMITNAV_IMAGE=' "$APP/.env" > "$tmp" || [ $? -eq 1 ] || { rm -f "$tmp"; return 1; }
  [ -n "$1" ] && echo "PERMITNAV_IMAGE=$1" >> "$tmp"
  chmod 600 "$tmp" && mv "$tmp" "$APP/.env"
}

api_is() { # healthy, unhealthy or starting
  [ "$(docker inspect -f '{{.State.Health.Status}}' permitnav-api-1 2>/dev/null)" = "$1" ]
}
healthy() {
  for _ in $(seq 1 60); do # up to 5 minutes: a first start loads the embedding model
    api_is healthy && return 0
    sleep 5
  done
  return 1
}

# The site as a visitor reaches it, over HTTPS with a certificate browsers accept. Asked on
# this machine, so that DNS and the way here play no part.
domain=
read_domain() { # as Compose gives it to Caddy: it has its own rules for quotes and comments
  local name
  name=$("${C[@]}" config --format json 2>/dev/null | python3 -c '
import json, sys
print(json.load(sys.stdin)["services"]["caddy"]["environment"]["DOMAIN"])
' 2>/dev/null) || name=
  # Not found, in a new version that names things differently, say: the one known before stays
  if [[ $name =~ ^[A-Za-z0-9.-]+$ ]]; then domain=$name; fi
}
site_answers() { # the API's own good answer through Caddy, as the uptime check wants it
  answer= asked=1
  [ -n "$domain" ] || return 1
  asked=0
  answer=$(curl -sS --max-time 10 --noproxy '*' -w '\n%{http_code} %{time_appconnect}' \
    --resolve "$domain:443:127.0.0.1" "https://$domain/health" 2>/dev/null) || asked=$?
  [ "$asked" = 0 ] && [[ $answer == *'"ok"'*$'\n'"200 "* ]]
}
caddy_works() { # the site answers, or it is plainly the API that keeps it from answering
  site_answers && return 0
  [[ $answer == *"database unavailable"* ]] && return 0 # the API's own error, through Caddy
  # Too slow, after a good connection: the API hangs
  [ "$asked" = 28 ] && [[ ${answer##* } =~ [1-9] ]]
}
twice() { # what to ask, how often; twice in a row: what keeps crashing answers now and then
  local answers=0
  for _ in $(seq 1 "$2"); do
    if "$1"; then
      answers=$((answers + 1))
      [ "$answers" -ge 2 ] && return 0
    else
      answers=0
    fi
    sleep 5
  done
  return 1
}

why= # what did not work, for the report
works() {
  healthy || { why="the API is not healthy"; return 1; }
  read_domain
  # If the site was away before, going back would not bring it back, and this version may be
  # its repair: then only the API decides, and the report says so.
  [ "$web_before" = 0 ] || twice site_answers 12 || { why="the site does not answer over HTTPS"; return 1; }
}

deploy() { # commit, image, previous commit; each step checked (set -e is off inside `if`)
  why="the containers did not start"
  git -c advice.detachedHead=false checkout -q "$1" || return 1
  set_image "$2" || return 1
  "${C[@]}" up -d --remove-orphans || return 1
  if ! git diff --quiet "$3" "$1" -- deploy/Caddyfile; then
    # A single-file bind mount keeps the old file after checkout: recreate Caddy.
    "${C[@]}" up -d --force-recreate caddy || return 1
  fi
}

# Was the site there before? An API that is starting, after a reboot say, is waited for; one
# that does not come up is a version not worth going back to.
web_before=1
read_domain
if api_is starting; then healthy || true; fi
twice caddy_works 4 || web_before=0

migrations_changed=0
git diff --quiet "$current" "$target" -- migrations/ || migrations_changed=1
if [ "$migrations_changed" = 1 ]; then
  # The new code migrates the database on start; take a backup first, with nothing slow after
  # it: what visitors write from here on is not in it.
  BACKUP_BUCKET=$(sed -n 's/^BACKUP_BUCKET=//p' /etc/permitnav-backup.env) \
    "$APP/deploy/backup.sh" || fail "deploy of $short stopped: the pre-migration backup failed"
fi

if deploy "$target" "$new_image" "$current" && works; then
  docker image prune -af >/dev/null || true # images no container uses; a rollback re-pulls
  docker builder prune -af >/dev/null || true # a new VM's first build leaves 7 GB behind
  rm -f "$FAILED"
  if [ "$web_before" = 0 ] && ! twice site_answers 12; then
    report ERROR "deployed $short (was ${current:0:7}), but the site does not answer over HTTPS, as before the deploy: look at Caddy, its certificate and DOMAIN in .env"
    exit 0
  fi
  report INFO "deployed $short (was ${current:0:7})"
  exit 0
fi

reason=$why
mkdir -p "$STATE" && echo "$target" > "$FAILED"
if [ "$migrations_changed" = 1 ]; then
  # Old code on a migrated schema may look healthy and still fail: no automatic rollback.
  fail "deploy of $short failed ($reason) after migrating the database; NOT rolled back. Fix forward, or restore the pre-migration backup, check out ${current:0:7} and set PERMITNAV_IMAGE=${old_image:-<empty: build>} in .env (infra/README.md)"
fi
if deploy "$current" "$old_image" "$target" && works; then
  fail "deploy of $short failed ($reason); rolled back to ${current:0:7}"
fi
fail "deploy of $short failed ($reason) and the rollback to ${current:0:7} is not healthy either ($why)"
