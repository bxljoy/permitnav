#!/usr/bin/env python3
"""Name a published image by digest, before it is scanned: a tag can be moved.

Given commits, newest first, finds the first with a published image (tag sha-<commit>) and
prints: the commit, how many commits before the first it is, the digest of the tag (what the
VM runs by), and the digest of the linux/amd64 image in it (what is scanned). Reads a public
registry without credentials. "Not published" is a 404 and nothing else: any other failure
ends the scan, so that an older image is never scanned because the registry was away.
"""

import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.request

REGISTRY = "https://ghcr.io"
# Every form a tag can have, though only an index is read: the registry answers 404 as well for
# a tag that exists in a form not asked for, which must not look like "not published".
KINDS = ", ".join(
    (
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    )
)
TRIES = 3


class ScanError(Exception):
    """The image to scan cannot be named."""


def fetch(url, headers):
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as reply:
        return reply.read()


def ask(get, url, headers, wait):
    """The body, or None for a 404."""
    for left in reversed(range(TRIES)):
        try:
            return get(url, headers)
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            if left == 0 or error.code < 500:
                raise ScanError(f"The image registry answered {error.code}.") from None
        except OSError:  # URLError and timeouts
            if left == 0:
                raise ScanError("The image registry could not be reached.") from None
        time.sleep(wait)
    return None


def resolve(image, commits, get=fetch, wait=5):
    access = ask(get, f"{REGISTRY}/token?scope=repository:{image}:pull", {}, wait)
    try:
        token = json.loads(access or b"")["token"]
    except (ValueError, KeyError, TypeError):
        raise ScanError("The image registry gave no access.") from None
    headers = {"Authorization": f"Bearer {token}", "Accept": KINDS}
    for behind, commit in enumerate(commits):
        body = ask(get, f"{REGISTRY}/v2/{image}/manifests/sha-{commit}", headers, wait)
        if body is None:
            continue
        try:
            ours = [
                entry["digest"]
                for entry in json.loads(body)["manifests"]
                if (entry["platform"]["os"], entry["platform"]["architecture"])
                == ("linux", "amd64")
            ]
        except (ValueError, KeyError, TypeError):
            raise ScanError("The published image has no readable index.") from None
        if len(ours) != 1 or not re.fullmatch(r"sha256:[0-9a-f]{64}", str(ours[0])):
            raise ScanError("The published image has no single linux/amd64 image.")
        return commit, behind, "sha256:" + hashlib.sha256(body).hexdigest(), ours[0]
    raise ScanError("No published image for the commits asked about.")


def main():
    image, *commits = sys.argv[1:]
    try:
        if not commits or not all(re.fullmatch(r"[0-9a-f]{40}", c) for c in commits):
            raise ScanError("No commits to look for.")
        print(*resolve(image, commits))
    except ScanError as error:
        print(f"::error title=Security scanner error::{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
