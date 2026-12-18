#!/usr/bin/env python3
"""Validate scan outputs and print only allowlisted metadata to the public job summary."""

import hashlib
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path


class ScanError(Exception):
    """An incomplete or unexpected scan, as distinct from a security finding."""


def label(value):
    # Never print messages, URLs, source snippets, match values, or arbitrary scanner fields.
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._@/+!:%-]{1,160}", value):
        return value
    return "(not shown)"


def database(path):
    metadata = json.loads((path / "metadata.json").read_text())
    updated = datetime.fromisoformat(metadata["UpdatedAt"])
    age = datetime.now(UTC) - updated
    if metadata["Version"] != 2 or not -timedelta(minutes=5) <= age <= timedelta(hours=24):
        raise ScanError("Trivy database schema or freshness is outside policy.")
    with (path / "trivy.db").open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    print(updated.isoformat(timespec="seconds"), digest)


def locks(payload):
    results = {(r["Target"], r["Type"]): r for r in payload["Results"]}
    print("### Trivy lockfile findings (report only)")
    for key in [("uv.lock", "uv"), ("web/package-lock.json", "npm")]:
        result = results.get(key)
        if not result or not result.get("Packages"):
            raise ScanError(f"Trivy did not inventory {key[0]}.")
        packages = result["Packages"]
        vulnerabilities = result.get("Vulnerabilities") or []
        print(
            f"\n- `{key[0]}`: {len(packages)} package records, "
            f"{sum(p.get('Dev') is True for p in packages)} marked dev, "
            f"{len(vulnerabilities)} findings."
        )
        for item in vulnerabilities:
            severity, advisory, package, installed, fixed = (
                label(item.get(field))
                for field in (
                    "Severity",
                    "VulnerabilityID",
                    "PkgName",
                    "InstalledVersion",
                    "FixedVersion",
                )
            )
            print(f"  - `{severity}` `{advisory}` `{package}@{installed}` (fix: `{fixed}`)")
    print()


def iac(payload):
    results = payload["Results"]
    for target, kind in [("Dockerfile", "dockerfile"), ("infra", "terraform")]:
        if not any(
            r["Target"] == target and r["Type"] == kind and r.get("Misconfigurations")
            for r in results
        ):
            raise ScanError(f"Trivy did not evaluate {target}.")
    checked = 0
    findings = []
    for result in results:
        checks = result.get("Misconfigurations", [])
        if not isinstance(checks, list):
            raise ScanError("Trivy returned a malformed IaC check list.")
        for item in checks:
            # Trivy v0.77.0 pkg/types/misconfiguration.go defines these three statuses.
            if not isinstance(item, dict) or item.get("Status") not in (
                "PASS",
                "FAIL",
                "EXCEPTION",
            ):
                raise ScanError("Trivy returned a missing or invalid IaC check status.")
            checked += 1
            if item["Status"] != "PASS":
                source = label(result["Target"])
                line = item.get("CauseMetadata", {}).get("StartLine", 0)
                line = line if type(line) is int else 0
                status, severity, rule = (label(item[k]) for k in ("Status", "Severity", "ID"))
                findings.append(f"- `{status}` `{severity}` `{rule}` `{source}:{line}`")
    print(f"### Trivy Dockerfile/Terraform (report only)\n\n{checked} check results.")
    if findings:
        print("\n".join(findings))
    else:
        print("\nNo failed checks or exceptions reported.")
    print()


def compose(payload):
    services = payload["services"]
    if not {"api", "db", "caddy"} <= services.keys():
        raise ScanError("Rendered production Compose is missing expected services.")
    findings = set()
    for name, service in services.items():
        safe_name = label(name)
        if name != "caddy" and service.get("ports"):
            findings.add(("COMPOSE-PORTS", safe_name))
        if (
            service.get("privileged")
            or service.get("cap_add")
            or service.get("devices")
            or any(service.get(key) == "host" for key in ("network_mode", "pid", "ipc"))
        ):
            findings.add(("COMPOSE-PRIVILEGES", safe_name))
        for mount in service.get("volumes", []):
            if mount.get("type") != "bind":
                continue
            if not (
                name == "caddy"
                and Path(mount["source"]).resolve() == Path("deploy/Caddyfile").resolve()
                and mount.get("target") == "/etc/caddy/Caddyfile"
                and mount.get("read_only")
            ):
                findings.add(("COMPOSE-BIND", safe_name))
    ports = services["caddy"].get("ports", [])
    if len(ports) != 2 or {
        (str(port.get("published")), str(port.get("target")), port.get("protocol", "tcp"))
        for port in ports
    } != {("80", "80", "tcp"), ("443", "443", "tcp")}:
        findings.add(("COMPOSE-PORTS", "caddy"))
    print(f"### Production Compose assertions (report only)\n\n{len(findings)} findings.")
    for rule, name in sorted(findings):
        print(f"- `{rule}` `{name}`")
    print()


def codeql(path):
    print("### Full CodeQL scan (report only)")
    for language in ("actions", "javascript", "python"):
        sarif = json.loads((path / f"{language}.sarif").read_text())
        runs = sarif["runs"]
        if not runs or not all(isinstance(run.get("results"), list) for run in runs):
            raise ScanError(f"CodeQL did not return results for {language}.")
        results = [item for run in runs for item in run["results"]]
        print(f"\n- `{language}`: {len(results)} findings.")
        for item in results:
            locations = item.get("locations", [])
            primary = locations[0].get("physicalLocation", {}) if locations else {}
            source = label(primary.get("artifactLocation", {}).get("uri"))
            line = primary.get("region", {}).get("startLine", 0)
            line = line if type(line) is int else 0
            print(f"  - `{label(item.get('ruleId'))}` `{source}:{line}`")
    print()


def main():
    mode, raw_path = sys.argv[1:]
    path = Path(raw_path)
    try:
        if mode == "database":
            database(path)
        elif mode == "codeql":
            codeql(path)
        else:
            {"locks": locks, "iac": iac, "compose": compose}[mode](json.loads(path.read_text()))
    except ScanError as error:
        print(f"::error title=Security scanner error::{error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        print(
            "::error title=Security scanner error::Missing or malformed scan output.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
