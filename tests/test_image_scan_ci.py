"""The scan of the published image: which image is scanned, and what the public report says.
Made-up registry answers and scanner output; nothing is downloaded."""

import copy
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
import urllib.error
from datetime import UTC, date, datetime, timedelta
from email.message import Message
from pathlib import Path
from typing import Any

import pytest

CI = Path(__file__).resolve().parents[1] / "scripts/ci"


def script(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), CI / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


reporter, resolver = script("security-report"), script("resolve-image")

DIGEST = "sha256:" + "a" * 64
COMMIT, OLDER = "c" * 40, "d" * 40


def finding(cve: str, severity: str, name: str, fixed: str | None = None, **more: Any) -> dict:
    found = {
        "VulnerabilityID": cve,
        "Severity": severity,
        "PkgName": name,
        "InstalledVersion": "1.0~deb13u1",
        "Title": "SECRET-TITLE how to exploit it",
        "Description": "SECRET-DESCRIPTION",
        "PrimaryURL": "https://example.org/SECRET-URL",
        **more,
    }
    return {**found, "FixedVersion": fixed} if fixed else found


def scan(os_findings: list | None = None, python_findings: list | None = None) -> dict[str, Any]:
    return {
        "SchemaVersion": 2,
        "ArtifactType": "container_image",
        "Metadata": {
            "OS": {"Family": "debian", "Name": "13.8"},
            "RepoDigests": [f"ghcr.io/bxljoy/permitnav-api@{DIGEST}"],
            "ImageConfig": {"os": "linux", "architecture": "amd64"},
        },
        "Results": [
            {
                "Class": "os-pkgs",
                "Type": "debian",
                "Packages": [{"Name": "libc6", "Version": "1.0~deb13u1"}],
                "Vulnerabilities": os_findings or [],
            },
            {
                "Class": "lang-pkgs",
                "Type": "python-pkg",
                "Packages": [
                    {
                        "Name": name,
                        "Version": "1",
                        "FilePath": f"app/.venv/lib/python3.12/site-packages/{name}/METADATA",
                    }
                    for name in ("permitnav", "fastapi", "psycopg", "torch")
                ],
                "Vulnerabilities": python_findings or [],
            },
        ],
    }


def report(tmp_path: Path, payload: object) -> subprocess.CompletedProcess[str]:
    path = tmp_path / "image.json"
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload))
    return subprocess.run(
        [sys.executable, str(CI / "security-report.py"), "image", str(path), DIGEST],
        capture_output=True,
        text=True,
        check=False,
    )


def test_findings_are_counted_three_ways_and_stay_report_only(tmp_path: Path) -> None:
    """One CVE in two packages, one of them installed twice: one CVE, two packages, three
    findings."""
    shared = [finding("CVE-2000-0001", "HIGH", name, "2.0~deb13u2") for name in ("libc6", "libc6")]
    shared.append(finding("CVE-2000-0001", "HIGH", "libc-bin", "2.0~deb13u2"))
    result = report(tmp_path, scan(shared))
    assert result.returncode == 0
    assert "| High | 1 | 2 | 3 | 1 |" in result.stdout
    assert "| Critical | 0 | 0 | 0 | 0 |" in result.stdout
    assert result.stdout.count("CVE-2000-0001") == 1  # grouped, not a line for each
    assert "`libc-bin@1.0~deb13u1`" in result.stdout and "2.0~deb13u2" in result.stdout
    assert result.stderr.count("::warning") == 1
    assert "0 Critical and 1 fixable High" in result.stderr


def test_every_critical_is_listed_and_only_the_fixable_high(tmp_path: Path) -> None:
    result = report(
        tmp_path,
        scan(
            [
                finding("CVE-2000-0002", "CRITICAL", "zlib1g"),
                finding("CVE-2000-0003", "HIGH", "perl-base"),
                finding("CVE-2000-0004", "LOW", "tar", "2"),
            ],
            [finding("CVE-2000-0005", "HIGH", "pip", "25.3, 26.0")],
        ),
    )
    assert result.returncode == 0
    assert "CVE-2000-0002" in result.stdout and "no fix yet" in result.stdout
    assert "CVE-2000-0005" in result.stdout and "`25.3`, `26.0`" in result.stdout
    assert "CVE-2000-0003" not in result.stdout and "CVE-2000-0004" not in result.stdout
    assert "| High | 2 | 2 | 2 | 1 |" in result.stdout  # ... but counted
    assert "1 Critical and 1 fixable High" in result.stderr


def test_nothing_the_scanner_wrote_in_prose_reaches_the_log(tmp_path: Path) -> None:
    hostile = finding("CVE-1`\n::error::x", "CRITICAL", "a`b](http://x)", "<img src=x>")
    result = report(tmp_path, scan([finding("CVE-2000-0001", "CRITICAL", "libc6"), hostile]))
    assert "SECRET" not in result.stdout + result.stderr
    assert "::error::x" not in result.stdout + result.stderr
    assert "http://x" not in result.stdout and "<img" not in result.stdout
    assert "(not shown)" in result.stdout


def test_no_findings_says_so_without_a_warning(tmp_path: Path) -> None:
    result = report(tmp_path, scan())
    assert result.returncode == 0 and result.stderr == ""
    assert "No Critical findings, and no High ones with a fix." in result.stdout


@pytest.mark.parametrize("severity", ["CRITICAL", "HIGH"])
def test_each_package_keeps_its_own_fix(tmp_path: Path, severity: str) -> None:
    """One CVE, fixed in one package and not in another: an update would not clear it."""
    result = report(
        tmp_path,
        scan(
            [
                finding("CVE-2000-0001", severity, "liba", "2"),
                finding("CVE-2000-0001", severity, "libb"),
                finding("CVE-2000-0001", severity, "libc", "3"),
            ]
        ),
    )
    assert "`liba@1.0~deb13u1` (fix: `2`)" in result.stdout
    assert "`libb@1.0~deb13u1` (no fix yet)" in result.stdout
    assert "`libc@1.0~deb13u1` (fix: `3`)" in result.stdout


@pytest.mark.parametrize(
    ("name", "eosl", "today", "said"),
    [
        ("13.8", False, "2028-08-09", None),  # the last day
        ("13.8", False, "2028-08-10", "Unsupported operating system"),  # Trivy says nothing
        ("13.8", True, "2027-01-01", "Unsupported operating system"),  # ... or it does
        ("14.0", False, "2027-01-01", "Support of the operating system not known"),
        ("trixie/sid", False, "2027-01-01", "Support of the operating system not known"),
    ],
)
def test_a_system_without_known_support_is_said_first_and_warned_about(
    name: str, eosl: bool, today: str, said: str | None, capsys: pytest.CaptureFixture[str]
) -> None:
    payload = scan()
    payload["Metadata"]["OS"] = {
        "Family": "debian",
        "Name": name,
        **({"EOSL": True} if eosl else {}),
    }
    reporter.image(payload, DIGEST, today=date.fromisoformat(today))
    out, err = capsys.readouterr()
    before_the_table = out.split("| Severity")[0]
    if said is None:
        assert "operating system" not in before_the_table and err == ""
    else:
        assert before_the_table.startswith(f"**{said}.**")
        assert f"::warning title={said}" in err  # a finding, not a failure of the scanner


def broken(change: str) -> object:
    p = copy.deepcopy(scan([finding("CVE-2000-0001", "HIGH", "libc6")]))
    system, python = p["Results"]
    match change:
        case "truncated":
            return json.dumps(p)[:-20]
        case "empty":
            return ""
        case "no-results":
            p["Results"] = []
        case "null-results":
            p["Results"] = None
        case "no-system":
            p["Results"] = [python]
        case "system-not-listed":
            system["Packages"] = []
        case "no-python":
            p["Results"] = [system]
        case "app-missing":
            python["Packages"] = python["Packages"][1:]
        case "app-elsewhere":  # only the download cache's copies
            for one in python["Packages"]:
                one["FilePath"] = "root/.cache/uv/archive-v0/x/METADATA"
        case "other-image":
            p["Metadata"]["RepoDigests"] = ["ghcr.io/bxljoy/permitnav-api@sha256:" + "b" * 64]
        case "other-platform":
            p["Metadata"]["ImageConfig"]["architecture"] = "arm64"
        case "no-system-version":
            del p["Metadata"]["OS"]
        case "not-an-image":
            p["ArtifactType"] = "filesystem"
        case "other-schema":
            p["SchemaVersion"] = 3
        case "odd-severity":
            system["Vulnerabilities"][0]["Severity"] = "SEVERE"
        case "no-severity":
            del system["Vulnerabilities"][0]["Severity"]
        case "no-id":
            del system["Vulnerabilities"][0]["VulnerabilityID"]
        case "findings-not-a-list":
            system["Vulnerabilities"] = {"a": 1}
        case "finding-not-an-object":
            system["Vulnerabilities"] = ["x"]
        case _:
            raise AssertionError(change)
    return p


@pytest.mark.parametrize(
    "change",
    [
        "truncated",
        "empty",
        "no-results",
        "null-results",
        "no-system",
        "system-not-listed",
        "no-python",
        "app-missing",
        "app-elsewhere",
        "other-image",
        "other-platform",
        "no-system-version",
        "not-an-image",
        "other-schema",
        "odd-severity",
        "no-severity",
        "no-id",
        "findings-not-a-list",
        "finding-not-an-object",
    ],
)
def test_an_incomplete_or_malformed_scan_fails_and_reports_nothing(
    tmp_path: Path, change: str
) -> None:
    result = report(tmp_path, broken(change))
    assert result.returncode == 1
    assert "::error title=Security scanner error" in result.stderr
    assert result.stdout == ""  # no half report that could be read as a clean one


# --- which image --------------------------------------------------------------------------------


def index(*platforms: tuple[str, str, str]) -> bytes:
    manifests = [
        {"digest": digest, "platform": {"os": system, "architecture": machine}}
        for system, machine, digest in platforms
    ]
    return json.dumps({"schemaVersion": 2, "manifests": manifests}).encode()


GOOD = index(("linux", "amd64", DIGEST), ("unknown", "unknown", "sha256:" + "e" * 64))


class Registry:
    """What a registry answers for each tag: a body, a status, or an error to raise."""

    def __init__(self, **tags: bytes | int | Exception) -> None:
        self.tags, self.asked = tags, []

    def __call__(self, url: str, headers: dict[str, str]) -> bytes:
        if "/token?" in url:
            return b'{"token": "t"}'
        tag = url.rsplit("/", 1)[1]
        self.asked.append(tag)
        answer = self.tags.get(tag.removeprefix("sha-")[0], 404)
        if isinstance(answer, int):
            raise urllib.error.HTTPError(url, answer, "", Message(), None)
        if isinstance(answer, Exception):
            raise answer
        return answer


def test_a_tag_becomes_the_digest_of_the_platform_we_run() -> None:
    found = resolver.resolve("bxljoy/permitnav-api", [COMMIT], Registry(c=GOOD), wait=0)
    assert found == (COMMIT, 0, "sha256:" + hashlib.sha256(GOOD).hexdigest(), DIGEST)


def test_the_latest_published_image_may_be_of_an_older_commit() -> None:
    registry = Registry(d=GOOD)
    commit, behind, _, _ = resolver.resolve("x/y", [COMMIT, OLDER], registry, wait=0)
    assert (commit, behind) == (OLDER, 1)


def test_an_image_that_must_be_there_and_is_not_is_an_error() -> None:
    with pytest.raises(resolver.ScanError, match="No published image"):
        resolver.resolve("x/y", [COMMIT], Registry(d=GOOD), wait=0)


@pytest.mark.parametrize("answer", [401, 403, 429, 500, 503, urllib.error.URLError("down")])
def test_a_registry_that_does_not_answer_is_never_taken_for_a_missing_image(
    answer: int | Exception,
) -> None:
    registry = Registry(c=answer, d=GOOD)
    with pytest.raises(resolver.ScanError, match="registry"):
        resolver.resolve("x/y", [COMMIT, OLDER], registry, wait=0)
    assert f"sha-{OLDER}" not in registry.asked  # an older image is not scanned instead


@pytest.mark.parametrize(
    "body",
    [
        b"not json",
        b"{}",
        index(("linux", "arm64", DIGEST)),
        index(("linux", "amd64", DIGEST), ("linux", "amd64", "sha256:" + "f" * 64)),
        index(("linux", "amd64", "sha256:short")),
        index(("linux", "amd64", DIGEST + "\n--format=x")),
    ],
)
def test_an_index_without_exactly_one_image_for_our_platform_is_an_error(body: bytes) -> None:
    with pytest.raises(resolver.ScanError):
        resolver.resolve("x/y", [COMMIT, OLDER], Registry(c=body, d=GOOD), wait=0)


def test_an_image_published_in_another_form_is_not_taken_for_a_missing_one() -> None:
    """GHCR answers 404 for a tag whose kind is not among those asked for, as for none."""
    plain = b'{"schemaVersion": 2, "config": {}, "layers": []}'
    asked: list[str] = []

    def ghcr(url: str, headers: dict[str, str]) -> bytes:
        if "/token?" in url:
            return b'{"token": "t"}'
        asked.append(headers["Accept"])
        return plain if url.endswith(COMMIT) else GOOD

    with pytest.raises(resolver.ScanError, match="index"):
        resolver.resolve("x/y", [COMMIT, OLDER], ghcr, wait=0)
    for kind in (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ):
        assert kind in asked[0]


def test_a_short_failure_of_the_registry_is_tried_again() -> None:
    answers: list[Any] = [urllib.error.URLError("down"), GOOD]

    def flaky(url: str, headers: dict[str, str]) -> bytes:
        if "/token?" in url:
            return b'{"token": "t"}'
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    assert resolver.resolve("x/y", [COMMIT], flaky, wait=0)[3] == DIGEST


# --- the lock files, now scanned daily too --------------------------------------------------------


def test_the_lock_file_report_warns_about_what_can_be_fixed(tmp_path: Path) -> None:
    def locks(*found: dict) -> subprocess.CompletedProcess[str]:
        path = tmp_path / "locks.json"
        results = [
            {"Target": target, "Type": kind, "Packages": [{"Name": "x"}], "Vulnerabilities": []}
            for target, kind in (("uv.lock", "uv"), ("web/package-lock.json", "npm"))
        ]
        results[0]["Vulnerabilities"] = list(found)
        path.write_text(json.dumps({"Results": results}))
        return subprocess.run(
            [sys.executable, str(CI / "security-report.py"), "locks", str(path)],
            capture_output=True,
            text=True,
            check=False,
        )

    assert locks().stderr == ""
    found = locks(finding("CVE-2000-0001", "HIGH", "a", "2"), finding("CVE-2000-0002", "LOW", "b"))
    assert found.returncode == 0 and "0 Critical and 1 fixable High" in found.stderr


def test_a_database_that_is_old_or_of_another_schema_is_refused(tmp_path: Path) -> None:
    (tmp_path / "trivy.db").write_bytes(b"x")
    for version, age in ((2, 25), (1, 0), (2, -1)):
        updated = datetime.now(UTC) - timedelta(hours=age)
        (tmp_path / "metadata.json").write_text(
            json.dumps({"Version": version, "UpdatedAt": updated.isoformat()})
        )
        result = subprocess.run(
            [sys.executable, str(CI / "security-report.py"), "database", str(tmp_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 1 and result.stdout == "", (version, age)


# --- the temporary Caddy image (deploy/caddy/) ----------------------------------------------------

binary = script("check-caddy-binary")


def caddy_scan() -> dict[str, Any]:
    payload = scan()
    payload["Metadata"]["OS"] = {"Family": "alpine", "Name": "3.24.4"}
    payload["Results"][0]["Type"] = "alpine"
    payload["Results"][1] = {
        "Class": "lang-pkgs",
        "Type": "gobinary",
        "Target": "usr/bin/caddy",
        "Packages": [
            {"Name": "github.com/caddyserver/caddy/v2", "Version": "v2.11.9"},
            {"Name": "golang.org/x/net", "Version": "v0.64.0"},
            {"Name": "stdlib", "Version": "v1.27.5"},
        ],
    }
    return payload


def test_the_caddy_report_names_the_versions_inside(capsys: pytest.CaptureFixture[str]) -> None:
    reporter.image(caddy_scan(), DIGEST, "caddy", today=date(2028, 6, 1))
    out, err = capsys.readouterr()
    assert "Alpine 3.24.4" in out and "`stdlib@v1.27.5`" in out and err == ""
    reporter.image(caddy_scan(), DIGEST, "caddy", today=date(2028, 6, 2))
    assert "::warning title=Unsupported operating system" in capsys.readouterr().err


@pytest.mark.parametrize("spoil", ["other-system", "no-program", "elsewhere", "api-image"])
def test_a_caddy_scan_without_the_program_is_not_one(spoil: str) -> None:
    payload = caddy_scan()
    if spoil == "other-system":
        payload["Metadata"]["OS"]["Family"] = "debian"
    elif spoil == "no-program":
        del payload["Results"][1]
    elif spoil == "elsewhere":
        payload["Results"][1]["Target"] = "usr/bin/other"
    else:
        payload = scan()
    with pytest.raises(reporter.ScanError):
        reporter.image(payload, DIGEST, "caddy")


def go_version(side: int, **other: str) -> str:
    """What `go version -m` prints for the official program (0) or ours (1)."""
    versions = {name: pair[side] for name, pair in binary.CHANGES.items()} | {"example.org/a": "v1"}
    versions |= other
    lines = [f"caddy: {versions.pop('go')}", "\tpath\tcaddy", "\tmod\tcaddy\t(devel)\t"]
    lines += [f"\tdep\t{name}\t{version}\th1:x=" for name, version in versions.items()]
    return "\n".join([*lines, "\tbuild\t-trimpath=true", f"\tbuild\tvcs.time={side}"])


def compare(candidate: str, left: set[str] = frozenset()) -> list[str]:  # type: ignore[assignment]
    official, ours = binary.program(go_version(0)), binary.program(candidate)
    return binary.compare(official, ours, binary.FIXED | {"CVE-1"}, {"CVE-1"} | left)


def test_only_the_explained_differences_pass() -> None:
    assert compare(go_version(1)) == []
    assert compare(go_version(0))  # the official program itself is not ours
    assert "example.org/a" in compare(go_version(1, **{"example.org/a": "v2"}))[0]
    assert "example.org/b" in compare(go_version(1, **{"example.org/b": "v1"}))[0]
    assert "go: " in compare(go_version(1, go="go1.27.4"))[0]
    assert "settings" in compare(go_version(1) + "\n\tbuild\tDefaultGODEBUG=x=1")[0]
    assert "still there" in compare(go_version(1), {"CVE-2026-97044"})[0]


def test_a_comparison_that_would_prove_nothing_fails() -> None:
    both = binary.program(go_version(0)), binary.program(go_version(1))
    assert "nothing is proved" in binary.compare(*both, set(), set())[0]
    for cut in ("", '{"osv": {"id": "GO-1"}}', '{"SBOM": {}}'):
        with pytest.raises(ValueError):
            binary.vulnerabilities(cut)


def test_advisories_are_named_by_their_cve() -> None:
    answer = [
        {"SBOM": {}},
        {"osv": {"id": "GO-1", "aliases": ["GHSA-x", "CVE-2000-0001"]}},
        {"osv": {"id": "GO-2"}},
        {"osv": {"id": "GO-3"}},  # looked at, and not in the program
        {"finding": {"osv": "GO-1"}},
        {"finding": {"osv": "GO-2"}},
    ]
    text = "\n".join(json.dumps(one, indent=1) for one in answer)
    assert binary.vulnerabilities(text) == {"CVE-2000-0001", "GO-2"}


@pytest.mark.parametrize(
    ("latest", "option", "status", "said"),
    [
        ("v2.11.9", "--refuse", 0, "still the latest"),
        ("v2.11.10", "", 0, "Caddy v2.11.10 is out"),
        ("v2.11.10", "--refuse", 1, "Caddy v2.11.10 is out"),
        ("", "", 1, "Could not compare"),
        ("<html>", "", 1, "Could not compare"),
    ],
)
def test_an_official_release_is_noticed(
    tmp_path: Path, latest: str, option: str, status: int, said: str
) -> None:
    (tmp_path / "gh").write_text(
        "#!/bin/sh\n"
        f"""case "$*" in *releases/latest*) printf '%s' '{latest}'; [ -n '{latest}' ];;\n"""
        """*) printf 'require (\\n\\tgolang.org/x/net v0.64.0\\n"""
        """\\tgithub.com/klauspost/compress v1.20.2\\n)\\n';; esac\n"""
    )
    (tmp_path / "gh").chmod(0o755)
    result = subprocess.run(
        ["bash", str(CI / "check-caddy-release.sh"), *filter(None, [option])],
        capture_output=True,
        text=True,
        check=False,
        cwd=CI.parents[1],
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
    )
    assert result.returncode == status
    assert said in result.stdout + result.stderr
    if "is out" in said:
        assert "golang.org/x/net v0.64.0" in result.stdout
        assert "klauspost/compress v1.20.2" in result.stdout
        assert ("::error" if status else "::warning") in result.stderr


def test_only_the_job_on_main_can_publish_the_caddy_image() -> None:
    text = (CI.parents[1] / ".github/workflows/caddy-image.yml").read_text()
    top, *jobs = re.split(r"^  (?=[a-z]+:\n)", text.split("\njobs:\n")[1], flags=re.M)
    assert "pull_request_target" not in text and not top.strip()
    assert "\npermissions:\n  contents: read\n" in text.split("\njobs:\n")[0]
    writers = [job for job in jobs if ": write" in job]
    publish, current = writers
    assert publish.startswith("publish:") and current.startswith("current:")
    assert "github.event_name == 'push' && github.ref == 'refs/heads/main'" in publish
    assert "needs: [publish, verify]" in current  # named "current" only after it has passed
    assert ":current" not in publish
    assert set(re.findall(r"secrets\.(\w+)", text)) == {"GITHUB_TOKEN"}
    build = next(job for job in jobs if job.startswith("build:"))
    assert "secrets." not in build and "ghcr.io" not in build


def test_the_comparison_with_the_official_image(capsys: pytest.CaptureFixture[str]) -> None:
    official, ours = caddy_scan(), caddy_scan()
    fixed = [finding(cve, "HIGH", "libssl3") for cve in sorted(reporter.FIXED_IN_ALPINE)]
    kept = finding("CVE-2000-0001", "HIGH", "a")
    official["Results"][0]["Vulnerabilities"] = [*fixed, kept]
    ours["Results"][0]["Vulnerabilities"] = [kept]
    reporter.compared(official, ours)
    out, err = capsys.readouterr()
    assert "Left: `CVE-2000-0001` (High)" in out and "New: none" in out and err == ""
    ours["Results"][1]["Vulnerabilities"] = [finding("CVE-2000-0002", "LOW", "b")]
    reporter.compared(official, ours)
    out, err = capsys.readouterr()
    assert "New: `CVE-2000-0002` (Low)" in out and "::warning" in err
    with pytest.raises(reporter.ScanError, match="Still in"):
        reporter.compared(official, official)
    with pytest.raises(reporter.ScanError, match="Not found in the official"):
        reporter.compared(ours, ours)


@pytest.mark.parametrize(
    ("line", "asked"),
    [
        ("image: caddy:2.11.9", ":current"),
        ("# image: ghcr.io/bxljoy/permitnav-caddy", ":current"),
        (f"image: ghcr.io/bxljoy/permitnav-caddy@{DIGEST}", f"@{DIGEST}"),
        (f'image: "ghcr.io/bxljoy/permitnav-caddy:sha-1@{DIGEST}"  # why', f"@{DIGEST}"),
        ("image: ghcr.io/bxljoy/permitnav-caddy:sha-1", None),
    ],
)
def test_the_daily_scan_is_of_the_caddy_image_production_names(
    tmp_path: Path, line: str, asked: str | None
) -> None:
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/ci").symlink_to(CI)
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy/compose.prod.yml").write_text(f"services:\n  caddy:\n    {line}\n")
    (tmp_path / "docker").write_text(f'#!/bin/sh\necho "$*" > {tmp_path}/asked; exit 1\n')
    (tmp_path / "docker").chmod(0o755)
    result = subprocess.run(
        ["bash", "scripts/ci/scan-caddy-image.sh", "/no/trivy"],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
        env={"PATH": f"{tmp_path}:/usr/bin:/bin"},
    )
    assert result.returncode == 1 and "::error" in result.stderr
    if asked is None:
        assert "does not name one" in result.stderr and not (tmp_path / "asked").exists()
    else:
        assert (tmp_path / "asked").read_text().strip().endswith(f"permitnav-caddy{asked}")


def test_the_caddy_image_is_checked_again_whenever_a_pull_request_would_check_it() -> None:
    text = (CI.parents[1] / ".github/workflows/caddy-image.yml").read_text()
    pull_request, push = re.findall(r"^    paths: \[(.*)\]$", text, flags=re.M)
    assert pull_request == push
    compared = re.search(r"git diff --quiet .* -- (.*); then", text)
    assert compared
    assert compared[1].replace("'", "").split() == push.replace("/**", "").split(", ")
