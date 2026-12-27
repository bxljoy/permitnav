#!/bin/bash
# The daily refresh (phase 4), run by a systemd timer: fetch every source, ingest the changes,
# embed what changed, then check retrieval against the live corpus with the recorded dev
# questions. Runs in a one-off container from the image the service runs, so a deploy
# restarting the API does not interrupt it; the lock it shares with deploys keeps the two
# apart. Results go to Cloud Logging ("permitnav-refresh"); an ERROR raises the "refresh
# failed" alert (infra/monitoring.tf). The service keeps serving the last good versions.
set -euo pipefail

APP=/opt/permitnav
C=(docker compose -f docker-compose.yml -f deploy/compose.prod.yml)
MIN_R5=0.52 # the CI gate's values; the live corpus starts equal to the eval corpus
MIN_MRR=0.35

report() {
  gcloud logging write permitnav-refresh "$2" --severity="$1" --quiet || true
  echo "$2"
}
reported=0
log=""
finish() {
  local status=$?
  [ -n "$log" ] && rm -f "$log"
  if [ "$status" -ne 0 ] && [ "$reported" = 0 ]; then
    report ERROR "refresh failed unexpectedly (exit $status); see journalctl -u permitnav-refresh"
  fi
  exit "$status"
}
trap finish EXIT

cd "$APP"
exec 9>/run/permitnav-deploy.lock
flock 9 # wait for a running deploy to finish (deploys skip while this holds the lock)

log=$(mktemp)

# The daily spend cap (permitnav.spend), first, so that a failing refresh cannot hide it: a
# finished day on which questions were declined means the site's model spend reached the cap,
# which normal use never does. Usually a leaked access token. A day stays unreported until
# its error is logged, so a run that failed or never happened does not lose it.
set +e
"${C[@]}" run --rm -T api permitnav spend --unreported > "$log" 2>&1
spend_status=$?
set -e
capped=$({ grep '^SPEND CAP REACHED' "$log" || true; } | paste -sd';' -)
if [ "$spend_status" -ne 0 ]; then
  report ERROR "refresh spend check failed to run (exit $spend_status)"; tail -20 "$log"
elif [ -n "$capped" ]; then
  if gcloud logging write permitnav-refresh "refresh: $capped. If this was not you, look at who asked (an account, or a token where one is set; infra/README.md)" --severity=ERROR --quiet; then
    echo "refresh: $capped"
    "${C[@]}" run --rm -T api permitnav spend --mark-reported > /dev/null 2>&1 \
      || report ERROR "refresh spend check: could not remember the reported days"
  else
    echo "refresh: $capped (the error could not be logged; it is sent again next run)"
  fi
fi

# The list of deletions kept outside the database (permitnav.ledger), where one is set: a
# question open about it, deletions not written to it, or a list not written to for hours
# needs a person, and nothing else would say so (the service's own log is not watched). An
# ERROR here raises the same alert as a failed refresh.
if grep -q '^DELETION_LEDGER=gs://' .env; then
  set +e
  "${C[@]}" run --rm -T api permitnav deletions check > "$log" 2>&1
  list_status=$?
  set -e
  list=$({ grep -E '^DELETION LIST' "$log" || true; } | tail -1)
  if [ "$list_status" -ne 0 ] || [ -z "$list" ]; then
    report ERROR "refresh: ${list:-the deletion list could not be checked (exit $list_status)}; see infra/README.md"
    tail -20 "$log"
  else
    report INFO "refresh: $list"
  fi
fi

# Langfuse's records are removed by rule (permitnav.retention): the production site's after
# 21 days, and those of what was deleted here. Before the refresh, so that a failing
# refresh does not skip it; it stops by itself after half an hour. A night missed is made
# up by the next one, but not for ever: a record can be listed from 29 days back only, so
# after eight missed nights the oldest are out of reach.
set +e
"${C[@]}" run --rm -T api permitnav traces prune > "$log" 2>&1
prune_status=$?
set -e
pruned=$({ grep '^TRACES PRUNED:' "$log" || true; } | tail -1)
if [ "$prune_status" -ne 0 ] || [ -z "$pruned" ]; then
  why=$({ grep '^failed:' "$log" || true; } | tail -1)
  report ERROR "refresh: Langfuse's old records were not all removed (exit $prune_status; ${why:-no reason given}); they can be found for 30 days only, see infra/README.md"
  tail -20 "$log"
else
  report INFO "refresh: $pruned"
fi

set +e
"${C[@]}" run --rm -T api permitnav refresh > "$log" 2>&1
refresh=$?
set -e
# grep finds nothing on most days (no changes): never let that end the script.
summary=$({ grep '^REFRESH SUMMARY:' "$log" || true; } | tail -1 | sed 's/^REFRESH SUMMARY: //')
changed=$({ grep '^  changed: ' "$log" || true; } | sed 's/^  changed: //' | head -20 | paste -sd, -)
failed_steps=""
if [[ "$summary" == *"failed: "* ]]; then
  failed_steps="${summary#*failed: }"
fi
FAIL_LINES='((^ *|[: ])failed:| crashed:|not ingested|not read(able)?:|nothing downloaded|not downloaded|PDFs? missing|needs the embed extra)'
# Select causes only from steps that ultimately failed, drop SFSR statute errors that later
# recovered on retry (`sfsr <sfs>: <N> bytes ->`), and reserve the first persistent cause of
# every failed `== <step>` before topping up to 3 lines.
select_failures() {
  local mode=$1
  tr '\r' '\n' < "$log" | awk -v pat="$FAIL_LINES" -v failed="$failed_steps" -v mode="$mode" '
    BEGIN {
      active = (failed == "")
      if (failed != "") {
        n = split(failed, parts, ", ")
        for (i = 1; i <= n; i++) wanted["== " parts[i]] = 1
      }
    }
    /^== / {
      step = ++s
      active = (failed == "" || ($0 in wanted))
      next
    }
    active && /^sfsr [0-9]+:[0-9]+: [0-9,]+ bytes -> / {
      key = $1 " " $2
      sub(/:$/, "", key)
      recovered[step, key] = 1
      next
    }
    active && $0 ~ pat {
      raw = $0
      clean = $0; sub(/^  /, "", clean)
      key = ""
      if (clean ~ /^sfsr [0-9]+:[0-9]+: failed: /) {
        split(clean, w, " ")
        key = w[1] " " w[2]
        sub(/:$/, "", key)
      }
      if (key == "") {
        if (seen_in_step[step, clean]++) next
        if (++kept_in_step[step] > 10) next
      }
      if (key != "" && ((step, key) in idx_by_key)) {
        idx = idx_by_key[step, key]
        raw_line[idx] = raw
        clean_line[idx] = clean
        delete recovered[step, key]
      } else {
        entries[++ne] = step
        entry_key[ne] = key
        raw_line[ne] = raw
        clean_line[ne] = clean
        if (key != "") idx_by_key[step, key] = ne
      }
    }
    END {
      if (mode == "journal") {
        for (i = 1; i <= ne; i++) {
          st = entries[i]; k = entry_key[i]
          if (k != "" && ((st, k) in recovered)) continue
          if (!out_seen[st, clean_line[i]]++ && ++count[st] <= 10) print raw_line[i]
        }
        exit
      }
      for (i = 1; i <= ne; i++) {
        st = entries[i]; k = entry_key[i]
        if (k != "" && ((st, k) in recovered)) continue
        c = clean_line[i]
        if (out_seen[c]++) continue
        if (!(st in first)) {
          first[st] = c
          steps[++ns] = st
        } else if (nx < 3) {
          extra[++nx] = c
        }
      }
      for (i = 1; i <= ns; i++) out[++no] = first[steps[i]]
      for (i = 1; i <= nx && no < 3; i++) out[++no] = extra[i]
      for (i = 1; i <= no; i++) printf "%s%s", (i > 1 ? "; " : ""), out[i]
      if (no > 0) printf "\n"
    }
  '
}
reasons=$(select_failures summary)
new_papers=$({ tr '\r' '\n' < "$log" | grep '^NEW POSITION PAPER ' || true; } | sed 's/^NEW POSITION PAPER (not in the review file): //' | paste -sd';' - | sed 's/;/; /g')
# After an explicit ERROR report the script exits 0: the service's OnFailure unit then
# reports only kills and crashes, not a second time for a failure already reported.
# A failed step does not stop the checks below: they read the corpus as it now is, and a
# source that could not be fetched (the register, 2026-12-10) must not leave the night
# without its retrieval check and drift report.
# A failed fetch leaves the last reading in place; a failed ingest or index leaves the corpus
# partly updated, which the retrieval check's result then says.
partly=""
if [[ "$summary" =~ failed:.*(ingest|index) ]]; then
  partly=" (on a partly updated corpus: ingest or index failed)"
fi
if [ "$refresh" -ne 0 ]; then
  # Not marked as reported: an unexpected stop in the checks below is still reported as one.
  report ERROR "refresh: a step failed (${summary:-no summary})${reasons:+: $reasons}; journalctl -u permitnav-refresh has the log; the checks below still run"
  # Early fetch failures sit above the ingest/index lines that `tail -40` keeps, and `\r`
  # progress lines turn into `[blob data]` or flood `tail -40` if expanded line-by-line.
  select_failures journal
  awk '
    { gsub(/\r$/, ""); sub(/^.*\r/, "") }
    /^  [0-9,]+\/[0-9,]+ pages \(with English versions\)$/ { next }
    /^  embedded [0-9,]+\/[0-9,]+$/ { next }
    { print }
  ' "$log" | tail -40
else
  report INFO "refresh: ${summary:-no summary}${changed:+; units: $changed}"
fi
if [ -n "$new_papers" ]; then
  report INFO "refresh lifos: new position papers not in curation/position_papers.csv (run permitnav import-lifos-feed): $new_papers"
fi

# Retrieval on the live corpus: a source change can break it without any code change.
set +e
"${C[@]}" run --rm -T api permitnav eval --queries evals/queries.dev.json \
  --min-r5 "$MIN_R5" --min-mrr "$MIN_MRR" > "$log" 2>&1
eval_status=$?
set -e
result=$({ grep -E '^(gate passed|RETRIEVAL REGRESSION|GOLDEN-SET ERROR)' "$log" || true; } | head -3 | paste -sd';' -)
case "$eval_status" in
  0) report INFO "refresh eval: ${result:-passed}$partly" ;;
  2) report ERROR "refresh eval: a golden item's expected source is gone from the corpus (drift): $result$partly" ;;
  3) report ERROR "refresh eval: retrieval fell below the gate on the live corpus: $result$partly" ;;
  *) report ERROR "refresh eval failed to run (exit $eval_status)"; tail -20 "$log" ;;
esac

# Golden items whose sources changed since their date (D17): they need a person's review, which
# is not a failure. Items newly drifted are a WARNING (its own alert, once per item). Two
# checks, each remembered under its own set of files: the dev set with the public FAQ, and the
# citizenship set on its own (the FAQ is checked once). Their new items go out in one WARNING:
# the alert notifies at most once an hour, so a second WARNING the same night could go unseen.
drift_new=()     # the checks' "golden drift:" lines that name new items
drift_saves=()   # for each, the arguments to remember them with, once the WARNING is logged
drift_check() {
  local label=$1; shift
  local status drift
  set +e
  "${C[@]}" run --rm -T api permitnav golden-drift "$@" > "$log" 2>&1
  status=$?
  set -e
  drift=$({ grep -E '^golden drift:' "$log" || true; } | tail -1)
  if [ "$status" -ne 0 ] || [ -z "$drift" ]; then
    report ERROR "refresh drift check ${label:+($label) }failed to run (exit $status)"; tail -20 "$log"
  elif [[ "$drift" == *"(new:"* ]]; then
    drift_new+=("${label:+$label }$drift")
    drift_saves+=("$*")
  else
    report INFO "refresh drift: ${label:+$label }$drift"
  fi
}
drift_check ""
drift_check citizenship --file evals/golden.citizenship.jsonl --no-faq
if [ "${#drift_new[@]}" -gt 0 ]; then
  message="refresh drift: $(printf '%s; ' "${drift_new[@]}")"
  message=${message%; }
  # remembered as reported only once the warning is logged, so a lost alert comes back
  if gcloud logging write permitnav-refresh "$message" --severity=WARNING --quiet; then
    echo "$message"
    for args in "${drift_saves[@]}"; do
      # shellcheck disable=SC2086 # the arguments are fixed words, split on purpose
      "${C[@]}" run --rm -T api permitnav golden-drift $args --save > /dev/null 2>&1 \
        || report ERROR "refresh drift: could not remember the reported items (${args:-dev set})"
    done
  else
    echo "$message (the warning could not be logged; it is sent again next run)"
  fi
fi

reported=1
