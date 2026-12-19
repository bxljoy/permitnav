#!/usr/bin/env python3
# ruff: noqa: E501
"""Compare PermitNav's temporary Caddy image with the official one, as production runs it.

    check-caddy-image.py OFFICIAL CANDIDATE

Both images run the real deploy/Caddyfile on a private Docker network of this computer,
before a stand-in for the API, and must behave the same and as deploy/Caddyfile promises.
Certificates come from Caddy's own local authority and from Pebble, a test authority: nothing
is asked of Let's Encrypt, and production is never contacted. Needs Docker; stdlib only.
"""

import concurrent.futures
import contextlib
import json
import re
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CADDYFILE = ROOT / "deploy/Caddyfile"
PYTHON = (
    "python:3.12-alpine@sha256:3ed2b2d6f92e4b4fce1ae0ea0e6759f05799626387ec288962e947565ab7d3dc"
)
PEBBLE = "ghcr.io/letsencrypt/pebble@sha256:0c81f05db371f436c97fb894bd6d2ab8fc9c8e2ce40f8bef8a8e15941bcd75ef"
RUN = "caddycheck-" + uuid.uuid4().hex[:8]

# What answers instead of the API: says what reached it.
API = r"""
import http.server, json, time
class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, *a): pass
    def send(self, body, kind="application/json"):
        self.send_response(200); self.send_header("Content-Type", kind)
        self.send_header("Server", "stand-in"); self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)
    def do_GET(self):
        if self.path.startswith("/big"): return self.send(json.dumps(["permit"] * 4000).encode())
        if not self.path.startswith("/stream"):
            return self.send(json.dumps({k.lower(): v for k, v in self.headers.items()}).encode())
        self.send_response(200); self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked"); self.end_headers()
        for word in (b"first", b"last"):
            self.wfile.write(b"%x\r\n%s\r\n" % (len(word), word)); self.wfile.flush()
            time.sleep(2)
        self.wfile.write(b"0\r\n\r\n")
    def do_POST(self):
        n = 0
        if self.headers.get("Content-Length"): n = len(self.rfile.read(int(self.headers["Content-Length"])))
        else:
            while size := int(self.rfile.readline() or b"0", 16):
                n += len(self.rfile.read(size)); self.rfile.readline()
            self.rfile.readline()
        self.send(json.dumps({"received": n}).encode())
http.server.ThreadingHTTPServer(("", 8000), H).serve_forever()
"""


class Failed(Exception):
    pass


def docker(*args, check=True, stdin=None):
    done = subprocess.run(
        ["docker", *map(str, args)], input=stdin, capture_output=True, text=True, timeout=120
    )
    if check and done.returncode:
        raise Failed(f"docker {' '.join(map(str, args[:3]))}…: {done.stderr.strip()[-300:]}")
    return done.stdout


def expect(what, got, wanted):
    if got != wanted:
        raise Failed(f"{what}: {str(got)[:300]!r}, not {str(wanted)[:300]!r}")


def until(what, ask, seconds):
    """The first true answer; a container that is still starting is asked again."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        with contextlib.suppress(Failed):
            if answer := ask():
                return answer
        time.sleep(0.5)
    raise Failed(f"{what}: not within {seconds} s")


class Site:
    """One Caddy before one stand-in, on a network of their own without a way out."""

    def __init__(self, name, domain):
        self.name, self.domain = f"{RUN}-{name}", domain
        docker("network", "create", "--internal", self.name)
        self.run("api", PYTHON, "python", "-c", API)
        self.run("client", OFFICIAL, "sleep", "900")

    def run(self, role, image, *command, options=()):
        docker("run", "-d", "--platform", "linux/amd64", "--name", f"{self.name}-{role}",
               "--network", self.name, "--network-alias", role, *options, image, *command)  # fmt: skip

    def caddy(self, image, *command, options=()):
        """As deploy/compose.prod.yml runs it: the same mounts, variable and no user."""
        docker("rm", "-f", f"{self.name}-caddy", check=False)
        volumes = [(f"{self.name}-{v}", path) for v, path in
                   (("data", "/data"), ("config", "/config"), ("logs", "/var/log/caddy"))]  # fmt: skip
        self.run("caddy", image, *command, options=[
            "--network-alias", self.domain, "-e", f"DOMAIN={self.domain}",
            "-v", f"{CADDYFILE}:/etc/caddy/Caddyfile:ro",
            *(part for name, path in volumes for part in ("-v", f"{name}:{path}")), *options,
        ])  # fmt: skip

    def sh(self, role, script, stdin=None):
        return docker("exec", "-i", f"{self.name}-{role}", "sh", "-c", script, stdin=stdin)

    def curl(self, path, *options, scheme="https"):
        command = ["exec", f"{self.name}-client", "curl", "-sS", "--max-time", "15", *options]
        return docker(*command, f"{scheme}://{self.domain}{path}")

    def status(self, path, *options, **more):
        return self.curl(path, "-o", "/dev/null", "-w", "%{http_code}", *options, **more)

    def logs(self):
        """Caddy's files, and what Docker keeps of its output."""
        kept = subprocess.run(
            ["docker", "logs", f"{self.name}-caddy"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, check=True,
        ).stdout  # fmt: skip
        return self.sh("caddy", "cat /var/log/caddy/*.log") + "\n" + kept

    def remove(self):
        for role in ("caddy", "api", "client", "pebble"):
            docker("rm", "-f", "-v", f"{self.name}-{role}", check=False)
        for volume in ("data", "config", "logs"):
            docker("volume", "rm", "-f", f"{self.name}-{volume}", check=False)
        docker("network", "rm", self.name, check=False)


def contents(image):
    """What must be the same in both images: defaults, folders, modules, adapted settings."""
    config = json.loads(docker("image", "inspect", image))[0]["Config"]
    keep = ("User", "Env", "Entrypoint", "Cmd", "WorkingDir", "ExposedPorts", "Volumes", "Shell")
    inside = docker("run", "--rm", "--platform", "linux/amd64", "--network", "none",
        "-e", "DOMAIN=example.test", "-v", f"{CADDYFILE}:/etc/caddy/Caddyfile:ro", image, "sh", "-c",
        "id; ls -ldn /config /config/caddy /data /data/caddy /etc/caddy /usr/share/caddy /srv"
        " | awk '{print $1, $3, $4, $NF}'; ls -ln /usr/bin/caddy | awk '{print $1}';"
        " getcap /usr/bin/caddy; caddy version; caddy list-modules --versions | sort;"
        " caddy adapt --config /etc/caddy/Caddyfile 2>/dev/null;"
        " caddy validate --config /etc/caddy/Caddyfile >/dev/null 2>&1; echo valid $?")  # fmt: skip
    return {key: config.get(key) for key in keep}, inside.splitlines()


def behaviour(name, image):
    """The unchanged Caddyfile and command, with a certificate of Caddy's local authority."""
    site, seen = Site(name, "site.internal"), {}
    try:
        site.caddy(image)
        until("start", lambda: site.status("/", "-k") == "200", 30)
        root = site.sh("caddy", "cat /data/caddy/pki/authorities/local/root.crt")
        site.sh("client", "cat > /tmp/root.crt", stdin=root)
        ca = ("--cacert", "/tmp/root.crt")

        for version, flag in (("1.1", "--http1.1"), ("2", "--http2")):
            got = site.curl("/", *ca, flag, "-o", "/dev/null", "-w", "%{http_version} %{http_code}")
            expect("HTTP version", got, f"{version} 200")
        expect(
            "HTTP/3 port", site.sh("caddy", "netstat -lnu | grep -c ':443 ' || true").strip(), "0"
        )
        seen["redirect"] = site.curl(
            "/a?b=c", "-o", "/dev/null", "-w", "%{http_code} %{redirect_url}", scheme="http"
        )
        expect("redirect", seen["redirect"], "308 https://site.internal/a?b=c")

        head = site.curl("/", *ca, "-o", "/dev/null", "-D", "-").lower()
        headers = dict(re.findall(r"^([a-z-]+): (.*?)\r?$", head, re.M))
        headers.pop("date")
        for wanted in ("strict-transport-security", "x-content-type-options", "referrer-policy",
                       "content-security-policy"):  # fmt: skip
            expect(f"header {wanted}", wanted in headers, True)
        for unwanted in ("server", "alt-svc"):
            expect(f"header {unwanted}", unwanted in headers, False)
        seen["headers"] = headers

        plain = site.curl("/big", *ca)
        for coding in ("gzip", "zstd"):
            got = site.curl("/big", *ca, "-H", f"Accept-Encoding: {coding}", "-o", "/dev/null",
                            "-w", "%header{content-encoding} %{size_download}").split()  # fmt: skip
            expect(f"{coding} used", (got[0], int(got[1]) < len(plain) / 4), (coding, True))
            unpacked = site.curl("/big", *ca, "--compressed", "-H", f"Accept-Encoding: {coding}")
            expect(f"{coding} unpacked", unpacked == plain, True)

        for size, length in ((60_000, "200"), (70_000, "413")):  # the limit is 64 KB
            for how in ("-H", "X-Sized: 1"), ("-H", "Transfer-Encoding: chunked"):
                site.sh("client", f"head -c {size} /dev/zero > /tmp/body")
                got = site.status("/ask", *ca, "--http1.1", "--data-binary", "@/tmp/body", *how)
                expect(f"body of {size} ({how[1]})", got, length)
        expect("after large bodies", site.status("/", *ca), "200")

        ids = ("traceparent", "tracestate", "baggage")
        sent = [part for name in ids for part in ("-H", f"{name}: a=b")]
        reached = json.loads(site.curl("/echo", *ca, *sent, "-H", "X-Other: kept"))
        expect("tracing headers", [k for k in ids if k in reached], [])
        expect("other headers", reached.get("x-other"), "kept")
        seen["to the API"] = {k: v for k, v in reached.items() if k != "x-forwarded-for"}

        begin, total = map(float, site.curl(
            "/stream", *ca, "-o", "/dev/null", "-w", "%{time_starttransfer} %{time_total}").split())  # fmt: skip
        expect("streamed as it comes", begin < 1.5 < 3 < total, True)

        # Privacy: what must stay out of every log, also when the API is away
        quiet = ("/feedback/SECRETFEEDBACK", "/auth/email/finish?code=SECRETMAIL",
                 "/auth/google/callback?code=SECRETGOOGLE")  # fmt: skip
        for path in quiet:
            site.status(path, *ca)
        site.status("/ask", *ca, "--data-binary", "SECRETQUESTION")
        docker("stop", "-t", "1", f"{site.name}-api")
        for path in quiet:
            expect("failed quiet path", site.status(path, *ca), "502")
        time.sleep(1)  # a line is written after its answer: these before the one waited for
        seen["error page"] = site.curl("/ordinary-failure", *ca, "-w", " %{http_code}")
        expect("error page", seen["error page"], "502 Bad Gateway 502")
        logged = until(
            "access log", lambda: (t := site.logs()) and "ordinary-failure" in t and t, 10
        )
        expect("secrets in the logs", re.findall(r"SECRET[A-Z]+|/feedback|/auth/", logged), [])
        lines = [json.loads(x) for x in logged.splitlines() if "ordinary-failure" in x]
        seen["log fields"] = sorted(lines[0])
        expect("cause of the failure logged", "error" in lines[0], True)
        return seen
    finally:
        site.remove()


def serial(site):
    out = site.curl("/", "-k", "-o", "/dev/null", "-w", "%{certs}")
    found = re.search(r"Serial Number:\s*([0-9a-fA-F:]+)", out)
    return found[1] if found and "Pebble" in out else None


def acme(name, images, life, scratch):
    """Certificates over ACME, from Pebble. The Caddyfile's own settings, adapted, with only
    the authority named (and, to see it in a minute, the time at which logs are rolled)."""
    site = Site(name, "site.test")
    try:
        folder = Path(scratch) / name
        folder.mkdir()
        holder = docker("create", "--platform", "linux/amd64", PEBBLE).strip()
        docker("cp", f"{holder}:/test/config/pebble-config.json", folder / "pebble.json")
        docker("cp", f"{holder}:/test/certs/pebble.minica.pem", folder / "authority.pem")
        docker("rm", holder)
        pebble = json.loads((folder / "pebble.json").read_text())
        pebble["pebble"] |= {"httpPort": 80, "tlsPort": 443, "retryAfter": {"authz": 1, "order": 1}}
        for profile in pebble["pebble"]["profiles"].values():
            profile["validityPeriod"] = life
        (folder / "pebble.json").write_text(json.dumps(pebble))
        site.run("pebble", PEBBLE, "-config", "/config/pebble.json", options=[
            "-v", f"{folder}:/config:ro", "-e", "PEBBLE_VA_NOSLEEP=1", "-e", "PEBBLE_WFE_NONCEREJECT=0",
        ])  # fmt: skip

        def start(image, roll_at=None):
            adapted = json.loads(docker("run", "--rm", "--platform", "linux/amd64",
                "--network", "none", "-e", "DOMAIN=site.test",
                "-v", f"{CADDYFILE}:/etc/caddy/Caddyfile:ro", image,
                "caddy", "adapt", "--config", "/etc/caddy/Caddyfile"))  # fmt: skip
            adapted["apps"]["tls"] = {"automation": {"renew_interval": "3s", "policies": [{
                "issuers": [{"module": "acme", "ca": "https://pebble:14000/dir",
                             "trusted_roots_pem_files": ["/test/authority.pem"]}]}]}}  # fmt: skip
            if roll_at:
                for log in adapted["logging"]["logs"].values():
                    log["writer"]["roll_at"] = [roll_at]
            (folder / "caddy.json").write_text(json.dumps(adapted))
            site.caddy(image, "caddy", "run", "--config", "/test/caddy.json",
                       options=["-v", f"{folder}:/test:ro"])  # fmt: skip
            return until(f"a certificate for {image}", lambda: serial(site), 60)

        if len(images) > 1:  # each takes over the files of the one before, and asks for nothing
            serials = [start(image) for image in images]
            expect("certificate kept through update and rollback", len(set(serials)), 1)
            orders = docker("logs", f"{site.name}-pebble").count("/order-plz")
            expect("certificates ordered", orders, 1)
            return
        soon = datetime.now(UTC) + timedelta(
            seconds=120
        )  # a minute's lead or more, whatever the second
        first = start(images[0], soon.strftime("%H:%M"))
        until("renewal", lambda: (s := serial(site)) and s != first, life + 30)
        until("logs rolled by the clock", lambda: int(site.sh(
            "caddy", "ls /var/log/caddy | grep -c '^access-.*log' || true")) > 0, 150)  # fmt: skip
        expect("logging after the roll", site.status("/after-roll", "-k"), "200")
        until("a line in the new log", lambda: "/after-roll" in site.sh(
            "caddy", "cat /var/log/caddy/access.log"), 10)  # fmt: skip
    finally:
        site.remove()


def main():
    for image in (OFFICIAL, CANDIDATE, PYTHON, PEBBLE):
        if subprocess.run(["docker", "image", "inspect", image], capture_output=True).returncode:
            docker("pull", "-q", "--platform", "linux/amd64", image)
    with tempfile.TemporaryDirectory() as scratch, concurrent.futures.ThreadPoolExecutor() as pool:
        jobs = {
            "official: contents": pool.submit(contents, OFFICIAL),
            "candidate: contents": pool.submit(contents, CANDIDATE),
            "official: behaviour": pool.submit(behaviour, "a", OFFICIAL),
            "candidate: behaviour": pool.submit(behaviour, "b", CANDIDATE),
            "candidate: ACME issue and renewal, log rolling": pool.submit(
                acme, "c", [CANDIDATE], 60, scratch
            ),
            "update and rollback with the same certificate": pool.submit(
                acme, "d", [OFFICIAL, CANDIDATE, OFFICIAL], 7_776_000, scratch
            ),
        }
        failed = False
        for what, job in jobs.items():
            try:
                job.result()
                print(f"- passed: {what}")
            except (Failed, subprocess.SubprocessError, ValueError, LookupError) as error:
                failed = True
                print(f"- **FAILED**: {what}")
                print(f"{what}: {type(error).__name__}: {error}", file=sys.stderr)
        for what in () if failed else ("contents", "behaviour"):
            same = jobs[f"official: {what}"].result() == jobs[f"candidate: {what}"].result()
            print(f"- {'passed' if same else '**FAILED**'}: {what} the same in both images")
            if not same:
                failed = True
                for who in ("official", "candidate"):
                    print(who, jobs[f"{who}: {what}"].result(), file=sys.stderr)
    return int(failed)


if __name__ == "__main__":
    OFFICIAL, CANDIDATE = sys.argv[1:]
    sys.exit(main())
