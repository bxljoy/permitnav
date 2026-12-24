"""Accounts (permitnav.auth): the identity provider's token is checked before it is believed,
a session is a cookie scripts cannot read and a hash in the database, one person never
reaches another's session, and with accounts off the API is what it was."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import time
import urllib.parse
from collections.abc import Iterator
from typing import Any

import jwt
import psycopg
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient

from permitnav.api import create_app
from permitnav.auth import sealed
from permitnav.auth.identity import (
    BAD_TOKEN,
    CERTIFICATES,
    CONFIRM,
    GOOGLE_TOKEN,
    NOT_ADMITTED,
    REFUSED,
    UNREACHABLE,
    UNVERIFIED,
    Identity,
    IdentityError,
    IdentityPlatform,
)
from permitnav.auth.routes import PENDING, SESSION, STATE, Auth, Limiter
from permitnav.auth.sessions import IDLE, LONGEST, Accounts, NotAllowed
from tests.test_api import AUTH, TOKEN, FakeService

PROJECT = "permitnav-test"
SITE = "https://permitnav.example"
SECRET = "a-secret-of-at-least-thirty-two-characters"
ANNA = "anna@example.org"


def keypair(name: str) -> tuple[rsa.RSAPrivateKey, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    who = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = dt.datetime.now(dt.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(who)
        .issuer_name(who)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return key, certificate.public_bytes(serialization.Encoding.PEM).decode()


KEY, CERTIFICATE = keypair("provider")
OTHER_KEY, _ = keypair("someone else")


def id_token(key: rsa.RSAPrivateKey = KEY, kid: str = "k1", **changed: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": f"https://securetoken.google.com/{PROJECT}",
        "aud": PROJECT,
        "sub": "uid-anna",
        "iat": now - 5,
        "exp": now + 3600,
        "auth_time": now - 5,
        "email": "Anna@Example.org",
        "email_verified": True,
        "firebase": {"sign_in_provider": "password"},
    }
    claims.update(changed)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})


def googles_token(nonce: str = "no", email: str = ANNA) -> str:
    """What Google's token endpoint hands back: its own signed token, with the nonce of the
    request it answers. Signed by a key of Google's that this side never checks."""
    return jwt.encode({"sub": "g-1", "email": email, "nonce": nonce}, OTHER_KEY, algorithm="RS256")


class Provider:
    """The identity provider's side of the calls, scripted."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.replies: dict[str, tuple[int, Any]] = {}
        self.certificate_fetches = 0
        self.down = False

    def __call__(self, url: str, body: bytes | None, headers: dict[str, str]):
        if self.down:
            raise OSError("no route to host")
        if url == CERTIFICATES:
            self.certificate_fetches += 1
            return (
                200,
                {"Cache-Control": "public, max-age=600"},
                json.dumps({"k1": CERTIFICATE}).encode(),
            )
        name = "google-token" if url == GOOGLE_TOKEN else url.split("/")[-1].split("?")[0]
        sent = body.decode() if body else ""
        self.calls.append((name, json.loads(sent) if sent.startswith("{") else sent))
        status, reply = self.replies.get(name, (200, {}))
        return status, {}, json.dumps(reply).encode()


def platform(provider: Provider, google: bool = True, now=time.time) -> IdentityPlatform:
    return IdentityPlatform(
        PROJECT, "api-key", SITE, "client-id" if google else "", "client-secret" if google else "",
        fetch=provider, now=now,
    )  # fmt: skip


# --- the provider's token ------------------------------------------------------------------


def test_a_token_from_the_provider_gives_the_person_it_vouches_for() -> None:
    provider = Provider()
    identity = platform(provider).verify(id_token())
    assert identity == Identity(
        f"https://securetoken.google.com/{PROJECT}", "uid-anna", "anna@example.org", "password"
    )


@pytest.mark.parametrize(
    ("token", "reason"),
    [
        (lambda: id_token(aud="another-project"), BAD_TOKEN),  # made for someone else
        (lambda: id_token(iss="https://securetoken.google.com/another-project"), BAD_TOKEN),
        (lambda: id_token(exp=int(time.time()) - 3600), BAD_TOKEN),  # expired
        (lambda: id_token(iat=int(time.time()) + 3600), BAD_TOKEN),  # from the future
        (lambda: id_token(auth_time=int(time.time()) + 3600), BAD_TOKEN),
        (lambda: id_token(sub=""), BAD_TOKEN),
        (lambda: id_token(sub=None), BAD_TOKEN),
        (lambda: id_token(email=None), BAD_TOKEN),
        (lambda: id_token(OTHER_KEY), BAD_TOKEN),  # signed by someone else, claiming our key id
        (lambda: id_token(kid="unknown"), BAD_TOKEN),  # a key the provider does not publish
        (
            lambda: jwt.encode({"sub": "uid"}, "x" * 40, algorithm="HS256", headers={"kid": "k1"}),
            BAD_TOKEN,
        ),
        (lambda: "not.a.token", BAD_TOKEN),
        (lambda: "", BAD_TOKEN),
        (lambda: id_token(email_verified=False), UNVERIFIED),
        (lambda: id_token(email_verified=None), UNVERIFIED),
    ],
)
def test_a_token_that_is_not_the_providers_word_for_a_verified_address_is_refused(
    token, reason
) -> None:
    with pytest.raises(IdentityError) as refused:
        platform(Provider()).verify(token())
    assert refused.value.reason == reason


def test_an_unsigned_token_is_refused_whatever_it_claims() -> None:
    claims = jwt.decode(id_token(), options={"verify_signature": False})
    unsigned = jwt.encode(claims, key=None, algorithm="none", headers={"kid": "k1"})  # pyright: ignore
    with pytest.raises(IdentityError) as refused:
        platform(Provider()).verify(unsigned)
    assert refused.value.reason == BAD_TOKEN


def test_the_providers_certificates_are_kept_as_long_as_it_says() -> None:
    provider, clock = Provider(), [time.time()]
    identity = platform(provider, now=lambda: clock[0])
    identity.verify(id_token())
    identity.verify(id_token())
    assert provider.certificate_fetches == 1
    clock[0] += 601  # past max-age=600
    identity.verify(id_token())
    assert provider.certificate_fetches == 2


# --- the two ways in -------------------------------------------------------------------------


def test_a_link_is_asked_for_and_completed_with_the_address_it_was_sent_to() -> None:
    provider = Provider()
    identity = platform(provider)
    identity.send_email_link(ANNA)
    assert provider.calls[-1] == (
        "accounts:sendOobCode",
        {
            "requestType": "EMAIL_SIGNIN",
            "email": ANNA,
            "continueUrl": f"{SITE}/auth/email/finish",  # back to our own page
            "canHandleCodeInApp": True,
        },
    )
    provider.replies["accounts:signInWithEmailLink"] = (200, {"idToken": id_token()})
    assert identity.finish_email_link(ANNA, "the-code").subject == "uid-anna"
    assert provider.calls[-1] == (
        "accounts:signInWithEmailLink",
        {"oobCode": "the-code", "email": ANNA},
    )


def test_a_google_sign_in_goes_through_google_and_then_the_provider() -> None:
    provider = Provider()
    identity = platform(provider)
    url = urllib.parse.urlsplit(identity.google_authorize_url("st", "no", "ch"))
    query = dict(urllib.parse.parse_qsl(url.query))
    assert url.netloc == "accounts.google.com"
    assert query["redirect_uri"] == f"{SITE}/auth/google/callback"
    assert (query["state"], query["nonce"]) == ("st", "no")
    assert (query["code_challenge"], query["code_challenge_method"]) == ("ch", "S256")
    assert query["scope"] == "openid email" and "client_secret" not in query

    from_google = googles_token("no")
    provider.replies["google-token"] = (200, {"id_token": from_google})
    google = id_token(firebase={"sign_in_provider": "google.com"})
    provider.replies["accounts:signInWithIdp"] = (200, {"idToken": google})
    assert identity.finish_google("the-code", "the-verifier", "no").provider == "google.com"
    exchange = dict(urllib.parse.parse_qsl(provider.calls[-2][1]))
    assert (exchange["code"], exchange["code_verifier"]) == ("the-code", "the-verifier")
    handed_on = provider.calls[-1][1]
    assert dict(urllib.parse.parse_qsl(handed_on["postBody"])) == {
        "id_token": from_google,
        "providerId": "google.com",
    }


def test_googles_answer_must_be_to_our_request_and_for_someone_who_may_come_in() -> None:
    provider = Provider()
    identity = platform(provider)
    provider.replies["google-token"] = (200, {"id_token": googles_token("another-request")})
    provider.replies["accounts:signInWithIdp"] = (200, {"idToken": id_token()})
    with pytest.raises(IdentityError) as replayed:
        identity.finish_google("c", "v", "no")
    assert replayed.value.reason == REFUSED
    provider.replies["google-token"] = (200, {"id_token": googles_token("no", "bert@example.org")})
    asked: list[str] = []
    with pytest.raises(IdentityError) as closed:
        identity.finish_google("c", "v", "no", admit=lambda email: asked.append(email) or False)
    assert closed.value.reason == NOT_ADMITTED and asked == ["bert@example.org"]
    # Refused before the provider heard of them: no account is made there either.
    assert "accounts:signInWithIdp" not in [name for name, _ in provider.calls]
    for junk in ("not-a-token", ""):
        provider.replies["google-token"] = (200, {"id_token": junk})
        with pytest.raises(IdentityError):
            identity.finish_google("c", "v", "no")


def test_what_the_provider_refuses_is_reported_in_our_words_not_its_own() -> None:
    provider = Provider()
    identity = platform(provider)
    provider.replies["accounts:signInWithEmailLink"] = (
        400,
        {"error": {"message": f"INVALID_OOB_CODE for {ANNA}"}},
    )
    with pytest.raises(IdentityError) as refused:
        identity.finish_email_link(ANNA, "used-code")
    assert refused.value.reason == REFUSED and ANNA not in str(refused.value)

    provider.replies["google-token"] = (200, {"id_token": googles_token()})
    provider.replies["accounts:signInWithIdp"] = (
        200,
        {"needConfirmation": True, "idToken": id_token()},
    )
    with pytest.raises(IdentityError) as unlinked:  # the provider will not join the accounts
        identity.finish_google("c", "v", "no")
    assert unlinked.value.reason == CONFIRM

    provider.replies["accounts:sendOobCode"] = (503, {})
    with pytest.raises(IdentityError) as away:
        identity.send_email_link(ANNA)
    assert away.value.reason == UNREACHABLE
    provider.down = True
    with pytest.raises(IdentityError) as gone:
        identity.send_email_link(ANNA)
    assert gone.value.reason == UNREACHABLE and "no route" not in str(gone.value)


def test_accounts_need_a_project_and_the_sites_address_exactly_as_a_browser_states_it() -> None:
    for bad in (("", "k", SITE), (PROJECT, "", SITE)):
        with pytest.raises(ValueError, match="accounts need"):
            IdentityPlatform(*bad)
    # Requests are compared with it letter for letter: a near miss would refuse them all.
    for near_miss in (
        "http://permitnav.example",
        "https://permitnav.example/app",
        "https://permitnav.example:443",
        "https://permitnav.example?x=1",
        "https://user@permitnav.example",
        "permitnav.example",
        "",
    ):
        with pytest.raises(ValueError, match="AUTH_PUBLIC_URL"):
            IdentityPlatform(PROJECT, "k", near_miss)
    assert IdentityPlatform(PROJECT, "k", " https://PermitNav.Example/ ").public_url == SITE
    other_port = IdentityPlatform(PROJECT, "k", "https://permitnav.example:8443")
    assert other_port.public_url == f"{SITE}:8443"


# --- signed values ----------------------------------------------------------------------------


def test_a_sealed_value_cannot_be_changed_reused_elsewhere_or_kept() -> None:
    value = sealed.seal(SECRET, PENDING, {"email": ANNA}, 900, now=1000)
    assert sealed.unseal(SECRET, PENDING, value, now=1000 + 899) == {"email": ANNA, "exp": 1900}
    assert sealed.unseal(SECRET, PENDING, value, now=1000 + 900) is None  # past its time
    assert sealed.unseal(SECRET, STATE, value, now=1000) is None  # sealed for another cookie
    assert (
        sealed.unseal("another-secret-of-thirty-two-characters!", PENDING, value, now=1000) is None
    )
    body, signature = value.split(".")
    forged = sealed._b64(json.dumps({"email": "eve@example.org", "exp": 9999999999}).encode())
    assert sealed.unseal(SECRET, PENDING, f"{forged}.{signature}", now=1000) is None
    for junk in (None, "", "no-dot", "a.b.c", f"{body}.", "é.é", f"{body}.é"):  # never an error
        assert sealed.unseal(SECRET, PENDING, junk, now=1000) is None


def test_the_limiter_counts_per_key_and_forgets_after_its_window() -> None:
    clock = [0.0]
    limiter = Limiter(2, 60, now=lambda: clock[0])
    assert limiter.allow("a") and limiter.allow("a") and not limiter.allow("a")
    assert limiter.allow("b")  # someone else's count is their own
    assert limiter.full("a") and not limiter.full("b") and not limiter.full("never seen")
    assert not limiter.allow("a") and limiter.full("a")  # asking does not count
    clock[0] = 61
    assert not limiter.full("a") and limiter.allow("a")
    assert all(len(key) == 64 for key in limiter._events)  # hashes, never the address


def test_a_flood_of_made_up_keys_does_not_grow_the_memory() -> None:
    clock = [0.0]
    limiter = Limiter(1, 60, now=lambda: clock[0])
    limiter.MOST_KEYS = 50
    assert all(limiter.allow(f"k{n}") for n in range(50))
    assert not limiter.allow("one more") and len(limiter._events) == 50  # full: nothing new
    clock[0] = 61  # the old ones have aged out
    assert limiter.allow("one more") and len(limiter._events) == 1


def test_the_limiter_prunes_expired_timestamps_individually_on_forget() -> None:
    clock = [0.0]
    limiter = Limiter(5, 86400.0, now=lambda: clock[0])
    assert limiter.allow("a")
    clock[0] = 23 * 3600.0
    assert limiter.allow("a")
    # At 24h + 1s, the t=0 timestamp has expired while the t=23h timestamp is still live.
    clock[0] = 24 * 3600.0 + 1.0
    limiter.forget()
    assert [list(v) for v in limiter._events.values()] == [[23 * 3600.0]]
    # At 47h + 1s, the t=23h timestamp has expired too and the bucket is removed.
    clock[0] = 47 * 3600.0 + 1.0
    limiter.forget()
    assert limiter._events == {}


# --- accounts and sessions (database) -----------------------------------------------------------

pytest_db = pytest.mark.db


def identity_of(subject: str = "uid-anna", email: str = ANNA) -> Identity:
    return Identity("https://securetoken.google.com/p", subject, email, "password")


class Clock:
    def __init__(self) -> None:
        self.now = dt.datetime(2026, 12, 1, 12, tzinfo=dt.UTC)

    def __call__(self) -> dt.datetime:
        return self.now


@pytest_db
def test_a_session_is_stored_as_a_hash_and_ends_idle_at_thirty_days_and_on_sign_out(
    fresh_database_url: str,
) -> None:
    clock = Clock()
    accounts = Accounts(fresh_database_url, registration="open", now=clock)
    user, session = accounts.sign_in(identity_of())
    assert (user.email, user.role, user.maintainer) == (ANNA, "user", False)
    with psycopg.connect(fresh_database_url) as conn:
        stored = conn.execute("SELECT id_hash FROM user_session").fetchall()
    assert len(stored) == 1 and stored[0][0] != session and len(stored[0][0]) == 64
    assert accounts.user_for(session) == user
    assert accounts.user_for(session + "x") is None and accounts.user_for(None) is None

    clock.now += IDLE - dt.timedelta(minutes=1)  # used within the week: a week more
    assert accounts.user_for(session) == user
    clock.now += IDLE - dt.timedelta(minutes=1)
    assert accounts.user_for(session) == user
    clock.now += IDLE + dt.timedelta(minutes=1)  # a week without use
    assert accounts.user_for(session) is None

    _, kept = accounts.sign_in(identity_of())
    started = clock.now
    while clock.now - started < LONGEST - dt.timedelta(days=1):  # used every day
        clock.now += dt.timedelta(days=1)
        assert accounts.user_for(kept) == user
    clock.now += dt.timedelta(days=2)  # thirty days, whatever its use
    assert accounts.user_for(kept) is None

    _, here = accounts.sign_in(identity_of())
    _, there = accounts.sign_in(identity_of())
    accounts.sign_out(here)
    assert accounts.user_for(here) is None and accounts.user_for(there) == user
    assert accounts.sign_out_everywhere(user.id) == 1
    assert accounts.user_for(there) is None


@pytest_db
def test_one_person_is_one_account_however_they_sign_in_and_never_anothers(
    fresh_database_url: str,
) -> None:
    accounts = Accounts(fresh_database_url, registration="open")
    anna, annas = accounts.sign_in(identity_of())
    # The provider gives the same subject for the same verified address, whichever way in.
    again, _ = accounts.sign_in(Identity(identity_of().issuer, "uid-anna", ANNA, "google.com"))
    bert, berts = accounts.sign_in(identity_of("uid-bert", "bert@example.org"))
    assert again.id == anna.id and bert.id != anna.id
    assert accounts.user_for(annas) == anna and accounts.user_for(berts) == bert
    with psycopg.connect(fresh_database_url) as conn:
        assert conn.execute("SELECT count(*) FROM app_user").fetchone() == (2,)


@pytest_db
def test_while_registration_is_closed_only_listed_addresses_get_an_account(
    fresh_database_url: str,
) -> None:
    closed = Accounts(fresh_database_url, allowed=frozenset({" Anna@Example.org "}))
    assert closed.registration == "closed"
    anna, _ = closed.sign_in(identity_of())
    with pytest.raises(NotAllowed):
        closed.sign_in(identity_of("uid-bert", "bert@example.org"))
    assert closed.known(ANNA) and not closed.known("bert@example.org")
    # An account that exists keeps working when its address leaves the list.
    assert Accounts(fresh_database_url).sign_in(identity_of())[0].id == anna.id
    with pytest.raises(ValueError, match="AUTH_REGISTRATION"):
        Accounts(fresh_database_url, registration="invite")


@pytest_db
def test_the_maintainers_role_is_given_on_the_server_and_ends_the_accounts_sessions(
    fresh_database_url: str,
) -> None:
    accounts = Accounts(fresh_database_url, registration="open")
    _, session = accounts.sign_in(identity_of())
    assert accounts.set_role("nobody@example.org", "maintainer") == 0
    assert accounts.set_role(" ANNA@example.org", "maintainer") == 1
    assert accounts.user_for(session) is None  # sign in again for it to apply
    user, again = accounts.sign_in(identity_of())
    assert user.maintainer and accounts.user_for(again) == user
    with pytest.raises(ValueError, match="a role is one of"):
        accounts.set_role(ANNA, "admin")


# --- the API ------------------------------------------------------------------------------------


class Signed:
    """A site with accounts on, a scripted provider and a real database."""

    def __init__(self, database_url: str, **accounts: Any) -> None:
        self.provider = Provider()
        self.service = FakeService()
        self.auth = Auth(
            platform(self.provider),
            Accounts(database_url, **{"registration": "open", **accounts}),
            SECRET,
        )
        self.app = create_app(self.service, token=TOKEN, auth=self.auth)

    def browser(self) -> TestClient:
        return TestClient(self.app, base_url=SITE, headers={"Origin": SITE}, follow_redirects=False)

    def sign_in(self, browser: TestClient, email: str = ANNA, subject: str = "uid-anna") -> None:
        token = id_token(sub=subject, email=email)
        self.provider.replies["accounts:signInWithEmailLink"] = (200, {"idToken": token})
        assert browser.post("/auth/email/start", json={"email": email}).json() == {"sent": True}
        assert browser.post("/auth/email/finish", json={"code": "the-code-in-the-link"}).json() == {
            "signed_in": True
        }


@pytest.fixture
def site(fresh_database_url: str) -> Iterator[Signed]:
    yield Signed(fresh_database_url)


@pytest_db
def test_signing_in_by_email_link_gives_a_cookie_scripts_cannot_read(site: Signed) -> None:
    with site.browser() as browser:
        assert browser.get("/auth/config").json() == {
            "enabled": True,
            "google": True,
            "registration": "open",
            "conversations": False,
            "tokens": True,  # this test's app is built with a token beside accounts
        }
        assert browser.get("/me").status_code == 401
        started = browser.post("/auth/email/start", json={"email": " Anna@Example.org "})
        pending = started.headers["set-cookie"]
        assert PENDING in pending and "HttpOnly" in pending and "Secure" in pending
        site.provider.replies["accounts:signInWithEmailLink"] = (200, {"idToken": id_token()})
        finished = browser.post("/auth/email/finish", json={"code": "the-code-in-the-link"})
        # The address came from the browser that asked for the link, not from the request.
        assert site.provider.calls[-1][1] == {"oobCode": "the-code-in-the-link", "email": ANNA}
        cookies = finished.headers.get_list("set-cookie")
        session = next(c for c in cookies if c.startswith(f"{SESSION}="))
        for attribute in ("HttpOnly", "Secure", "SameSite=lax", "Path=/"):
            assert attribute in session
        assert "Domain" not in session  # this host only
        assert finished.json() == {"signed_in": True}  # the session is not in the body
        assert browser.get("/me").json() == {"email": ANNA, "role": "user", "recorded": False}
        # Signed in, a question needs no token.
        assert browser.post("/ask", json={"question": "Lönekrav?"}).status_code == 200
        assert browser.post("/auth/logout").json() == {"signed_out": True}
        assert browser.get("/me").status_code == 401
        assert browser.post("/ask", json={"question": "Lönekrav?"}).status_code == 401


@pytest_db
def test_a_link_opened_in_another_browser_needs_the_address_again(site: Signed) -> None:
    site.provider.replies["accounts:signInWithEmailLink"] = (200, {"idToken": id_token()})
    code = {"code": "the-code-in-the-link"}
    with site.browser() as asked, site.browser() as elsewhere:
        asked.post("/auth/email/start", json={"email": ANNA})
        nothing = elsewhere.post("/auth/email/finish", json=code)
        assert nothing.status_code == 400 and "which email address" in nothing.json()["detail"]
        typed = elsewhere.post("/auth/email/finish", json={**code, "email": ANNA})
        assert typed.json() == {"signed_in": True}
    # An address typed now wins over the one this browser last asked a link for.
    with site.browser() as browser:
        browser.post("/auth/email/start", json={"email": "bert@example.org"})
        browser.post("/auth/email/finish", json={**code, "email": ANNA})
        assert site.provider.calls[-1][1] == {"oobCode": "the-code-in-the-link", "email": ANNA}


@pytest_db
def test_the_answer_to_asking_for_a_link_says_nothing_about_anyone(fresh_database_url: str) -> None:
    site = Signed(fresh_database_url, registration="closed", allowed=frozenset({ANNA}))
    with site.browser() as browser:
        site.sign_in(browser)  # Anna has an account
    sent_before = len([c for c in site.provider.calls if c[0] == "accounts:sendOobCode"])
    with site.browser() as browser:
        known = browser.post("/auth/email/start", json={"email": ANNA})
        stranger = browser.post("/auth/email/start", json={"email": "bert@example.org"})
        site.provider.replies["accounts:sendOobCode"] = (400, {"error": {"message": "NOT_FOUND"}})
        refused = browser.post("/auth/email/start", json={"email": ANNA})
        site.provider.down = True  # the provider away: the answer is still the same
        away = browser.post("/auth/email/start", json={"email": "carl@example.org"})
        site.provider.down = False
    for answer in (known, stranger, refused, away):
        assert (answer.status_code, answer.json()) == (200, {"sent": True})
    asked = [c[1]["email"] for c in site.provider.calls if c[0] == "accounts:sendOobCode"]
    assert asked[sent_before:] == [ANNA, ANNA]  # closed: no email to someone who could not sign in
    with site.browser() as browser:  # and completing a sign-in there is refused
        berts = id_token(sub="uid-bert", email="bert@example.org")
        site.provider.replies["accounts:signInWithEmailLink"] = (200, {"idToken": berts})
        closed = browser.post(
            "/auth/email/finish", json={"code": "the-code-in-the-link", "email": "bert@example.org"}
        )
        assert closed.status_code == 403
        assert closed.json() == {"detail": "registration is not open yet"}


@pytest_db
def test_what_is_not_an_address_is_refused_in_the_same_words(fresh_database_url: str) -> None:
    site = Signed(fresh_database_url)
    with site.browser() as browser:
        for address in ("no-at-sign", "a@b", "a@b.", "a@.b", "a@b@c.se", "a b@c.se"):
            refused = browser.post("/auth/email/start", json={"email": address})
            assert refused.status_code == 422, address
            assert refused.json() == {"detail": "that is not an email address"}, address
        # Let through as before, a dot at the end included (tests/test_email_patterns.py).
        for address in ("a.b+c@mail.x-y.se", "a@b.se.", " Anna@Example.org "):
            sent = browser.post("/auth/email/start", json={"email": address})
            assert (sent.status_code, sent.json()) == (200, {"sent": True}), address


@pytest_db
def test_links_are_limited_per_address_per_client_and_in_total(fresh_database_url: str) -> None:
    def start(browser: TestClient, email: str, client: str = "198.51.100.7") -> int:
        headers = {"X-Forwarded-For": f"203.0.113.9, {client}"}  # the proxy's word is the last
        return browser.post("/auth/email/start", json={"email": email}, headers=headers).status_code

    site = Signed(fresh_database_url)
    with site.browser() as browser:
        assert [start(browser, ANNA) for _ in range(4)] == [200, 200, 200, 429]
        assert start(browser, "bert@example.org") == 200
        assert (
            browser.post("/auth/email/start", json={"email": "not an address"}).status_code == 422
        )

    site = Signed(fresh_database_url)
    site.auth.per_client = Limiter(2, 3600)
    with site.browser() as browser:  # one client, many addresses: stopped at the client
        assert [start(browser, f"a{n}@example.org") for n in range(3)] == [200, 200, 429]
        assert start(browser, "b@example.org", client="198.51.100.8") == 200

    # Made-up addresses that get no email do not use up the links everyone shares.
    site = Signed(fresh_database_url, registration="closed", allowed=frozenset({ANNA}))
    site.auth.sent = Limiter(1, 3600)
    site.auth.per_client = Limiter(1000, 3600)
    with site.browser() as browser:
        assert all(start(browser, f"junk{n}@example.org") == 200 for n in range(5))
        assert start(browser, ANNA) == 200  # the one real link still goes out
        assert [c[1]["email"] for c in site.provider.calls] == [ANNA]
        assert start(browser, "carl@example.org") == 429  # now the hour's links are used


@pytest_db
def test_a_request_from_another_site_cannot_use_or_start_a_session(site: Signed) -> None:
    with site.browser() as browser:
        site.sign_in(browser)
        evil = {"Origin": "https://evil.example"}
        silent = {"Origin": ""}
        for headers in (evil, silent):
            assert (
                browser.post("/ask", json={"question": "Lönekrav?"}, headers=headers).status_code
                == 403
            )
            assert browser.post("/auth/logout", headers=headers).status_code == 403
            assert browser.post("/auth/logout-all", headers=headers).status_code == 403
            # Nor sign this browser into an account of the other site's choosing.
            assert (
                browser.post(
                    "/auth/email/finish",
                    json={"code": "attackers-code", "email": "eve@example.org"},
                    headers=headers,
                ).status_code
                == 403
            )
            assert (
                browser.post("/auth/email/start", json={"email": ANNA}, headers=headers).status_code
                == 403
            )
        assert browser.get("/me").json()["email"] == ANNA  # still signed in, as herself
        # A token is not sent by a browser of its own accord: it needs no origin.
        assert (
            browser.post(
                "/ask", json={"question": "Lönekrav?"}, headers={**AUTH, **evil}
            ).status_code
            == 200
        )


@pytest_db
def test_one_persons_session_never_answers_for_another(site: Signed) -> None:
    with site.browser() as anna, site.browser() as bert:
        site.sign_in(anna)
        site.sign_in(bert, "bert@example.org", "uid-bert")
        assert anna.get("/me").json()["email"] == ANNA
        assert bert.get("/me").json()["email"] == "bert@example.org"
        anna.post("/auth/logout-all")
        assert anna.get("/me").status_code == 401
        assert bert.get("/me").json()["email"] == "bert@example.org"  # untouched
        # A made-up or altered cookie is nobody's session.
        bert.cookies.set(SESSION, "made-up", domain="permitnav.example")
        assert bert.get("/me").status_code == 401


@pytest_db
def test_signing_in_with_google_checks_the_round_trip_is_this_browsers(site: Signed) -> None:
    site.provider.replies["accounts:signInWithIdp"] = (
        200,
        {"idToken": id_token(firebase={"sign_in_provider": "google.com"})},
    )

    def asked(browser: TestClient) -> dict[str, str]:
        start = browser.get("/auth/google/start")
        assert start.status_code == 302
        return dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(start.headers["location"]).query))

    def back(browser: TestClient, state: str) -> str:
        reply = browser.get("/auth/google/callback", params={"code": "c", "state": state})
        assert reply.status_code == 303
        return reply.headers["location"]

    with site.browser() as browser:
        query = asked(browser)
        site.provider.replies["google-token"] = (200, {"id_token": googles_token(query["nonce"])})
        # A reply with another state, or to a browser that started nothing, signs nobody in.
        assert back(browser, "another") == "/?signin=refused"
        assert browser.get("/me").status_code == 401
        with site.browser() as other:
            assert back(other, query["state"]) == "/?signin=refused"
        # Nor does a state that is not even text a comparison accepts: refused, not an error.
        query = asked(browser)
        assert back(browser, "é") == "/?signin=refused"
        # Google's token answers another request than this browser's: refused.
        query = asked(browser)
        site.provider.replies["google-token"] = (200, {"id_token": googles_token("someone-elses")})
        assert back(browser, query["state"]) == "/?signin=refused"

        query = asked(browser)
        site.provider.replies["google-token"] = (200, {"id_token": googles_token(query["nonce"])})
        assert back(browser, query["state"]) == "/?signin=ok"
        assert browser.get("/me").json()["email"] == ANNA
        # The verifier sent to Google is the one whose hash was in the address: never in the page.
        exchange = dict(urllib.parse.parse_qsl(site.provider.calls[-2][1]))
        hashed = hashlib.sha256(exchange["code_verifier"].encode()).digest()
        assert sealed._b64(hashed) == query["code_challenge"]


@pytest_db
def test_while_registration_is_closed_google_makes_no_account_for_a_stranger(
    fresh_database_url: str,
) -> None:
    site = Signed(fresh_database_url, registration="closed", allowed=frozenset({ANNA}))
    with site.browser() as browser:
        start = browser.get("/auth/google/start")
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(start.headers["location"]).query))
        stranger = googles_token(query["nonce"], "bert@example.org")
        site.provider.replies["google-token"] = (200, {"id_token": stranger})
        back = browser.get("/auth/google/callback", params={"code": "c", "state": query["state"]})
        assert back.headers["location"] == "/?signin=closed"
        assert "accounts:signInWithIdp" not in [name for name, _ in site.provider.calls]
        assert browser.get("/me").status_code == 401


@pytest_db
def test_the_database_away_is_said_plainly_and_logged_by_type(site: Signed, caplog) -> None:
    with site.browser() as browser:
        site.sign_in(browser)

        def away():
            raise psycopg.OperationalError("connection to server failed: password=hunter2")

        site.auth.accounts._connect = away
        for answer in (browser.get("/me"), browser.post("/ask", json={"question": "Lönekrav?"})):
            assert (answer.status_code, answer.json()) == (503, {"detail": "try again in a moment"})
    assert "session not looked up: OperationalError" in caplog.messages
    assert "hunter2" not in caplog.text and "Traceback" not in caplog.text


def test_addresses_that_carry_a_one_time_code_stay_out_of_the_access_log() -> None:
    import logging

    from permitnav.auth.routes import _NoCodeLines

    def line(path: str) -> logging.LogRecord:
        args = ("203.0.113.9:1", "GET", path, "1.1", 200)
        return logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "%s", args, None)

    quiet = _NoCodeLines()
    assert not quiet.filter(line("/auth/email/finish?apiKey=k&oobCode=THE-CODE&mode=signIn"))
    assert not quiet.filter(line("/auth/google/callback?code=THE-CODE&state=s"))
    assert quiet.filter(line("/auth/config")) and quiet.filter(line("/ask"))
    with open("deploy/Caddyfile", encoding="utf-8") as f:
        caddy = f.read()
    assert "@sign_in_codes path /auth/email/finish /auth/google/callback" in caddy
    assert "log_skip @sign_in_codes" in caddy


@pytest_db
def test_a_signed_in_maintainer_is_recorded_as_the_token_was(site: Signed) -> None:
    with site.browser() as browser:
        site.sign_in(browser)
        assert site.auth.accounts.set_role(ANNA, "maintainer") == 1
        assert browser.get("/me").status_code == 401  # signed out by the change
        site.auth.per_address = Limiter(10, 3600)
        site.sign_in(browser)
        assert browser.get("/me").json() == {"email": ANNA, "role": "maintainer", "recorded": True}
        assert browser.get("/auth-check").json() == {"ok": True, "recorded": True}
        assert browser.post("/ask", json={"question": "Lönekrav?"}).json()["recorded"] is True


def test_the_server_says_who_runs_it_once_that_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """For the privacy notice: the operator's to state, in the environment, never in the code."""
    with TestClient(create_app(FakeService(), token=TOKEN), base_url=SITE) as c:
        assert c.get("/auth/config").json() == {"enabled": False}
    monkeypatch.setenv("OPERATOR_NAME", " Example AB ")
    monkeypatch.setenv("OPERATOR_CONTACT", "privacy@example.org")
    said = {"name": "Example AB", "contact": "privacy@example.org"}
    with TestClient(create_app(FakeService(), token=TOKEN), base_url=SITE) as c:
        assert c.get("/auth/config").json() == {
            "enabled": False,
            "operator": said,
        }  # no token needed
    monkeypatch.setenv("OPERATOR_CONTACT", " ")
    monkeypatch.setenv("OPERATOR_POLICY", "https://example.org/privacy")
    with TestClient(create_app(FakeService(), token=TOKEN), base_url=SITE) as c:
        assert c.get("/auth/config").json()["operator"] == {
            "name": "Example AB",
            "policy": "https://example.org/privacy",
        }


def test_with_accounts_off_the_api_is_what_it_was() -> None:
    with TestClient(create_app(FakeService(), token=TOKEN), base_url=SITE) as c:
        assert c.get("/auth/config").json() == {"enabled": False}
        for path in ("/auth/email/start", "/auth/email/finish", "/auth/logout", "/auth/logout-all"):
            assert c.post(path, json={}).status_code == 404
        assert c.get("/me").status_code == 404 and c.get("/auth/google/start").status_code == 404
        c.cookies.set(SESSION, "anything", domain="permitnav.example")
        assert (
            c.post("/ask", json={"question": "Lönekrav?"}).status_code == 401
        )  # a cookie is nothing
        assert c.post("/ask", json={"question": "Lönekrav?"}, headers=AUTH).status_code == 200


def test_a_half_configured_setup_stops_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    from permitnav.auth import routes

    assert routes.from_environment() is None  # off
    monkeypatch.setenv("AUTH_ENABLED", "yes")
    with pytest.raises(RuntimeError, match="AUTH_ENABLED must be"):
        routes.from_environment()
    monkeypatch.setenv("AUTH_ENABLED", "1")
    with pytest.raises(RuntimeError, match="IDENTITY_PROJECT_ID is not"):
        routes.from_environment()
    for name, value in (
        ("IDENTITY_PROJECT_ID", PROJECT),
        ("IDENTITY_API_KEY", "k"),
        ("AUTH_PUBLIC_URL", SITE),
        ("AUTH_SECRET", "too short"),
    ):
        monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="AUTH_SECRET must be at least"):
        routes.from_environment()
    monkeypatch.setenv("AUTH_SECRET", SECRET)
    auth = routes.from_environment()
    assert auth is not None and auth.accounts.registration == "closed" and not auth.identity.google
