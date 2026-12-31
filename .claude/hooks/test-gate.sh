#!/bin/bash
# Claude Code's Stop hook: a turn does not end while the fast tests for the changed files are
# red. Early feedback only; CI is the gate for a merge. Not run here: tests that need a
# database, tests/test_deploy_update.py (28 s), pyright, models and evals.
#
# exit 2: the turn goes on, with the end of the test output (stderr) as the reason.
# exit 0: the turn ends. After two refusals in one turn it ends red, and says so.
# Anything the gate cannot do itself (no .venv in a new worktree) lets the turn end, and is
# said. It never installs anything. Bash 3.2, as on macOS.
set -u
export GIT_OPTIONAL_LOCKS=0
MAX_REFUSALS=2 TAIL_LINES=60

say() { # to the person; Claude does not see it
  jq -cn --arg text "test gate: $1" '{systemMessage: $text}'
}

if ! command -v jq > /dev/null; then
  echo '{"systemMessage": "test gate skipped: jq is not installed"}'
  exit 0
fi
IFS=$'\t' read -r session active cwd < <(
  jq -r '[.session_id // "none", .stop_hook_active // false, .cwd // "."] | @tsv' 2> /dev/null
)
[ -n "${cwd:-}" ] || exit 0

# Where Claude works now. CLAUDE_PROJECT_DIR stays at the first checkout when a session moves
# to a worktree, so it is only for when Claude has left the repository.
checkout() {
  local top
  top=$(git -C "$1" rev-parse --show-toplevel 2> /dev/null) && [ -d "$top/src/permitnav" ] \
    && printf '%s' "$top"
}
root=$(checkout "$cwd") || root=$(checkout "${CLAUDE_PROJECT_DIR:-/}") || exit 0
cd "$root" || exit 0

# --- State: one file for each session, in the checkout's own git directory -------------------

state_dir=$(git rev-parse --absolute-git-dir)/claude-test-gate
mkdir -p "$state_dir" || exit 0
find "$state_dir" -type f -mtime +7 -delete
state=$state_dir/${session//[^A-Za-z0-9_-]/_}
refusals=0 tested='' result=''
[ -f "$state" ] && read -r refusals tested result < "$state"
# Only a new turn starts the count again, not a new state: every attempt at a fix is one.
[ "$active" = true ] || refusals=0
save() { echo "$refusals $tested $result" > "$state"; }
save

# --- What changed since main, committed or not -----------------------------------------------

base=$(git merge-base HEAD origin/main 2> /dev/null) \
  || base=$(git merge-base HEAD main 2> /dev/null) || base=HEAD
core='' infra='' web='' ruff='' gate=''
while IFS= read -r -d '' path; do
  case $path in
    src/*) core=1 ruff=1 ;; # every file: the prompts are Markdown
    tests/test_test_gate.py) gate=1 ruff=1 ;;
    tests/test_refresh_script.py | tests/test_image_scan_ci.py | tests/test_security_ci.py | \
      tests/test_database_image.py) infra=1 ruff=1 ;;
    tests/*) core=1 ruff=1 ;;
    .claude/*.md | .claude/*.json | .claude/*.txt | .agents/*.md | .agents/*.json | .agents/*.txt) ;;
    .claude/* | .agents/*) [ -L "$path" ] || gate=1 ruff=1 ;; # a link to a shared skill
    *.md | *.txt | docs/*) ;;
    # Python tests read these.
    web/src/api.ts | web/src/App.tsx | web/index.html | web/public/og.png) web=1 core=1 ruff=1 ;;
    web/*) web=1 ;;
    deploy/* | scripts/ci/* | .github/* | Dockerfile | .dockerignore | docker-compose*.yml)
      core=1 infra=1 ruff=1 ;;
    evals/* | migrations/* | scripts/* | curation/* | pyproject.toml | uv.lock | .python-version)
      core=1 ruff=1 ;;
    *.py) ruff=1 ;;
  esac
done < <(
  git diff --name-only --no-renames -z "$base" --
  git ls-files --others --exclude-standard -z
)
[ -n "$core$infra$web$ruff$gate" ] || exit 0

has_python='' has_web=''
[ -x .venv/bin/pytest ] && [ -x .venv/bin/ruff ] && has_python=1
[ -d web/node_modules ] && command -v npm > /dev/null && has_web=1

# The tools count as part of the state: once they are installed, the same files are tested. So
# do the checks chosen, which can grow when main moves.
fingerprint() {
  {
    echo "$has_python/$has_web $core/$infra/$web/$ruff/$gate"
    git rev-parse HEAD
    git diff --cached --binary --no-ext-diff --no-textconv
    echo ---
    git diff --binary --no-ext-diff --no-textconv
    git ls-files --others --exclude-standard -z | while IFS= read -r -d '' path; do
      echo "$path"
      if [ -L "$path" ]; then readlink "$path"; elif [ -f "$path" ]; then git hash-object -- "$path"; fi
    done
  } | git hash-object --stdin
}
now=$(fingerprint)

refuse() { # with the stored output: a line on skipped checks, or an empty one, then the failures
  if [ "$refusals" -ge "$MAX_REFUSALS" ]; then
    result=handed-back
    save
    say "tests are still RED after $MAX_REFUSALS attempts, and the turn has ended. $(head -n 1 "$state.log")Output: $state.log"
    exit 0
  fi
  refusals=$((refusals + 1))
  save
  {
    echo "test gate: the checks below fail (attempt $refusals of $MAX_REFUSALS)."
    echo "Fix the cause. If it is not from your changes, leave it and tell the user."
    cat "$state.log"
  } >&2
  exit 2
}

if [ "$now" = "$tested" ]; then
  [ "$result" = red ] && refuse
  exit 0 # passed, or red and already handed back
fi

# --- The checks, side by side ----------------------------------------------------------------

out=$(mktemp -d) || exit 0
names=() pids=()
trap 'rm -rf -- "$out"' EXIT
trap 'kill ${pids[@]+"${pids[@]}"} 2> /dev/null; exit 0' INT TERM
start() {
  local name=$1
  shift
  # No database, whatever the shell has: the tests that need one are for CI.
  env -u DATABASE_URL -u FORCE_COLOR NO_COLOR=1 "$@" > "$out/$name" 2>&1 < /dev/null &
  names+=("$name") pids+=($!)
}
pytest() { start "$1" .venv/bin/pytest -q --tb=short -p no:cacheprovider "${@:2}"; }

skipped=''
if [ -n "$core$infra$ruff$gate" ]; then
  if [ -n "$has_python" ]; then
    [ -n "$ruff" ] && start ruff-check .venv/bin/ruff check --quiet . \
      && start ruff-format .venv/bin/ruff format --check --quiet .
    # Not `-m "not db"`: without DATABASE_URL the tests that need a database skip themselves, and
    # the marker would also leave out about 55 that do not, such as those on the page's words.
    [ -n "$core" ] && pytest core --ignore=tests/test_deploy_update.py \
      --ignore=tests/test_refresh_script.py --ignore=tests/test_image_scan_ci.py \
      --ignore=tests/test_security_ci.py --ignore=tests/test_database_image.py \
      --ignore=tests/test_test_gate.py
    [ -n "$infra" ] && pytest infra tests/test_refresh_script.py tests/test_image_scan_ci.py \
      tests/test_security_ci.py tests/test_database_image.py
    [ -n "$gate" ] && pytest gate tests/test_test_gate.py
  else
    skipped='Python checks skipped, .venv is missing or incomplete in this checkout. '
  fi
fi
if [ -n "$web" ]; then
  if [ -n "$has_web" ]; then
    start web-types npm --prefix web run --silent typecheck
    start web-tests npm --prefix web run --silent test
  else
    skipped="${skipped}Web checks skipped, web/node_modules or npm is missing. "
  fi
fi

failed=()
for i in ${pids[@]+"${!pids[@]}"}; do
  wait "${pids[$i]}" || failed+=("${names[$i]}")
done
# Files that changed meanwhile: what was tested is neither state, so nothing is remembered.
tested=$now
[ "$(fingerprint)" = "$now" ] || tested=changed-meanwhile
if [ ${#failed[@]} -eq 0 ]; then
  result=passed
  save
  [ -z "$skipped" ] || say "$skipped"
  exit 0
fi
{
  echo "$skipped"
  for name in "${failed[@]}"; do
    echo "--- $name"
    tail -n $((TAIL_LINES / ${#failed[@]})) "$out/$name" | LC_ALL=C cut -c1-400
  done
} > "$state.log"
result=red
refuse
