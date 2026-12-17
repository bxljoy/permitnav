"""The certificates LiveHttp adds: exactly the pinned files, completing chains to roots in
certifi and never trusted on their own."""

from __future__ import annotations

import hashlib
import ssl

from permitnav.sources.http import EXTRA_CHAIN, MIGRATIONSVERKET_INTERMEDIATE, LiveHttp

PINNED = {
    MIGRATIONSVERKET_INTERMEDIATE: (
        "c6270a150691fbe190d831f5139bdfeecf7b298b4fa0ca17306a69d7e91e7ba2"
    ),
}


def test_the_added_intermediate_is_the_one_pinned() -> None:
    for path, sha256 in PINNED.items():
        der = ssl.PEM_cert_to_DER_cert(path.read_text())
        assert hashlib.sha256(der).hexdigest() == sha256, path.name


def test_added_certificates_only_complete_chains() -> None:
    tls = LiveHttp(user_agent="PermitNav-test")._tls  # noqa: SLF001
    assert not tls.verify_flags & ssl.VERIFY_X509_PARTIAL_CHAIN
    assert tls.verify_mode == ssl.CERT_REQUIRED and tls.check_hostname
    assert EXTRA_CHAIN.exists()
