"""One database image everywhere, by digest, and the daily look for newer versions. Nothing is
downloaded."""

import copy
import hashlib
import http.client
import importlib.util
import json
import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
DIGEST = "sha256:" + "a" * 64
REFERENCE = f"pgvector/pgvector@{DIGEST}"


def script(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(
        name.replace("-", "_"), ROOT / f"scripts/ci/{name}.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


versions, reporter = script("check-database-versions"), script("security-report")


def test_ci_and_production_run_one_image_named_by_digest() -> None:
    """Also any other place that comes to name a PostgreSQL image."""
    named = {}
    for path in [ROOT / "docker-compose.yml", *ROOT.glob("deploy/*.yml")] + sorted(
        ROOT.glob(".github/workflows/*.yml")
    ):
        images = re.findall(r"^\s*image:\s*(\S*(?:pgvector|postgres)\S*)", path.read_text(), re.M)
        if images:
            named[path.name] = images
    assert named.keys() == {"docker-compose.yml", "ci.yml"}  # production takes the first
    assert (len(named["docker-compose.yml"]), len(named["ci.yml"])) == (1, 3)
    (ours,) = {image for images in named.values() for image in images}
    assert re.fullmatch(r"pgvector/pgvector@sha256:[0-9a-f]{64}", ours)


def scan() -> dict[str, Any]:
    return {
        "SchemaVersion": 2,
        "ArtifactType": "container_image",
        "Metadata": {
            "OS": {"Family": "debian", "Name": "12.15"},
            "RepoDigests": [REFERENCE],
            "ImageConfig": {
                "os": "linux",
                "architecture": "amd64",
                "history": [
                    {"created_by": "ADD https://github.com/pgvector/pgvector.git#v0.8.7 /tmp/x #"},
                    {"created": "2026-11-12"},
                ],
            },
        },
        "Results": [
            {
                "Class": "os-pkgs",
                "Type": "debian",
                "Packages": [
                    {"Name": "libc6", "Version": "2.36"},
                    {"Name": "postgresql-17", "Version": "17.12"},
                    {"Name": "postgresql-client-17", "Version": "17.12"},
                ],
            },
            {"Class": "lang-pkgs", "Type": "gobinary", "Target": "usr/local/bin/gosu"},
        ],
    }


INDEX = b'{"manifests": []}'
CHANGES = """## 1.0.1 (unreleased)

- Fixed CVE-2000-9999

## 0.8.7 (2026-10-01)

- Fixed CVE-2000-0001
"""


TAG = versions.MANIFEST.format("pgvector/pgvector", "0.8.7-pg17-bookworm")


class Web:
    def __init__(self, minor: str = "12", changes: str = CHANGES, index: bytes = INDEX) -> None:
        self.postgres = json.dumps(
            [
                {"major": "18", "latestMinor": "7", "eolDate": "2030-11-14"},
                {"major": "17", "latestMinor": minor, "eolDate": "2029-11-08"},
            ]
        ).encode()
        self.changes, self.index = changes.encode(), index
        self.away = ""
        self.error: Exception = OSError("down")
        self.asked: list[str] = []

    def __call__(self, url: str, headers: dict[str, str]) -> bytes:
        self.asked.append(url)
        if url == self.away:
            raise self.error
        if url == versions.POSTGRES:
            return self.postgres
        if url == versions.PGVECTOR:
            return self.changes
        if url == versions.TOKEN.format("pgvector/pgvector"):
            return b'{"token": "t"}'
        assert url == TAG
        return self.index


def check(web: Web, payload: Any = None, day: date = date(2026, 12, 19)) -> None:
    same = f"pgvector/pgvector@sha256:{hashlib.sha256(INDEX).hexdigest()}"
    versions.check(payload or scan(), same, web, day, wait=0)


def test_nothing_newer_is_said_without_a_warning(capsys: pytest.CaptureFixture[str]) -> None:
    web = Web()
    check(web)
    out, err = capsys.readouterr()
    assert "17.12 is the latest 17 release" in out and "pgvector 0.8.7 is the latest" in out
    assert "no newer build" in out and "Do not wait" not in out and err == ""
    assert web.asked[-1] == TAG


def released(version: str) -> Web:
    return Web(changes=f"## {version} (2027-01-01)\n\n- Fixed x\n\n" + CHANGES)


@pytest.mark.parametrize(
    ("web", "said"),
    [
        (Web(minor="13"), "PostgreSQL 17.13 is out"),
        (released("1.0.1"), "pgvector 1.0.1 is out"),
        (released("1.10.0"), "pgvector 1.10.0 is out"),
        (  # our own line, after 1.0.0 was read
            Web(
                changes="## 0.8.8 (2027-01-05)\n\n- x\n\n## 1.0.0 (2026-12-08)\n\n- x\n\n" + CHANGES
            ),
            "pgvector 0.8.8 is out",
        ),
        (Web(index=b'{"manifests": [1]}'), "a newer build"),
    ],
)
def test_something_newer_is_warned_about(
    web: Web, said: str, capsys: pytest.CaptureFixture[str]
) -> None:
    check(web)
    warnings = capsys.readouterr().err.splitlines()
    assert len(warnings) == 1 and warnings[0].startswith("::warning") and said in warnings[0]


def test_a_pgvector_somebody_has_read_does_not_warn_every_day(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert versions.pgvector("0.8.7", released("1.9.0").changes, read={"1.9.0"})
    out, err = capsys.readouterr()
    assert "released since: 1.9.0." in out and "have been read" in out and err == ""


def test_an_older_pgvector_is_not_waited_for(capsys: pytest.CaptureFixture[str]) -> None:
    check(released("1.0.1"))
    assert "Do not wait for one" in capsys.readouterr().out


def test_the_end_of_support_is_warned_about(capsys: pytest.CaptureFixture[str]) -> None:
    check(Web(), day=date(2029, 11, 9))
    assert "PostgreSQL 17 is no longer supported" in capsys.readouterr().err


@pytest.mark.parametrize(
    "away", [versions.POSTGRES, versions.PGVECTOR, versions.TOKEN.format("pgvector/pgvector"), TAG]
)
@pytest.mark.parametrize("error", [OSError("down"), http.client.IncompleteRead(b"")])
def test_not_being_able_to_tell_fails_and_the_rest_is_still_said(
    away: str, error: Exception, capsys: pytest.CaptureFixture[str]
) -> None:
    web = Web()
    web.away, web.error = away, error
    with pytest.raises(versions.CheckError, match="Could not ask"):
        check(web)
    assert web.asked.count(away) == 3
    assert capsys.readouterr().out.count("\n- ") == 2


@pytest.mark.parametrize(
    "web",
    [
        Web(minor="11"),
        Web(minor="x"),
        Web(changes="<html>"),
        Web(changes="## 0.8.8 - 2027-01-01\n\n- x\n\n" + CHANGES),
        Web(index=b"<html>"),
        Web(index=b"{}"),
    ],
)
def test_an_answer_that_makes_no_sense_fails(web: Web) -> None:
    with pytest.raises(versions.CheckError):
        check(web)


@pytest.mark.parametrize("spoil", ["postgres", "pgvector", "debian"])
def test_an_image_that_does_not_say_what_is_in_it_fails(spoil: str) -> None:
    payload = copy.deepcopy(scan())
    if spoil == "postgres":
        payload["Results"][0]["Packages"].pop(1)
    elif spoil == "pgvector":
        payload["Metadata"]["ImageConfig"]["history"] = []
    else:
        payload["Metadata"]["OS"]["Name"] = "14.0"
    with pytest.raises(versions.CheckError):
        check(Web(), payload)


def test_the_scan_report_is_of_a_database_image(capsys: pytest.CaptureFixture[str]) -> None:
    reporter.image(scan(), DIGEST, "database", today=date(2028, 6, 30))
    out, err = capsys.readouterr()
    assert "Debian 12.15" in out and "`postgresql-17@17.12`" in out and err == ""
    reporter.image(scan(), DIGEST, "database", today=date(2028, 7, 1))
    assert "::warning title=Unsupported operating system" in capsys.readouterr().err
    for missing in (0, 1):
        payload = scan()
        payload["Results"].pop(missing)
        with pytest.raises(reporter.ScanError):
            reporter.image(payload, DIGEST, "database")
