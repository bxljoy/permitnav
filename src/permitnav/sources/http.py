"""The HTTP seam: live requests in production, saved files in tests (docs/DESIGN.md)."""

from __future__ import annotations

import ssl
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit

import certifi


@dataclass(frozen=True)
class HttpResponse:
    status: int
    content: bytes


class Http(Protocol):
    def get(self, url: str) -> HttpResponse: ...


CERTS = Path(__file__).parent / "certs"
EXTRA_CHAIN = CERTS / "root-yr-by-x1.pem"
# The intermediate www.migrationsverket.se's certificate is issued by. Since at least
# 2026-12-15 the site sends another (DigiCert EV RSA CA G2), so its chain cannot be built
# and every fetch failed. An intermediate, signed by DigiCert TLS RSA4096 Root G5 (in
# Mozilla's list): no new root of trust. From the leaf's own "CA Issuers" address,
# https://cacerts.digicert.com/DigiCertG5TLSRSA4096SHA3842021CA1-1.crt, sha256
# C6:27:0A:15:…:E9:1E:7B:A2, valid until 2031-04-13.
MIGRATIONSVERKET_INTERMEDIATE = CERTS / "digicert-g5-tls-rsa4096-sha384-2021-ca1.pem"


class LiveHttp:
    """Real HTTP with a per-host minimum interval between requests (crawling rules: 1/s)."""

    def __init__(
        self,
        user_agent: str,
        min_interval_s: float = 1.0,
        timeout_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._user_agent = user_agent
        self._min_interval = min_interval_s
        self._timeout = timeout_s
        self._clock = clock
        self._sleep = sleep
        self._last_request: dict[str, float] = {}
        # Mozilla's CA bundle: Python builds don't always find the OS certificate store.
        self._tls = ssl.create_default_context(cafile=certifi.where())
        # Let's Encrypt's newer "Root YR" (lifos.migrationsverket.se chains to it) is not in
        # Mozilla's list yet. Its cross-signed copy, signed by ISRG Root X1 (which is), lets
        # the chain end at X1: no new root of trust is added. From
        # https://letsencrypt.org/certs/gen-y/root-yr-by-x1.pem, sha256
        # 07:26:39:D0:…:5C:07:CF:76, valid until 2032-09-02.
        self._tls.load_verify_locations(cafile=str(EXTRA_CHAIN))
        self._tls.load_verify_locations(cafile=str(MIGRATIONSVERKET_INTERMEDIATE))
        # With partial chains off a chain must still end at a self-signed root in certifi, so
        # these two only complete chains and trust nothing the roots do not. Python 3.13
        # turns partial chains on by default; keep them off.
        self._tls.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN

    def get(self, url: str) -> HttpResponse:
        host = urlsplit(url).netloc
        if host in self._last_request:
            wait = self._min_interval - (self._clock() - self._last_request[host])
            if wait > 0:
                self._sleep(wait)
        self._last_request[host] = self._clock()
        request = urllib.request.Request(url, headers={"User-Agent": self._user_agent})
        try:
            with urllib.request.urlopen(
                request, timeout=self._timeout, context=self._tls
            ) as response:
                return HttpResponse(status=response.status, content=response.read())
        except urllib.error.HTTPError as error:
            return HttpResponse(status=error.code, content=error.read())


class FixtureHttp:
    """Serves saved files by URL; unknown URLs are a 404. For tests, never the network."""

    def __init__(self, files: dict[str, Path | bytes]) -> None:
        self._files = files
        self.requested: list[str] = []

    def get(self, url: str) -> HttpResponse:
        self.requested.append(url)
        body = self._files.get(url)
        if body is None:
            return HttpResponse(status=404, content=b"")
        return HttpResponse(
            status=200, content=body if isinstance(body, bytes) else body.read_bytes()
        )
