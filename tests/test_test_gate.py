""".claude/hooks/test-gate.sh, Claude Code's Stop hook, run as it is: a real git repository, and
stand-ins for pytest, ruff and npm. The gate runs this file itself when a hook or a skill's
script changes, and leaves it out of its core tests."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
GATE = ROOT / ".claude/hooks/test-gate.sh"
# Red while the code under test says BROKEN; long output, with a line that is far too long.
STAND_IN = """#!/bin/bash
echo "$(basename "$0") $* db=${DATABASE_URL-unset}" >> "$T/calls"
if grep -qs BROKEN src/permitnav/a.py; then
  for i in $(seq 200); do echo "line $i"; done
  printf 'x%.0s' $(seq 5000); echo
  echo "FAILED tests/test_a.py"
  exit 1
fi
"""
FILES = {
    ".gitignore": ".venv/\nnode_modules/\n",
    ".claude/settings.json": "{}",
    ".agents/skills/run/driver.py": "",
    "README.md": "read me",
    "deploy/update.sh": "",
    "src/permitnav/a.py": "a = 1\n",
    "src/permitnav/prompts/answer.md": "Answer.",
    "web/src/App.tsx": "",
}


def git(where: Path, *args: str) -> str:
    who = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
    hooks = ["-c", "core.hooksPath=/dev/null"]
    done = subprocess.run(
        ["git", *who, *hooks, *args], cwd=where, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def write(where: Path, path: str, text: str) -> None:
    (where / path).parent.mkdir(parents=True, exist_ok=True)
    (where / path).write_text(text)


def install(where: Path) -> None:
    for tool in ("pytest", "ruff"):
        write(where, f".venv/bin/{tool}", STAND_IN)
        (where / ".venv/bin" / tool).chmod(0o755)
    (where / "web/node_modules").mkdir(parents=True, exist_ok=True)


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    repo = tmp_path_factory.mktemp("template") / "repo"
    for path, text in FILES.items():
        write(repo, path, text)
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "start")
    git(repo, "switch", "-qc", "work")
    install(repo)
    return repo


class Session:
    def __init__(self, root: Path, repo: Path) -> None:
        self.root, self.repo = root, repo
        write(root, "bin/npm", STAND_IN)
        (root / "bin/npm").chmod(0o755)

    def stop(
        self, active: bool = False, cwd: Path | None = None, session: str = "s1"
    ) -> subprocess.CompletedProcess[str]:
        event = {"session_id": session, "stop_hook_active": active, "cwd": str(cwd or self.repo)}
        env = os.environ | {
            "T": str(self.root),
            "PATH": f"{self.root / 'bin'}:{os.environ['PATH']}",
            "CLAUDE_PROJECT_DIR": str(self.repo),
            "DATABASE_URL": "postgresql://must-not-be-used",
        }
        return subprocess.run(
            [str(GATE)], input=json.dumps(event), env=env, cwd=self.root,
            capture_output=True, text=True, timeout=60,
        )  # fmt: skip

    def calls(self) -> list[str]:
        """What ran since the last time this was asked."""
        log = self.root / "calls"
        lines = log.read_text().splitlines() if log.exists() else []
        log.unlink(missing_ok=True)
        return lines


@pytest.fixture
def claude(template: Path, tmp_path: Path) -> Session:
    shutil.copytree(template, tmp_path / "repo", symlinks=True)
    return Session(tmp_path, tmp_path / "repo")


def ran(calls: list[str]) -> set[str]:
    """The groups of checks in the calls."""
    found = set()
    for call in calls:
        if call.startswith("ruff"):
            found.add("ruff")
        elif call.startswith("npm"):
            found.add("web")
        elif "--ignore=tests/test_deploy_update.py" in call:
            found.add("core")
        elif "tests/test_test_gate.py" in call:
            found.add("gate")
        else:
            found.add("infra")
    return found


def message(done: subprocess.CompletedProcess[str]) -> str:
    return json.loads(done.stdout)["systemMessage"] if done.stdout else ""


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("src/permitnav/a.py", {"core", "ruff"}),
        ("src/permitnav/prompts/answer.md", {"core", "ruff"}),  # product code, though Markdown
        ("evals/golden.dev.jsonl", {"core", "ruff"}),
        ("migrations/001.sql", {"core", "ruff"}),
        ("tests/fixtures/page.txt", {"core", "ruff"}),
        ("tests/test_security_ci.py", {"infra", "ruff"}),
        ("web/src/main.tsx", {"web"}),
        ("web/src/api.ts", {"web", "core", "ruff"}),  # it repeats the server's messages
        ("deploy/update.sh", {"core", "infra", "ruff"}),
        (".github/workflows/ci.yml", {"core", "infra", "ruff"}),
        (".agents/skills/run/driver.py", {"gate", "ruff"}),
        (".claude/hooks/new.sh", {"gate", "ruff"}),
        ("README.md", set()),
        ("docs/a page.md", set()),
        ("evals/README.md", set()),
        ("web/README.md", set()),
        (".agents/skills/run/SKILL.md", set()),
        (".claude/settings.json", set()),
    ],
)
def test_the_changed_files_decide_what_runs(claude: Session, path: str, expected: set[str]) -> None:
    write(claude.repo, path, "changed")
    done = claude.stop()
    assert (done.returncode, done.stdout, done.stderr) == (0, "", "")
    calls = claude.calls()
    assert ran(calls) == expected
    assert all(call.endswith("db=unset") for call in calls)


def test_nothing_changed_runs_nothing(claude: Session) -> None:
    assert claude.stop().returncode == 0 and claude.calls() == []


def test_a_link_to_a_shared_skill_is_not_code(claude: Session) -> None:
    (claude.repo / ".claude/skills").mkdir()
    (claude.repo / ".claude/skills/run").symlink_to("../../.agents/skills/run")
    assert claude.stop().returncode == 0 and claude.calls() == []


@pytest.mark.parametrize("step", ["commit", "stage", "delete"])
def test_a_change_is_seen_however_it_was_left(claude: Session, step: str) -> None:
    if step == "delete":
        (claude.repo / "src/permitnav/a.py").unlink()
    else:
        write(claude.repo, "src/permitnav/a.py", "a = 2\n")
        git(claude.repo, "add", "-A")
    if step == "commit":
        git(claude.repo, "commit", "-qm", "in the middle of the turn")
        assert git(claude.repo, "status", "--porcelain") == ""
    assert claude.stop().returncode == 0
    assert ran(claude.calls()) == {"core", "ruff"}


def test_a_state_that_passed_is_not_tested_again(claude: Session) -> None:
    write(claude.repo, "src/permitnav/new.py", "a = 2\n")
    claude.stop()
    assert claude.calls()
    assert claude.stop().returncode == 0 and claude.calls() == []
    write(claude.repo, "src/permitnav/new.py", "a = 3\n")  # the content of an untracked file
    claude.stop()
    assert claude.calls()


def test_a_failure_refuses_with_the_end_of_the_output(claude: Session) -> None:
    write(claude.repo, "src/permitnav/a.py", "BROKEN")
    done = claude.stop()
    assert done.returncode == 2 and done.stdout == ""
    assert "FAILED tests/test_a.py" in done.stderr and "attempt 1 of 2" in done.stderr
    assert "line 1\n" not in done.stderr
    lines = done.stderr.splitlines()
    assert len(lines) <= 66 and max(map(len, lines)) <= 400


def test_refusals_end_although_every_attempt_changes_the_files(claude: Session) -> None:
    stops = []
    for attempt in range(3):
        write(claude.repo, "src/permitnav/a.py", f"BROKEN {attempt}")
        stops.append(claude.stop(active=attempt > 0))
        assert claude.calls()
    assert [done.returncode for done in stops] == [2, 2, 0]
    assert "still RED" in message(stops[-1]) and stops[-1].stderr == ""
    # Handed back: talking on is not held up. A new turn that changes something is, from one.
    assert claude.stop().returncode == 0 and claude.calls() == []
    write(claude.repo, "src/permitnav/a.py", "BROKEN again")
    done = claude.stop()
    assert done.returncode == 2 and "attempt 1 of 2" in done.stderr


def test_stopping_again_without_a_fix_does_not_get_through(claude: Session) -> None:
    write(claude.repo, "src/permitnav/a.py", "BROKEN")
    first = claude.stop()
    claude.calls()
    second = claude.stop(active=True)
    assert second.returncode == 2 and "attempt 2 of 2" in second.stderr
    assert "FAILED tests/test_a.py" in second.stderr and first.returncode == 2
    third = claude.stop(active=True)
    assert third.returncode == 0 and "still RED" in message(third)
    assert claude.calls() == []  # the stored output, not another run


def test_a_fix_lets_the_turn_end(claude: Session) -> None:
    write(claude.repo, "src/permitnav/a.py", "BROKEN")
    assert claude.stop().returncode == 2
    write(claude.repo, "src/permitnav/a.py", "a = 2\n")
    done = claude.stop(active=True)
    assert (done.returncode, done.stdout) == (0, "")


def test_a_worktree_is_tested_where_claude_is_and_never_set_up(claude: Session) -> None:
    tree = claude.root / "a tree"
    git(claude.repo, "worktree", "add", "-q", str(tree), "-b", "other")
    write(tree, "src/permitnav/a.py", "BROKEN")
    done = claude.stop(cwd=tree / "src")  # CLAUDE_PROJECT_DIR is still the first checkout
    assert done.returncode == 0 and ".venv is missing" in message(done)
    assert claude.calls() == [] and not (tree / ".venv").exists()
    assert claude.stop(cwd=tree).stdout == ""  # said once
    install(tree)
    assert claude.stop(cwd=tree).returncode == 2  # the same files, now that they can be tested
    assert claude.stop().returncode == 0  # the first checkout has its own state
    assert git(tree, "status", "--porcelain") == "M src/permitnav/a.py"


def test_web_checks_without_packages_are_said_and_the_others_still_count(claude: Session) -> None:
    (claude.repo / "web/node_modules").rmdir()
    write(claude.repo, "web/src/App.tsx", "changed")
    write(claude.repo, "src/permitnav/b.py", "")
    done = claude.stop()
    assert done.returncode == 0 and "Web checks skipped" in message(done)
    assert ran(claude.calls()) == {"core", "ruff"}


def test_skipped_checks_are_said_beside_a_failure_too(claude: Session) -> None:
    (claude.repo / "web/node_modules").rmdir()
    write(claude.repo, "web/src/App.tsx", "changed")
    write(claude.repo, "src/permitnav/a.py", "BROKEN")
    assert "Web checks skipped" in claude.stop().stderr
    claude.stop(active=True)
    last = message(claude.stop(active=True))
    assert "still RED" in last and "Web checks skipped" in last


def test_checks_that_main_adds_by_moving_are_run(claude: Session) -> None:
    """The branch puts back what main has since fixed: only seen against the new main."""
    write(claude.repo, "web/src/main.tsx", "changed")
    git(claude.repo, "add", "-A")
    git(claude.repo, "commit", "-qm", "web")
    git(claude.repo, "switch", "-q", "main")
    git(claude.repo, "switch", "-qc", "history")
    git(claude.repo, "merge", "-q", "work")
    write(claude.repo, "src/permitnav/a.py", "a = 2\n")
    git(claude.repo, "commit", "-qam", "fix")
    fixed = git(claude.repo, "rev-parse", "HEAD")
    git(claude.repo, "revert", "--no-edit", "HEAD")
    claude.stop()
    assert ran(claude.calls()) == {"web"}
    git(claude.repo, "branch", "-f", "main", fixed)
    claude.stop()
    assert ran(claude.calls()) == {"core", "ruff"}


def test_a_result_is_not_kept_for_files_that_changed_meanwhile(claude: Session) -> None:
    write(claude.repo, "src/permitnav/a.py", "BROKEN")
    tool = claude.repo / ".venv/bin/pytest"
    tool.write_text("#!/bin/bash\necho 'a = 2' > src/permitnav/a.py\n")  # an editor, meanwhile
    (claude.repo / ".venv/bin/ruff").write_text("#!/bin/bash\n")
    assert claude.stop().returncode == 0
    write(claude.repo, "src/permitnav/a.py", "BROKEN")
    install(claude.repo)
    assert claude.stop().returncode == 2


def test_leaving_the_repository_does_not_avoid_the_gate(claude: Session) -> None:
    write(claude.repo, "src/permitnav/a.py", "BROKEN")
    assert claude.stop(cwd=claude.root).returncode == 2


def test_sessions_do_not_share_their_count(claude: Session) -> None:
    write(claude.repo, "src/permitnav/a.py", "BROKEN")
    claude.stop(session="../one")
    assert "attempt 1 of 2" in claude.stop(session="two").stderr


def test_every_web_file_the_python_tests_read_runs_them() -> None:
    read = set()
    for path in (ROOT / "tests").glob("test_*.py"):
        if path != Path(__file__):
            found = re.findall(
                r'"web"((?: / "[^"]+")+)\)\.read_(?:text|bytes)', path.read_text("utf-8")
            )
            read |= {"web/" + "/".join(re.findall(r'"([^"]+)"', parts)) for parts in found}
    [route] = re.findall(r"^ *(web/\S.*)\) web=1 core=1", GATE.read_text("utf-8"), re.M)
    assert read == set(route.split(" | "))


def test_the_settings_run_this_gate() -> None:
    settings = json.loads((ROOT / ".claude/settings.json").read_text())
    [entry] = settings["hooks"]["Stop"]
    [hook] = entry["hooks"]
    assert hook["command"] == '"$CLAUDE_PROJECT_DIR"/.claude/hooks/test-gate.sh'
    assert os.access(GATE, os.X_OK)
