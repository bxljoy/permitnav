#!/usr/bin/env python3
"""Validate scan outputs and print only allowlisted metadata to the public job summary."""

import hashlib
import json
import re
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path


class ScanError(Exception):
    """An incomplete or unexpected scan, as distinct from a security finding."""


def label(value):
    # Never print messages, URLs, source snippets, match values, or arbitrary scanner fields.
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._@/+!:%~-]{1,160}", value):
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


def warn(title, message):
    print(f"::warning title={title}::{message}", file=sys.stderr)


def warn_of_serious(found, where):
    """One warning on the run, if there is something to act on: the job itself stays green."""
    critical = {v["VulnerabilityID"] for v in found if v["Severity"] == "CRITICAL"}
    high = {
        v["VulnerabilityID"] for v in found if v["Severity"] == "HIGH" and v.get("FixedVersion")
    }
    if critical or high - critical:
        warn(
            "Known vulnerabilities",
            f"{where}: {len(critical)} Critical and {len(high - critical)} fixable High CVEs."
            " See the job summary.",
        )


def locks(payload):
    results = {(r["Target"], r["Type"]): r for r in payload["Results"]}
    serious = []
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
        serious += vulnerabilities
    print()
    warn_of_serious(serious, "Lock files")


SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN")
# Installed packages the image cannot work without: a scan that does not see them is not one.
INSTALLED = {"permitnav", "fastapi", "psycopg", "torch"}
CADDY = {"github.com/caddyserver/caddy/v2", "golang.org/x/net", "stdlib"}
# The last day of Debian's full support (debian.org/releases). Kept here because the pinned
# Trivy has no real date for 13, and takes a release it does not know for a supported one.
# Alpine's is from alpinelinux.org/releases.
SUPPORTED_UNTIL = {
    "debian 12": date(2028, 6, 30),  # long-term support: the full one ended in July 2026
    "debian 13": date(2028, 8, 9),
    "alpine 3.24": date(2028, 6, 1),
}


def warn_of_support(system, today):
    family, parts = system["Family"], system["Name"].split(".")
    release = f"{family.capitalize()} {label(system['Name'])}"
    until = SUPPORTED_UNTIL.get(f"{family} {'.'.join(parts[: 2 if family == 'alpine' else 1])}")
    if system.get("EOSL") or (until and today > until):
        title = "Unsupported operating system"
        why = f"{release} no longer gets full security support"
    elif until is None:
        title = "Support of the operating system not known"
        why = f"{release} is not in SUPPORTED_UNTIL (scripts/ci/security-report.py)"
    else:
        return
    print(f"**{title}.** {why}: missing findings prove nothing.\n")
    warn(title, f"{why}.")


def python_contents(results):
    python = [p for r in results if r["Type"] == "python-pkg" for p in r.get("Packages") or []]
    ours = {p["Name"] for p in python if p.get("FilePath", "").startswith("app/.venv/")}
    if not ours >= INSTALLED:
        raise ScanError("Trivy did not inventory the application's Python packages.")
    return (
        f"Python: {len(ours)} packages in the application,\n{len(python)} installed copies in all."
    )


def caddy_contents(results):
    modules = {
        p["Name"]: p.get("Version", "")
        for r in results
        if r["Type"] == "gobinary" and r["Target"] == "usr/bin/caddy"
        for p in r.get("Packages") or []
    }
    if not modules.keys() >= CADDY:
        raise ScanError("Trivy did not inventory the Caddy program.")
    main = ", ".join(f"`{label(f'{name}@{modules[name]}')}`" for name in sorted(CADDY))
    return f"Caddy program: {len(modules)} Go modules, with {main}."


def database_contents(results):
    """PostgreSQL comes from its own project's packages, not Debian's."""
    versions = {
        p["Name"]: p.get("Version", "")
        for r in results
        if r["Class"] == "os-pkgs"
        for p in r.get("Packages") or []
    }
    server = [f"{n} {v}" for n, v in versions.items() if re.fullmatch(r"postgresql-\d+", n)]
    gosu = [r for r in results if r["Type"] == "gobinary" and r["Target"] == "usr/local/bin/gosu"]
    if len(server) != 1 or not gosu:
        raise ScanError("Trivy did not inventory the database image.")
    return (
        f"Server: `{label(server[0].replace(' ', '@'))}`. Findings in `stdlib` are in `gosu`,"
        "\nwhich only gives up root rights when the container starts."
    )


# The findings in Alpine's packages that deploy/caddy/Dockerfile updates them for.
FIXED_IN_ALPINE = {f"CVE-2026-{n}" for n in (38754, 107494, 124709, 124747, 140044)}


def compared(official, ours):
    """What our Caddy image has fewer, and more, than the official one."""
    cves = []
    for payload in (official, ours):
        caddy_contents(payload["Results"])  # or it is not a scan of Caddy
        cves.append(
            {
                v["VulnerabilityID"]: v["Severity"].capitalize()
                for r in payload["Results"]
                for v in r.get("Vulnerabilities") or []
            }
        )
    before, after = cves
    if unproved := FIXED_IN_ALPINE - before.keys():
        raise ScanError(f"Not found in the official image: {', '.join(sorted(unproved))}.")
    if left := FIXED_IN_ALPINE & after.keys():
        raise ScanError(f"Still in our Caddy image: {', '.join(sorted(left))}.")
    print("Compared with the official image, by the same database:\n")
    for what, names, where in (
        ("Gone", before.keys() - after.keys(), before),
        ("Left", before.keys() & after.keys(), after),
        ("New", after.keys() - before.keys(), after),
    ):
        listed = ", ".join(f"`{label(n)}` ({label(where[n])})" for n in sorted(names))
        print(f"- {what}: {listed or 'none'}")
    if after.keys() - before.keys():
        warn("Caddy image", "Our image has findings that the official one does not have.")


def image(payload, digest, kind="api", today=None):
    metadata = payload["Metadata"]
    config = metadata["ImageConfig"]
    if payload["SchemaVersion"] != 2 or payload["ArtifactType"] != "container_image":
        raise ScanError("Trivy did not return an image report of the expected schema.")
    if not any(name.endswith("@" + digest) for name in metadata["RepoDigests"]):
        raise ScanError("Trivy scanned another image than the one asked for.")
    if (config["os"], config["architecture"]) != ("linux", "amd64"):
        raise ScanError("Trivy scanned another platform than linux/amd64.")
    results = payload["Results"] or []
    system = [p for r in results if r["Class"] == "os-pkgs" for p in r.get("Packages") or []]
    family = "alpine" if kind == "caddy" else "debian"
    if metadata["OS"]["Family"] != family or not metadata["OS"]["Name"] or not system:
        raise ScanError(f"Trivy did not inventory the image's {family.capitalize()} packages.")
    contents = {"api": python_contents, "caddy": caddy_contents, "database": database_contents}[
        kind
    ](results)

    # One entry for each CVE in each installed copy of a package, as Trivy counts findings.
    found = []
    for result in results:
        vulnerabilities = result.get("Vulnerabilities") or []
        if not isinstance(vulnerabilities, list):
            raise ScanError("Trivy returned a malformed list of findings.")
        for item in vulnerabilities:
            if item["Severity"] not in SEVERITIES or not all(
                isinstance(item[key], str) and item[key]
                for key in ("VulnerabilityID", "PkgName", "InstalledVersion")
            ):
                raise ScanError("Trivy returned a malformed finding.")
            found.append({**item, "Type": result["Type"]})

    warn_of_support(metadata["OS"], today or datetime.now(UTC).date())
    release = f"{family.capitalize()} {label(metadata['OS']['Name'])}"
    print(f"{release}: {len(system)} packages.\n{contents}\n")
    print("| Severity | CVEs | Packages | Findings | CVEs with a fix |")
    print("| --- | --- | --- | --- | --- |")
    for severity in SEVERITIES:
        these = [v for v in found if v["Severity"] == severity]
        cves = {v["VulnerabilityID"] for v in these}
        packages = {(v["Type"], v["PkgName"], v["InstalledVersion"]) for v in these}
        fixable = {v["VulnerabilityID"] for v in these if v.get("FixedVersion")}
        counts = (len(cves), len(packages), len(these), len(fixable))
        print(f"| {severity.capitalize()} | " + " | ".join(map(str, counts)) + " |")
    print("\nA finding is one CVE in one installed copy of a package: it says that the version is")
    print("installed, not that it can be exploited here.\n")

    # By CVE, not by finding: a package still without a fix is named beside those that have one.
    high = [v for v in found if v["Severity"] == "HIGH"]
    fixable = {v["VulnerabilityID"] for v in high if v.get("FixedVersion")}
    listed = [v for v in found if v["Severity"] == "CRITICAL"]
    listed += [v for v in high if v["VulnerabilityID"] in fixable]
    if not listed:
        print("No Critical findings, and no High ones with a fix.")
        return
    print("All Critical findings, and the High ones with a fix:\n")
    grouped = {}
    for v in listed:
        key = (SEVERITIES.index(v["Severity"]), v["VulnerabilityID"])
        fixes = ", ".join(f"`{label(f)}`" for f in (v.get("FixedVersion") or "").split(", ") if f)
        installed = label(f"{v['PkgName']}@{v['InstalledVersion']}")
        grouped.setdefault(key, set()).add(
            f"`{installed}` ({f'fix: {fixes}' if fixes else 'no fix yet'})"
        )
    for (severity, cve), packages in sorted(grouped.items()):
        where = ", ".join(sorted(packages))
        print(f"- `{SEVERITIES[severity]}` `{label(cve)}`: {where}")
    warn_of_serious(
        found, {"api": "Image", "caddy": "Caddy image", "database": "Database image"}[kind]
    )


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
    mode, raw_path, *rest = sys.argv[1:]
    path = Path(raw_path)
    try:
        if mode == "database":
            database(path)
        elif mode == "codeql":
            codeql(path)
        elif mode == "compared":
            compared(json.loads(path.read_text()), json.loads(Path(*rest).read_text()))
        elif mode == "image":
            image(json.loads(path.read_text()), *rest)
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
