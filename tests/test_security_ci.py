"""Controlled fixtures for the public CI report; no scanner downloads or real secrets."""

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

REPORT = Path(__file__).resolve().parents[1] / "scripts/ci/security-report.py"


def run_report(mode: str, path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(REPORT), mode, str(path)], capture_output=True, text=True, check=False
    )


def test_a_cvss_finding_is_reported_without_echoing_its_message(tmp_path: Path) -> None:
    report = tmp_path / "locks.json"
    report.write_text(
        json.dumps(
            {
                "Results": [
                    {
                        "Target": "uv.lock",
                        "Type": "uv",
                        "Packages": [{"Name": "test-fixture", "Dev": True}],
                        "Vulnerabilities": [
                            {
                                "Severity": "CRITICAL",
                                "VulnerabilityID": "CVE-2000-0000",
                                "PkgName": "test-fixture",
                                "InstalledVersion": "1.0",
                                "Description": "description is not safe to print",
                            }
                        ],
                    },
                    {
                        "Target": "web/package-lock.json",
                        "Type": "npm",
                        "Packages": [{"Name": "test-fixture"}],
                    },
                ]
            }
        )
    )
    result = run_report("locks", report)
    assert result.returncode == 0
    assert "CRITICAL" in result.stdout and "CVE-2000-0000" in result.stdout
    assert "not safe to print" not in result.stdout + result.stderr


def test_an_unscanned_lockfile_is_an_error_not_zero_findings(tmp_path: Path) -> None:
    report = tmp_path / "locks.json"
    report.write_text(json.dumps({"Results": []}))
    result = run_report("locks", report)
    assert result.returncode != 0
    assert "Security scanner error" in result.stderr


@pytest.mark.parametrize(
    "check",
    [{}, {"Status": None}, {"Status": "SKIP"}, {"Status": ""}, {"Status": 0}, {"Status": []}, None],
    ids=["missing", "null", "unknown", "empty", "numeric", "array", "not-an-object"],
)
def test_an_invalid_status_anywhere_in_the_iac_report_fails(tmp_path: Path, check: object) -> None:
    report = tmp_path / "iac.json"
    report.write_text(
        json.dumps(
            {
                "Results": [
                    {
                        "Target": "Dockerfile",
                        "Type": "dockerfile",
                        "Misconfigurations": [{"Status": "PASS"}],
                    },
                    {
                        "Target": "infra",
                        "Type": "terraform",
                        "Misconfigurations": [{"Status": "PASS"}],
                    },
                    {"Target": "infra/main.tf", "Type": "terraform", "Misconfigurations": [check]},
                ]
            }
        )
    )
    result = run_report("iac", report)
    assert result.returncode == 1
    assert "missing or invalid IaC check status" in result.stderr
    assert result.stdout == ""


def test_iac_failures_and_exceptions_remain_report_only(tmp_path: Path) -> None:
    report = tmp_path / "iac.json"
    report.write_text(
        json.dumps(
            {
                "Results": [
                    {
                        "Target": "Dockerfile",
                        "Type": "dockerfile",
                        "Misconfigurations": [{"Status": "PASS"}],
                    },
                    {
                        "Target": "infra",
                        "Type": "terraform",
                        "Misconfigurations": [
                            {"Status": "FAIL", "ID": "FIXTURE-1", "Severity": "HIGH"},
                            {"Status": "EXCEPTION", "ID": "FIXTURE-2", "Severity": "LOW"},
                        ],
                    },
                ]
            }
        )
    )
    result = run_report("iac", report)
    assert result.returncode == 0
    assert "3 check results" in result.stdout
    assert "`FAIL` `HIGH` `FIXTURE-1`" in result.stdout
    assert "`EXCEPTION` `LOW` `FIXTURE-2`" in result.stdout


def test_database_checks_freshness_and_fingerprints_the_bytes(tmp_path: Path) -> None:
    metadata = tmp_path / "metadata.json"
    binary = tmp_path / "trivy.db"
    now = datetime.now(UTC)
    metadata.write_text(json.dumps({"Version": 2, "UpdatedAt": now.isoformat()}))
    binary.write_bytes(b"first synthetic snapshot")
    first = run_report("database", tmp_path)
    assert first.returncode == 0
    binary.write_bytes(b"a different synthetic snapshot")
    second = run_report("database", tmp_path)
    assert second.returncode == 0 and second.stdout != first.stdout
    metadata.write_text(
        json.dumps({"Version": 2, "UpdatedAt": (now - timedelta(days=2)).isoformat()})
    )
    stale = run_report("database", tmp_path)
    assert stale.returncode != 0 and "freshness" in stale.stderr


def test_a_new_api_host_port_is_report_only(tmp_path: Path) -> None:
    report = tmp_path / "compose.json"
    report.write_text(
        json.dumps(
            {
                "services": {
                    "api": {"ports": [{"published": "8000", "target": 8000}]},
                    "db": {},
                    "caddy": {
                        "ports": [
                            {"published": "80", "target": 80},
                            {"published": "443", "target": 443},
                        ]
                    },
                }
            }
        )
    )
    result = run_report("compose", report)
    assert result.returncode == 0
    assert "1 findings" in result.stdout and "`COMPOSE-PORTS` `api`" in result.stdout
