"""Google Cloud Identity Platform, called from the server only (its REST API; no SDK in the
page, so the browser never holds one of its tokens).

Two ways in, both ending in the provider's signed ID token, which is checked here before
anything is believed:
- a link sent to an email address (`send_email_link`, then `finish_email_link` with the
  code from the link and the address it was sent to);
- a Google account (`google_authorize_url`, then `finish_google` with the code Google sends
  back: exchanged for Google's own token, which the provider turns into its ID token).

One account per email address is the provider's setting: signing in the other way with the
same verified address reaches the same account (the same `subject`).

Every failure is an `IdentityError` with one of a few fixed reasons: a provider's message
can repeat an email address, and does not belong in a log or on a page.
"""

from __future__ import annotations

import hmac
import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import certifi

from permitnav.textless import (
    Misconfigured,
    plain,  # its message is fixed wording: kept in logs
)

TOOLKIT = "https://identitytoolkit.googleapis.com/v1"
GOOGLE_AUTHORIZE = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN = "https://oauth2.googleapis.com/token"  # noqa: S105  (an address, not a secret)
# The provider's signing certificates, by key id (Firebase's documented location).
CERTIFICATES = (
    "https://www.googleapis.com/robot/v1/metadata/x509/securetoken@system.gserviceaccount.com"
)
ISSUER = "https://securetoken.google.com/{project}"
LEEWAY_S = 30  # clocks differ a little

# What can go wrong, in words that say nothing about the person.
REFUSED = "the sign-in was refused"  # a wrong, used or expired code; a refused exchange
UNVERIFIED = "the email address is not verified"
CONFIRM = "sign in with the email link first"  # the provider will not link an unverified address
UNREACHABLE = "the identity provider could not be reached"
BAD_TOKEN = "the identity token was not accepted"  # noqa: S105
NOT_ADMITTED = "registration is not open yet"  # refused before the provider made an account
NOT_PERMITTED = "the server may not remove accounts at the identity provider"
NOT_REMOVED = "the identity provider did not remove the account"  # with the status it gave
# Asked to remove an account and no answer came (or a failure of its own): it may have.
UNCONFIRMED = "the identity provider did not say whether it removed the account"

# Where a server on Google Cloud asks for its own short-lived credential (by address: no
# name to look up). Removing an account needs one: the API key alone may not.
METADATA_TOKEN = "http://169.254.169.254/computeMetadata/v1/instance/service-accounts/default/token"  # noqa: S105


@plain
class IdentityError(Exception):
    """A sign-in that did not happen. `reason` is one of the fixed wordings above."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Identity:
    """A person as the provider vouches for them."""

    issuer: str
    subject: str  # the provider's id for the person: the same whichever way they sign in
    email: str
    provider: str  # how they signed in this time: "password" (email link) or "google.com"


# (url, body or None for a GET, headers) -> (status, response headers, body)
Fetch = Callable[[str, bytes | None, dict[str, str]], tuple[int, dict[str, str], bytes]]


def _fetch(
    url: str, body: bytes | None, headers: dict[str, str]
) -> tuple[int, dict[str, str], bytes]:
    request = urllib.request.Request(url, data=body, headers=headers)  # noqa: S310  (https, or the machine's own metadata address)
    context = ssl.create_default_context(cafile=certifi.where())
    try:
        with urllib.request.urlopen(request, timeout=15, context=context) as response:  # noqa: S310
            return response.status, dict(response.headers.items()), response.read()
    except urllib.error.HTTPError as error:
        return error.code, dict(error.headers.items()), error.read()


class IdentityPlatform:
    def __init__(
        self,
        project_id: str,
        api_key: str,
        public_url: str,
        google_client_id: str = "",
        google_client_secret: str = "",
        fetch: Fetch = _fetch,
        now: Callable[[], float] = time.time,
        credential: Callable[[], str] | None = None,
    ) -> None:
        """`credential`: gives the server's own access token for the provider's admin calls
        (removing an account); by default the one Google Cloud gives the machine it runs on."""
        if not project_id or not api_key:
            raise ValueError("accounts need a project id and an API key")
        self.project_id = project_id
        self.issuer = ISSUER.format(project=project_id)
        self.public_url = site_origin(public_url)
        self._api_key = api_key
        self._google_id = google_client_id
        self._google_secret = google_client_secret
        self._fetch = fetch
        self._now = now
        self._credential = credential or self._machine_credential
        self._machine: tuple[str, float] = ("", 0.0)  # the machine's credential, and until when
        self._certificates: dict[str, str] = {}
        self._certificates_until = 0.0

    @property
    def google(self) -> bool:
        """Whether signing in with a Google account is set up."""
        return bool(self._google_id and self._google_secret)

    # --- a link by email ---------------------------------------------------------------

    def send_email_link(self, email: str) -> None:
        """Have the provider email a sign-in link that leads back to our own page."""
        self._toolkit(
            "accounts:sendOobCode",
            {
                "requestType": "EMAIL_SIGNIN",
                "email": email,
                "continueUrl": f"{self.public_url}/auth/email/finish",
                "canHandleCodeInApp": True,
            },
        )

    def finish_email_link(self, email: str, code: str) -> Identity:
        """Complete a sign-in from the code in the link and the address it was sent to."""
        reply = self._toolkit("accounts:signInWithEmailLink", {"oobCode": code, "email": email})
        return self.verify(str(reply.get("idToken") or ""))

    # --- a Google account --------------------------------------------------------------

    def google_authorize_url(self, state: str, nonce: str, challenge: str) -> str:
        query = {
            "client_id": self._google_id,
            "redirect_uri": f"{self.public_url}/auth/google/callback",
            "response_type": "code",
            "scope": "openid email",
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "prompt": "select_account",
        }
        return f"{GOOGLE_AUTHORIZE}?{urllib.parse.urlencode(query)}"

    def finish_google(
        self,
        code: str,
        verifier: str,
        nonce: str,
        admit: Callable[[str], bool] | None = None,
    ) -> Identity:
        """Exchange Google's code (with the verifier only this server knows) for Google's
        token, and that for the provider's. `nonce`: the value sent with the request this
        answers, which Google's token must repeat. `admit`: asked with the address before
        the provider is told of the person, so that someone who may not register is not
        given an account there either."""
        form = urllib.parse.urlencode(
            {
                "code": code,
                "client_id": self._google_id,
                "client_secret": self._google_secret,
                "redirect_uri": f"{self.public_url}/auth/google/callback",
                "grant_type": "authorization_code",
                "code_verifier": verifier,
            }
        ).encode()
        google = self._json(GOOGLE_TOKEN, form, "application/x-www-form-urlencoded")
        google_token = str(google.get("id_token") or "")
        if not google_token:
            raise IdentityError(REFUSED)
        # Read, not verified: it came straight from Google over TLS, and the provider
        # verifies it next. What is checked here is that it answers OUR request.
        try:
            import jwt

            said = jwt.decode(google_token, options={"verify_signature": False})
        except Exception:
            raise IdentityError(REFUSED) from None
        if not hmac.compare_digest(str(said.get("nonce") or "").encode(), nonce.encode()):
            raise IdentityError(REFUSED)
        if admit is not None and not admit(str(said.get("email") or "").strip().lower()):
            raise IdentityError(NOT_ADMITTED)
        reply = self._toolkit(
            "accounts:signInWithIdp",
            {
                "postBody": urllib.parse.urlencode(
                    {"id_token": google_token, "providerId": "google.com"}
                ),
                "requestUri": self.public_url,
                "returnSecureToken": True,
                "returnIdpCredential": False,
            },
        )
        if reply.get("needConfirmation"):
            # An account with this address exists and Google does not vouch for the address:
            # the provider will not join them, and neither do we.
            raise IdentityError(CONFIRM)
        return self.verify(str(reply.get("idToken") or ""))

    # --- the provider's signed token -----------------------------------------------------

    def verify(self, token: str) -> Identity:
        """Check the provider's ID token (signature, issuer, audience, times) and that it
        vouches for the email address."""
        import jwt

        try:
            key_id = jwt.get_unverified_header(token).get("kid")
            certificate = self._certificate(str(key_id or ""))
            from cryptography import x509

            public_key = x509.load_pem_x509_certificate(certificate.encode()).public_key()
            claims = jwt.decode(
                token,
                key=public_key,  # pyright: ignore[reportArgumentType]
                algorithms=["RS256"],  # never the token's own choice
                audience=self.project_id,
                issuer=self.issuer,
                leeway=LEEWAY_S,
                options={"require": ["exp", "iat", "aud", "iss", "sub"]},
            )
        except IdentityError:
            raise
        except Exception:  # an invalid token of any kind: jwt's errors, a malformed certificate
            raise IdentityError(BAD_TOKEN) from None
        subject, email = claims.get("sub"), claims.get("email")
        auth_time = claims.get("auth_time")
        if not isinstance(subject, str) or not subject or not isinstance(email, str) or not email:
            raise IdentityError(BAD_TOKEN)
        if not isinstance(auth_time, int | float) or auth_time > self._now() + LEEWAY_S:
            raise IdentityError(BAD_TOKEN)
        if claims.get("email_verified") is not True:
            raise IdentityError(UNVERIFIED)
        provider = (claims.get("firebase") or {}).get("sign_in_provider")
        return Identity(self.issuer, subject, email.strip().lower(), str(provider or ""))

    def _certificate(self, key_id: str) -> str:
        if key_id not in self._certificates or self._now() >= self._certificates_until:
            status, headers, body = self._call(CERTIFICATES, None, {})
            if status != 200:
                raise IdentityError(UNREACHABLE)
            try:
                found = json.loads(body)
            except ValueError:
                raise IdentityError(UNREACHABLE) from None
            self._certificates = {str(k): str(v) for k, v in found.items()}
            self._certificates_until = self._now() + _max_age(headers)
        if key_id not in self._certificates:
            raise IdentityError(BAD_TOKEN)  # signed with a key the provider does not publish
        return self._certificates[key_id]

    # --- removing an account -------------------------------------------------------------

    def delete_account(self, issuer: str, subject: str) -> None:
        """Remove a person's account here at the provider, which holds their email address.
        Already gone counts as removed, so it can be asked again after a failure. An account
        another provider vouched for (a test's) is not ours to remove and is left alone.

        Raises IdentityError when the account may still be there. Its reason tells two
        cases apart, because what must happen next differs: `UNCONFIRMED` when the request
        was sent and no clear answer came (the account may or may not be gone), and any
        other reason when the provider certainly did not remove it."""
        if issuer != self.issuer:
            return
        token = self._credential()  # not got: nothing was asked, nothing was removed
        try:
            project = urllib.parse.quote(self.project_id, safe="")
            status, _, raw = self._call(
                f"{TOOLKIT}/projects/{project}/accounts:delete",
                json.dumps({"localId": subject}).encode(),
                {"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            )
        except IdentityError:
            raise IdentityError(UNCONFIRMED) from None  # sent, and the reply never came
        if status == 200 or (status == 400 and b"USER_NOT_FOUND" in raw):
            return
        if status in (401, 403):
            raise IdentityError(NOT_PERMITTED)
        if status >= 500:
            raise IdentityError(UNCONFIRMED)
        # A wrong project, a limit, a request it did not understand: the status says which,
        # and says nothing of the person.
        raise IdentityError(f"{NOT_REMOVED} (HTTP {status})")

    def prepare_removal(self) -> None:
        """Get the server's credential for removing accounts now, before anything is
        deleted or any database row is held: if it cannot be got, nothing has happened
        yet (IdentityError), and when it can, removing does not wait for it."""
        self._credential()

    def _machine_credential(self) -> str:
        token, until = self._machine
        if token and self._now() < until:
            return token
        status, _, raw = self._call(METADATA_TOKEN, None, {"Metadata-Flavor": "Google"})
        try:
            reply = json.loads(raw) if status == 200 else {}
            token = reply.get("access_token")
            lasts = float(reply.get("expires_in", 0))
        except (ValueError, AttributeError, TypeError):
            token, lasts = None, 0.0
        if not isinstance(token, str) or not token:
            raise IdentityError(UNREACHABLE)
        self._machine = (token, self._now() + max(0.0, lasts - 120.0))  # not used to its end
        return token

    # --- calls ---------------------------------------------------------------------------

    def _toolkit(self, method: str, body: dict[str, Any]) -> dict[str, Any]:
        url = f"{TOOLKIT}/{method}?{urllib.parse.urlencode({'key': self._api_key})}"
        return self._json(url, json.dumps(body).encode(), "application/json")

    def _json(self, url: str, body: bytes, content_type: str) -> dict[str, Any]:
        status, _, raw = self._call(url, body, {"Content-Type": content_type})
        if status >= 500:
            raise IdentityError(UNREACHABLE)
        if status != 200:
            raise IdentityError(REFUSED)  # the provider's message stays with the provider
        try:
            reply = json.loads(raw)
        except ValueError:
            raise IdentityError(UNREACHABLE) from None
        if not isinstance(reply, dict):
            raise IdentityError(UNREACHABLE)
        return reply

    def _call(
        self, url: str, body: bytes | None, headers: dict[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        try:
            return self._fetch(url, body, headers)
        except IdentityError:
            raise
        except Exception:  # a timeout, a dropped connection, no route
            raise IdentityError(UNREACHABLE) from None


def site_origin(public_url: str) -> str:
    """The site's origin as a browser states it (`https://host`, lower case, no path, no
    default port), from the configured address; anything else stops the start, because
    requests are compared with it letter for letter and a near miss would refuse them all."""
    parts = urllib.parse.urlsplit(public_url.strip())
    bare = not (parts.path.strip("/") or parts.query or parts.fragment or parts.username)
    if parts.scheme != "https" or not parts.hostname or not bare or parts.port == 443:
        raise Misconfigured(
            "AUTH_PUBLIC_URL must be the site's https address alone, like https://example.org"
        )
    port = f":{parts.port}" if parts.port else ""
    return f"https://{parts.hostname.lower()}{port}"


def _max_age(headers: dict[str, str]) -> float:
    """How long the provider says its certificates may be kept (Cache-Control: max-age);
    an hour when it does not say, never less than a minute."""
    control = next((v for k, v in headers.items() if k.lower() == "cache-control"), "")
    for part in control.split(","):
        name, _, value = part.strip().partition("=")
        if name.lower() == "max-age" and value.isdigit():
            return max(60.0, float(value))
    return 3600.0
