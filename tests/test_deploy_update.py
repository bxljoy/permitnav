"""deploy/update.sh, the script that deploys every merge, run as it is: a real git repository,
and stand-ins for Docker, GitHub, the log and the site. Nothing outside the test is touched."""

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy/update.sh"

# Every stand-in writes down its call. What "works" depends on the commit checked out, as a
# list of broken things in files: api-broken and web-broken hold commits, or "always".
STAND_INS = {
    "docker": """
case "$*" in
  pull*) exit 0 ;;
  *State.Health*)
    if [ -s "$T/starting" ]; then sed -i.old 1d "$T/starting"; echo starting
    elif broken api; then echo unhealthy; else echo healthy; fi ;;
  *RepoDigests*) last=${!#}; echo "images@sha256:${last##*sha-}" ;;
  *"config --format json"*)
    if broken config; then exit 1; fi
    echo '{"services": {"caddy": {"environment": {"DOMAIN": "'"$(cat "$T/domain")"'"}}}}' ;;
  *"up -d"*) if broken up; then exit 1; fi ;;
esac""",
    "curl": """
case "$*" in
  *api.github.com*) cat "$T/checks.json" ;;
  *https://site.test/health*)
    case "$*" in *"--resolve site.test:443:127.0.0.1"*) ;; *) exit 9 ;; esac
    if broken web; then printf '\\n000 0.000000'; exit 7; fi
    if broken slow; then printf '\\n000 0.012345'; exit 28; fi
    if broken answer; then cat "$T/answer"; exit; fi
    if broken api; then printf '\\n502 0.012345'; exit; fi
    printf '{"status":"ok"}\\n200 0.012345' ;;
  *) exit 9 ;;
esac""",
    "gcloud": """shift 3; echo "$2 $1" >> "$T/reports" """,
    "flock": "",
    "sleep": "",
}
COMMON = """#!/bin/bash
echo "$(basename "$0") $*" >> "$T/calls"
broken() { grep -qxE "always|$(git -C "$T/app" rev-parse HEAD)" "$T/$1-broken" 2>/dev/null; }
"""


class Vm:
    def __init__(self, root: Path) -> None:
        self.root, self.app = root, root / "app"
        (root / "bin").mkdir()
        (root / "run").mkdir()
        for name, body in STAND_INS.items():
            (root / "bin" / name).write_text(COMMON + body + "\n")
            (root / "bin" / name).chmod(0o755)
        self.source = root / "source"
        self.git("init", "-q", "-b", "main", str(self.source), where=root)
        (self.source / "deploy").mkdir()
        self.old = self.commit("deploy/Caddyfile", "old")
        self.git("clone", "-q", str(self.source), str(self.app), where=root)
        (self.app / ".env").write_text(f"A=1\nPERMITNAV_IMAGE=images@sha256:{self.old}\n")
        (root / "domain").write_text("site.test")
        (self.app / ".git/info/exclude").write_text(".env\n")
        text = SCRIPT.read_text()
        for path, here in (
            ("/opt/permitnav\n", f"{self.app}\n"),
            ("/var/lib/permitnav", str(root / "state")),
            ("/run/permitnav", str(root / "run/permitnav")),
        ):
            assert path in text
            text = text.replace(path, here)
        (root / "update.sh").write_text(text)

    def git(self, *args: str, where: Path | None = None) -> str:
        # Inside a git hook, GIT_DIR and the like would point at the developer's own repository
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        who = ["-c", "user.name=t", "-c", "user.email=t@example.test"]
        return subprocess.run(
            ["git", *who, *args],
            cwd=where or self.source,
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, name: str, text: str) -> str:
        (self.source / name).parent.mkdir(exist_ok=True)
        (self.source / name).write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", name)
        names = (
            "Secret scan",
            "Lint, types and tests",
            "Retrieval eval (no models)",
            "Build image",
        )
        done = {
            "status": "completed",
            "conclusion": "success",
            "completed_at": "2026-01-01T00:00:00Z",
        }
        (self.root / "checks.json").write_text(
            json.dumps({"check_runs": [{"name": n, "started_at": "1", **done} for n in names]})
        )
        return self.git("rev-parse", "HEAD")

    def broken(self, what: str, *commits: str) -> None:
        (self.root / f"{what}-broken").write_text("\n".join(commits) + "\n")

    def update(self) -> tuple[int, str]:
        """The exit status, and what was reported in this run."""
        (self.root / "reports").write_text("")
        done = subprocess.run(
            ["bash", str(self.root / "update.sh")],
            env={"PATH": f"{self.root / 'bin'}:{os.environ['PATH']}", "T": str(self.root)},
            capture_output=True,
            text=True,
            timeout=60,
        )
        return done.returncode, (self.root / "reports").read_text().strip()

    @property
    def runs(self) -> tuple[str, str]:
        image = next(x for x in (self.app / ".env").read_text().split() if "PERMITNAV_IMAGE" in x)
        return self.git("rev-parse", "HEAD", where=self.app), image.split(":")[-1]


@pytest.fixture
def vm(tmp_path: Path) -> Vm:
    return Vm(tmp_path)


def test_a_version_that_works_is_deployed_once(vm: Vm) -> None:
    new = vm.commit("code", "new")
    assert vm.update() == (0, f"--severity=INFO deployed {new[:7]} (was {vm.old[:7]})")
    assert vm.runs == (new, new)
    # What the new version leaves unused is cleared: old images, a new VM's build cache.
    calls = (vm.root / "calls").read_text()
    assert "docker image prune -af" in calls and "docker builder prune -af" in calls
    assert vm.update() == (0, "")


@pytest.mark.parametrize(
    ("what", "why"),
    [
        ("api", "the API is not healthy"),
        ("web", "the site does not answer over HTTPS"),
        ("up", "the containers did not start"),
    ],
)
def test_a_version_that_does_not_work_is_rolled_back_and_not_tried_again(
    vm: Vm, what: str, why: str
) -> None:
    new = vm.commit("deploy/Caddyfile", "new")
    vm.broken(what, new)
    status, said = vm.update()
    assert status == 1
    assert said == (
        f"--severity=ERROR deploy of {new[:7]} failed ({why}); rolled back to {vm.old[:7]}"
    )
    assert vm.runs == (vm.old, vm.old)
    assert (vm.app / "deploy/Caddyfile").read_text() == "old"
    assert vm.update() == (0, "")  # until main moves on
    newer = vm.commit("deploy/Caddyfile", "repaired")
    assert vm.update()[0] == 0 and vm.runs == (newer, newer)


def test_a_rollback_that_does_not_help_is_said(vm: Vm) -> None:
    new = vm.commit("code", "new")
    # The old version worked before, and does not come back
    calls = vm.root / "bin/docker"
    calls.write_text(
        calls.read_text() + 'case "$*" in *"up -d"*) echo always > "$T/web-broken";; esac\n'
    )
    status, said = vm.update()
    assert status == 1 and "--severity=ERROR" in said
    assert f"the rollback to {vm.old[:7]} is not healthy either" in said and new[:7] in said


def test_a_site_that_was_away_before_does_not_hold_up_a_version(vm: Vm) -> None:
    """An expired certificate, say: the next version may be its repair, and rolling back
    would not help."""
    vm.broken("web", "always")
    new = vm.commit("code", "new")
    status, said = vm.update()
    assert status == 0 and vm.runs == (new, new)
    assert said.startswith(f"--severity=ERROR deployed {new[:7]}")
    assert "does not answer over HTTPS, as before" in said
    vm.broken("web", new)
    repaired = vm.commit("code", "repaired")
    assert vm.update() == (0, f"--severity=INFO deployed {repaired[:7]} (was {new[:7]})")


def test_nothing_is_rolled_back_over_a_migrated_database(vm: Vm) -> None:
    (vm.app / "deploy/backup.sh").write_text('#!/bin/sh\necho backup >> "$T/calls"\n')
    (vm.app / "deploy/backup.sh").chmod(0o755)
    new = vm.commit("migrations/1.sql", "select 1")
    vm.broken("web", new)
    status, said = vm.update()
    assert status == 1 and "NOT rolled back" in said and "does not answer over HTTPS" in said
    assert vm.runs == (new, new)
    # The deploy follows the backup at once: what is written in between would be lost
    calls = (vm.root / "calls").read_text().splitlines()
    between = calls[
        calls.index("backup") + 1 : next(i for i, c in enumerate(calls) if "up -d" in c)
    ]
    assert not [c for c in between if c.startswith(("curl", "sleep"))]


def test_one_good_answer_between_failures_is_not_enough(vm: Vm) -> None:
    """A web server that starts again and again answers now and then."""
    new = vm.commit("code", "new")
    curl = vm.root / "bin/curl"
    flaky = f"""
if [[ $* == *site.test* && $(git -C "$T/app" rev-parse HEAD) == {new} ]]; then
  n=$(cat "$T/n" 2>/dev/null || echo 0); echo $((n + 1)) > "$T/n"; [ $((n % 2)) = 0 ] || exit 7
fi
"""
    curl.write_text(curl.read_text().replace(COMMON, COMMON + flaky))
    assert vm.update()[0] == 1 and vm.runs == (vm.old, vm.old)


@pytest.mark.parametrize("conclusion", ["failure", None])
def test_a_version_whose_checks_have_not_passed_is_left(vm: Vm, conclusion: str | None) -> None:
    vm.commit("code", "new")
    checks = json.loads((vm.root / "checks.json").read_text())
    checks["check_runs"][0] |= {"conclusion": conclusion} if conclusion else {"status": "queued"}
    (vm.root / "checks.json").write_text(json.dumps(checks))
    assert vm.update()[0] == 0 and vm.runs == (vm.old, vm.old)


def test_an_api_that_is_starting_does_not_excuse_a_broken_web_server(vm: Vm) -> None:
    """After a restart of the VM, say: the API is waited for, and then the site is there."""
    new = vm.commit("deploy/Caddyfile", "new")
    (vm.root / "starting").write_text("\n" * 5)
    vm.broken("web", new)
    status, said = vm.update()
    assert status == 1 and "does not answer over HTTPS); rolled back" in said
    assert vm.runs == (vm.old, vm.old)


def test_a_database_that_is_away_does_not_excuse_a_broken_web_server(vm: Vm) -> None:
    new = vm.commit("deploy/Caddyfile", "new")
    vm.broken("answer", vm.old)
    (vm.root / "answer").write_text('{"detail":"database unavailable"}\n503 0.012345')
    vm.broken("web", new)
    status, said = vm.update()
    assert status == 1 and f"deploy of {new[:7]} failed (the site does not answer" in said
    assert vm.runs == (vm.old, vm.old)


def test_a_repaired_api_is_kept_when_the_web_server_is_broken_too(vm: Vm) -> None:
    vm.broken("api", vm.old)
    vm.broken("answer", "always")
    (vm.root / "answer").write_text("\n502 0.012345")
    new = vm.commit("code", "repaired")
    status, said = vm.update()
    assert status == 0 and "--severity=ERROR" in said and vm.runs == (new, new)


def test_a_web_server_that_kept_crashing_before_does_not_hold_up_a_version(vm: Vm) -> None:
    new = vm.commit("code", "new")
    curl = vm.root / "bin/curl"
    flaky = """
if [[ $* == *site.test* ]]; then
  n=$(cat "$T/n" 2>/dev/null || echo 0); echo $((n + 1)) > "$T/n"; [ $((n % 2)) = 0 ] || exit 7
fi
"""
    curl.write_text(curl.read_text().replace(COMMON, COMMON + flaky))
    status, said = vm.update()
    assert status == 0 and "as before" in said and vm.runs == (new, new)


def test_an_api_that_hangs_does_not_excuse_a_broken_web_server(vm: Vm) -> None:
    new = vm.commit("deploy/Caddyfile", "new")
    vm.broken("slow", vm.old)
    vm.broken("web", new)
    status, said = vm.update()
    assert status == 1 and f"deploy of {new[:7]} failed (the site does not answer" in said
    assert vm.runs == (vm.old, vm.old)


def test_compose_files_that_cannot_be_read_do_not_hold_up_their_repair(vm: Vm) -> None:
    """Left checked out by a deploy that migrated the database, and so was not rolled back."""
    vm.broken("config", vm.old)
    new = vm.commit("deploy/compose.prod.yml", "repaired")
    assert vm.update() == (0, f"--severity=INFO deployed {new[:7]} (was {vm.old[:7]})")


def test_a_version_whose_compose_files_name_things_differently_is_judged_by_the_site(
    vm: Vm,
) -> None:
    new = vm.commit("deploy/compose.prod.yml", "another name for the service")
    vm.broken("config", new)
    assert vm.update() == (0, f"--severity=INFO deployed {new[:7]} (was {vm.old[:7]})")


def test_a_site_name_that_cannot_be_read_is_said(vm: Vm) -> None:
    new = vm.commit("code", "new")
    (vm.root / "domain").write_text("")
    status, said = vm.update()
    assert status == 0 and said.startswith("--severity=ERROR") and "DOMAIN" in said
    assert vm.runs == (new, new)


def test_a_web_server_that_only_gave_errors_before_does_not_hold_up_a_version(vm: Vm) -> None:
    """A wrong upstream in the Caddyfile, say: the API is healthy, every answer is a 502."""
    vm.broken("answer", "always")
    (vm.root / "answer").write_text("\n502 0.012345")
    new = vm.commit("code", "new")
    status, said = vm.update()
    assert status == 0 and "as before" in said and vm.runs == (new, new)


@pytest.mark.parametrize("answer", ["\n200 0.012345", "\n308 0.012345", "<html>\n200 0.012345"])
def test_an_answer_that_is_not_the_apis_is_not_enough(vm: Vm, answer: str) -> None:
    """Caddy gives an empty 200 when nothing in the Caddyfile matches."""
    new = vm.commit("deploy/Caddyfile", "new")
    vm.broken("answer", new)
    (vm.root / "answer").write_text(answer)
    assert vm.update()[0] == 1 and vm.runs == (vm.old, vm.old)
