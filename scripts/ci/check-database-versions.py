#!/usr/bin/env python3
"""Is there something newer than the PostgreSQL image we run?

Trivy knows Debian's advisories, not PostgreSQL's and pgvector's own. Their fixes come as new
versions, so this compares the versions inside the scanned image with what each project has
published, and the image with the one its tag names now: a newer build brings Debian's
updates, and maybe PostgreSQL's. Prints Markdown, and a warning for what should be looked at.
Not being able to tell is a failure, never "nothing newer".
"""

import hashlib
import http.client
import json
import re
import sys
import time
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path

POSTGRES = "https://www.postgresql.org/versions.json"
PGVECTOR = "https://raw.githubusercontent.com/pgvector/pgvector/master/CHANGELOG.md"
TOKEN = "https://auth.docker.io/token?service=registry.docker.io&scope=repository:{}:pull"
MANIFEST = "https://registry-1.docker.io/v2/{}/manifests/{}"
DEBIAN = {"12": "bookworm", "13": "trixie"}
TRIES = 3
PGVECTOR_PAGE = "https://github.com/pgvector/pgvector/blob/master/CHANGELOG.md"
SERIOUS = re.compile(
    r"CVE-\d|overflow|out[- ]of[- ]bounds|use[- ]after[- ]free|uninitiali[sz]ed|memory safety"
    r"|security|vulnerab|segfault|segmentation|crash|corrupt",
    re.I,
)
INDEX = (
    "application/vnd.oci.image.index.v1+json, "
    "application/vnd.docker.distribution.manifest.list.v2+json"
)


class CheckError(Exception):
    """Cannot tell whether there is something newer."""


def fetch(url, headers):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as reply:
        return reply.read()


def ask(get, what, url, headers=None, wait=5):
    for left in reversed(range(TRIES)):
        try:
            return get(url, headers or {})
        except (OSError, http.client.HTTPException):  # an error status, a timeout, a cut
            if left:
                time.sleep(wait)
    raise CheckError(f"Could not ask about {what}.")


def warn(message):
    print(f"::warning title=Database image::{message}", file=sys.stderr)


def inside(payload):
    """PostgreSQL's and pgvector's versions in the image, and its Debian."""
    packages = {
        p["Name"]: p["Version"]
        for r in payload["Results"]
        if r["Class"] == "os-pkgs"
        for p in r["Packages"]
    }
    servers = [
        (n.removeprefix("postgresql-"), v)
        for n, v in packages.items()
        if re.fullmatch(r"postgresql-\d+", n)
    ]
    history = payload["Metadata"]["ImageConfig"]["history"]
    built = re.findall(
        r"pgvector\.git#v(\d+\.\d+\.\d+)\s", "\n".join(h.get("created_by", "") for h in history)
    )
    debian = DEBIAN.get(payload["Metadata"]["OS"]["Name"].split(".")[0])
    if len(servers) != 1 or len(built) != 1 or debian is None:
        raise CheckError("The image does not say which versions are in it.")
    major, version = servers[0]
    match = re.match(rf"{major}\.(\d+)\b", version)
    if not match:
        raise CheckError("The image does not say which PostgreSQL it has.")
    return int(major), int(match[1]), built[0], debian


def postgres(major, minor, body, today):
    ours = next(v for v in json.loads(body) if v["major"] == str(major))
    latest, until = int(ours["latestMinor"]), date.fromisoformat(ours["eolDate"])
    if latest < minor:
        raise CheckError("PostgreSQL's list of versions is older than the image.")
    if today > until:
        warn(f"PostgreSQL {major} is no longer supported.")
        print(f"- **PostgreSQL {major} is no longer supported** (since {until}).")
    if latest > minor:
        warn(f"PostgreSQL {major}.{latest} is out; the image has {major}.{minor}.")
        print(
            f"- **PostgreSQL {major}.{latest} is out**, the image has {major}.{minor}. Read what it"
            f" fixes: https://www.postgresql.org/docs/release/{major}.{latest}/"
        )
    else:
        print(f"- PostgreSQL {major}.{minor} is the latest {major} release (until {until}).")


def numbers(version):
    return tuple(map(int, version.split(".")))


def pgvector(ours, body):
    """Every release since ours; a warning for one in our own line, or that reads like a fix of
    something serious: the list names no CVEs, only "Fixed buffer overflow with ...".
    Returns whether there is a newer one."""
    parts = re.split(r"^## +", body.decode(), flags=re.M)[1:]
    releases = {}
    for part in parts:
        if match := re.match(r"(\d+\.\d+\.\d+) \(\d{4}-\d\d-\d\d\)", part):
            releases[match[1]] = bool(SERIOUS.search(part))
        elif not re.match(r"\S+ \(unreleased\)", part):
            raise CheckError("pgvector's list of changes has a heading of another form.")
    if ours not in releases:
        raise CheckError("pgvector's list of changes does not have our version.")
    newer = sorted((v for v in releases if numbers(v) > numbers(ours)), key=numbers)
    if not newer:
        print(f"- pgvector {ours} is the latest release.")
        return False
    serious = [v for v in newer if releases[v]]
    same_line = [v for v in newer if numbers(v)[:2] == numbers(ours)[:2]]
    print(f"- pgvector: the image has {ours}; released since: {', '.join(newer)}.")
    if serious:
        print(f"  **Changes that read like fixes of something serious** in: {', '.join(serious)}.")
        warn(f"pgvector {serious[-1]} may fix something serious; the image has {ours}.")
    elif same_line:
        warn(f"pgvector {same_line[-1]} is out; the image has {ours}.")
    print("  Judged by words only, so read them: " + PGVECTOR_PAGE)
    return True


def rebuilt(digest, tag, body, superseded):
    if not isinstance(json.loads(body).get("manifests"), list):
        raise CheckError("The image's tag has no readable index.")
    now = "sha256:" + hashlib.sha256(body).hexdigest()
    if now != digest:
        print(
            f"- **The tag `{tag}` names a newer build**, with the same pgvector; PostgreSQL's"
            f" minor version may be another: `{now}`"
        )
        warn(f"There is a newer build of {tag}.")
        return
    print(f"- The tag `{tag}` still names this image: there is no newer build of it.")
    if superseded:
        print(
            "  **Do not wait for one:** builds of a pgvector version have stopped when the next"
            " came out. Updates of Debian and PostgreSQL then come with a newer pgvector only."
        )


def check(payload, reference, get=fetch, today=None, wait=5):
    repository, digest = reference.split("@")
    major, minor, vector, debian = inside(payload)
    tag = f"{vector}-pg{major}-{debian}"

    def registry():
        token = json.loads(ask(get, "the image", TOKEN.format(repository), wait=wait))["token"]
        headers = {"Authorization": f"Bearer {token}", "Accept": INDEX}
        return ask(get, "the image's tag", MANIFEST.format(repository, tag), headers, wait)

    print("#### Newer versions\n")
    failed = []
    superseded = False

    def extension():
        nonlocal superseded
        superseded = pgvector(vector, ask(get, "pgvector", PGVECTOR, wait=wait))

    for what, look in (
        (
            "PostgreSQL",
            lambda: postgres(
                major,
                minor,
                ask(get, "PostgreSQL", POSTGRES, wait=wait),
                today or datetime.now(UTC).date(),
            ),
        ),
        ("pgvector", extension),
        ("the image", lambda: rebuilt(digest, tag, registry(), superseded)),
    ):
        try:
            look()
        except CheckError as error:
            failed.append(str(error))
        except (ValueError, KeyError, TypeError, AttributeError, StopIteration):
            failed.append(f"The answer about {what} could not be read.")
    print('\nTo change the image: docs/SECURITY.md, "The database image".\n')
    if failed:
        raise CheckError(" ".join(failed))


def main():
    try:
        check(json.loads(Path(sys.argv[1]).read_text()), sys.argv[2])
    except CheckError as error:
        print(f"::error title=Database image::{error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        print("::error title=Database image::Missing or malformed scan output.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
