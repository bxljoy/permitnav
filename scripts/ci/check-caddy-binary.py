#!/usr/bin/env python3
"""Compare the Caddy program in PermitNav's temporary image with the official one.

    check-caddy-binary.py OFFICIAL CANDIDATE

Reads the Go version, build settings and modules recorded inside both programs, and what
govulncheck says of both. Fails if anything differs that deploy/caddy/README.md does not
explain, or if a vulnerability the build is for is still there. Needs Docker; stdlib only.
"""

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

GO = "golang:1.27.5-alpine3.24@sha256:73ccbb50bd7aee45389a12248d61e76f144a841429551fd6208201b535b09868"  # noqa: E501
GOVULNCHECK = "golang.org/x/vuln/cmd/govulncheck@v1.11.0"
# All that may differ: from, to. Reasons: deploy/caddy/README.md.
CHANGES = {
    "go": ("go1.27.3", "go1.27.5"),
    "github.com/klauspost/compress": ("v1.20.1", "v1.20.2"),
    "golang.org/x/crypto": ("v0.57.0", "v0.60.0"),
    "golang.org/x/net": ("v0.60.0", "v0.64.0"),
    "golang.org/x/sync": ("v0.23.0", "v0.25.0"),
    "golang.org/x/sys": ("v0.48.0", "v0.50.0"),
    "golang.org/x/term": ("v0.46.0", "v0.48.0"),
    "golang.org/x/text": ("v0.42.0", "v0.44.0"),
}
# What the build is for: in the official program, and not in ours.
FIXED = {
    f"CVE-2026-{number}"
    for number in (78661, 97044, 97045, 97047, 97048, 97049, 97050, 97053, 97054, 116591)
}


def program(text):
    """What `go version -m` says: versions (a replaced module under its own name), settings."""
    versions, settings = {"go": text.split("\n", 1)[0].split(": ")[1]}, {}
    for line in text.splitlines()[1:]:
        kind, name, *rest = line.split()
        if kind in ("dep", "=>"):
            versions[name] = rest[0]
        elif kind == "build" and not name.startswith("vcs"):
            key, _, value = name.partition("=")
            settings[key] = value
    return versions, settings


def vulnerabilities(text):
    """Every advisory whose affected module version is in the program, under its CVE number."""
    names, found, position, decoder = {}, set(), 0, json.JSONDecoder()
    finished = False
    while match := re.compile(r"\S").search(text, position):
        message, position = decoder.raw_decode(text, match.start())
        finished = finished or "SBOM" in message
        if entry := message.get("osv"):
            names[entry["id"]] = next(
                (a for a in entry.get("aliases", []) if a.startswith("CVE-")), entry["id"]
            )
        if entry := message.get("finding"):
            found.add(entry["osv"])
    if not finished or not names:
        raise ValueError("govulncheck did not give a whole answer")
    return {names[one] for one in found}


def compare(official, candidate, official_vulnerable, candidate_vulnerable):
    """What is wrong, as sentences."""
    (before, settings), (after, new_settings) = official, candidate
    changed = {
        name: (before.get(name), after.get(name))
        for name in before.keys() | after.keys()
        if before.get(name) != after.get(name)
    }
    wrong = [
        f"{name}: {changed.get(name)}, expected {CHANGES.get(name)}"
        for name in sorted(changed.keys() | CHANGES.keys())
        if changed.get(name) != CHANGES.get(name)
    ]
    if settings != new_settings:
        wrong.append(f"build settings differ: {settings} and {new_settings}")
    if missing := FIXED - official_vulnerable:
        wrong.append(f"not found in the official program, so nothing is proved: {sorted(missing)}")
    if left := FIXED & candidate_vulnerable:
        wrong.append(f"still there: {sorted(left)}")
    return wrong


def main():
    with tempfile.TemporaryDirectory() as folder:
        for name, image in zip(("official", "candidate"), sys.argv[1:], strict=True):
            made = subprocess.run(
                ["docker", "create", "--platform", "linux/amd64", image],
                check=True, capture_output=True, text=True,
            ).stdout.strip()  # fmt: skip
            subprocess.run(
                ["docker", "cp", "-q", f"{made}:/usr/bin/caddy", f"{folder}/{name}"], check=True
            )
            subprocess.run(["docker", "rm", made], check=True, capture_output=True)
        subprocess.run(
            ["docker", "run", "--rm", "-v", f"{folder}:/w", "-w", "/w", GO, "sh", "-euc",
             f"go install {GOVULNCHECK}; for p in official candidate; do"
             " go version -m $p > $p.txt;"
             " /go/bin/govulncheck -mode binary -format json $p > $p.json; done"],
            check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )  # fmt: skip
        texts = [Path(folder, f"{p}.txt").read_text() for p in ("official", "candidate")]
        scans = [Path(folder, f"{p}.json").read_text() for p in ("official", "candidate")]
    official, candidate = map(program, texts)
    before, after = map(vulnerabilities, scans)
    wrong = compare(official, candidate, before, after)

    print("### The Caddy program, official and ours\n")
    print("| Part | Official | Ours |\n| --- | --- | --- |")
    for name in CHANGES:
        print(f"| `{name}` | {official[0].get(name)} | {candidate[0].get(name)} |")
    print(f"\n{len(candidate[0]) - 1} modules; every other one has the same version.\n"
          if not wrong else "\n**Differs from what was expected; see the log.**\n")  # fmt: skip
    print(f"govulncheck: {len(before)} advisories in the official program, {len(after)} in ours.\n")
    print("- Gone:", ", ".join(sorted(before - after)) or "none")
    print("- Left:", ", ".join(sorted(before & after)) or "none")
    print("- New:", ", ".join(sorted(after - before)) or "none")
    if after - before:
        print("::warning title=Caddy image::New advisories in our build.", file=sys.stderr)
    for sentence in wrong:
        print(f"::error title=Caddy image::{sentence}", file=sys.stderr)
    return bool(wrong)


if __name__ == "__main__":
    sys.exit(main())
