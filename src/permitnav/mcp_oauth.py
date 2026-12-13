"""Signing an assistant in to PermitNav for MCP: OAuth 2.1 as the MCP authorization spec
asks of an HTTP server, with PermitNav as its own authorization server and the site's own
sign-in (email link or Google) as the way a person is known. With it, a person's MCP
questions are theirs: their daily questions, their limits, as on the site.

The routes:
- `/.well-known/oauth-protected-resource/mcp` (RFC 9728): `/mcp` is a resource of this
  site's authorization server. A 401 from `/mcp` points to it.
- `/.well-known/oauth-authorization-server` (RFC 8414), `/register` (RFC 7591, dynamic
  client registration), `/authorize`, `/token`: the SDK's handlers (they check PKCE, the
  redirect address and the client), over `Grants` below.
- `/oauth/consent`: where `/authorize` sends the person. Signed in on the site in this
  browser, they see which assistant asks and allow it or not; not signed in, they are asked
  to sign in first.

Nothing is stored that the site did not store already. A client's registration is its id:
its metadata signed (a confidential client's secret is derived from the id, never written
anywhere). An authorization code lives in this process's memory for five minutes and is
used once. The tokens are signed values that name the browser session that allowed them,
by its stored hash: the token is no use as a cookie, it ends when that session ends
(signing out there, signing out everywhere, deleting the account), and using it keeps the
session alive as visiting the site does (at most thirty days from the sign-in). Each token
is for `/mcp` on this site alone (RFC 8707: its audience is checked).
"""

from __future__ import annotations

import hashlib
import hmac
import html
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import anyio
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    IdentityAssertionParams,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.routes import (
    build_resource_metadata_url,
    create_auth_routes,
    create_protected_resource_routes,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl, ConfigDict, TypeAdapter, ValidationError

from permitnav.auth import sealed
from permitnav.auth.routes import SESSION, Auth
from permitnav.auth.sessions import User, _hash

log = logging.getLogger(__name__)

SCOPE = "mcp"
CONSENT_PATH = "/oauth/consent"
ACCESS_TTL = 3600  # an hour; refreshed while the session lasts
REFRESH_TTL = 30 * 86400  # never past the session's own thirty days, which is checked
CODE_TTL = 300
CONSENT_TTL = 600  # time to sign in and allow
CLIENT_TTL = 5 * 365 * 86400
MAX_CLIENT_CHARS = 3000  # a registration is carried in its id: kept to a sensible size
MAX_REDIRECTS = 5
MAX_CODES = 1000  # codes waiting at once; more, and the oldest go
# What each signed value is for: one sealed for another purpose is no good here.
CLIENT, CONSENT, ACCESS, REFRESH, CLIENT_SECRET = (
    "mcp-client",
    "mcp-consent",
    "mcp-access",
    "mcp-refresh",
    "mcp-client-secret",
)
NEVER_SCHEMES = frozenset({"javascript", "data", "file", "vbscript", "blob", "about"})
APP_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*")
LOOPBACK = frozenset({"localhost", "127.0.0.1", "::1", "[::1]"})


# An address as given, without the "/" pydantic adds to one with no path: an issuer is
# compared with what the resource's metadata names as its server character for character
# (RFC 8414), so "https://site" must stay "https://site".
_URL = TypeAdapter(AnyHttpUrl, config=ConfigDict(url_preserve_empty_path=True))


def url(text: str) -> AnyHttpUrl:
    return _URL.validate_python(text)


def _redirect_allowed(uri: str) -> bool:
    """https anywhere; http only to this computer (a desktop client's own listener); an
    app's own scheme (cursor://, vscode://) as OAuth for native apps allows."""
    parsed = urlparse(uri)
    scheme = parsed.scheme.lower()
    if scheme == "https":
        return bool(parsed.netloc)
    if scheme == "http":
        return (parsed.hostname or "") in LOOPBACK
    return bool(APP_SCHEME.fullmatch(scheme)) and scheme not in NEVER_SCHEMES


class Grants:
    """The authorization server's state, such as it is (the SDK's provider interface)."""

    def __init__(self, auth: Auth, now: Callable[[], float] = time.time) -> None:
        self.auth = auth
        self.resource = f"{auth.origin}/mcp"
        self._now = now
        self._codes: dict[str, tuple[AuthorizationCode, str]] = {}  # code -> (code, session)
        self._lock = threading.Lock()

    # --- clients ----------------------------------------------------------------------

    def _secret_of(self, client_id: str) -> str:
        return hmac.new(
            self.auth.secret.encode(), f"{CLIENT_SECRET}.{client_id}".encode(), hashlib.sha256
        ).hexdigest()

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        payload = sealed.unseal(self.auth.secret, CLIENT, client_id, self._now())
        if payload is None:
            return None
        payload.pop("exp", None)
        confidential = payload.get("token_endpoint_auth_method") not in (None, "none")
        try:
            return OAuthClientInformationFull.model_validate(
                {
                    **payload,
                    "client_id": client_id,
                    "client_secret": self._secret_of(client_id) if confidential else None,
                    "client_secret_expires_at": 0 if confidential else None,
                }
            )
        except ValidationError:
            return None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        """Registration stores nothing: the id the client is given is its metadata,
        signed, and a confidential client's secret is derived from that id. (The SDK's
        handler returns this same object, with the id and secret set here.)"""
        uris = [str(u) for u in client_info.redirect_uris or []]
        if not uris or len(uris) > MAX_REDIRECTS or not all(map(_redirect_allowed, uris)):
            raise RegistrationError(
                "invalid_redirect_uri",
                "redirect_uris: 1 to 5 addresses, https or http to localhost or an app's scheme",
            )
        kept = client_info.model_dump(
            mode="json",
            exclude={
                "client_id",
                "client_secret",
                "client_id_issued_at",
                "client_secret_expires_at",
            },
            exclude_none=True,
        )
        client_id = sealed.seal(self.auth.secret, CLIENT, kept, CLIENT_TTL, self._now())
        if len(client_id) > MAX_CLIENT_CHARS:
            raise RegistrationError("invalid_client_metadata", "the registration is too large")
        client_info.client_id = client_id
        if client_info.token_endpoint_auth_method not in (None, "none"):
            client_info.client_secret = self._secret_of(client_id)
            client_info.client_secret_expires_at = 0

    # --- the person's consent -------------------------------------------------------------

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if params.resource is not None and params.resource.rstrip("/") != self.resource:
            raise AuthorizeError("invalid_target", f"tokens here are for {self.resource}")
        asked = {
            "cid": client.client_id,
            "uri": str(params.redirect_uri),
            "explicit": params.redirect_uri_provided_explicitly,
            "challenge": params.code_challenge,
            "state": params.state,
            "scopes": params.scopes or [SCOPE],
        }
        request = sealed.seal(self.auth.secret, CONSENT, asked, CONSENT_TTL, self._now())
        return f"{self.auth.origin}{CONSENT_PATH}?{urlencode({'request': request})}"

    def asked(self, request: str | None) -> dict[str, Any] | None:
        return sealed.unseal(self.auth.secret, CONSENT, request, self._now())

    def allow(self, asked: dict[str, Any], session: str) -> str:
        """A code for what was asked, for the session that allowed it: the address to
        send the person back to."""
        code = secrets.token_urlsafe(32)  # 256 bits
        made = AuthorizationCode(
            code=code,
            scopes=asked["scopes"],
            expires_at=self._now() + CODE_TTL,
            client_id=asked["cid"],
            code_challenge=asked["challenge"],
            redirect_uri=asked["uri"],
            redirect_uri_provided_explicitly=asked["explicit"],
            resource=self.resource,
        )
        with self._lock:
            now = self._now()
            for old in [c for c, (m, _) in self._codes.items() if m.expires_at <= now]:
                del self._codes[old]
            while len(self._codes) >= MAX_CODES:
                del self._codes[next(iter(self._codes))]
            self._codes[code] = (made, _hash(session))
        return construct_redirect_uri(asked["uri"], code=code, state=asked["state"])

    @staticmethod
    def refuse(asked: dict[str, Any]) -> str:
        return construct_redirect_uri(
            asked["uri"],
            error="access_denied",
            error_description="the person did not allow it",
            state=asked["state"],
        )

    # --- tokens -----------------------------------------------------------------------

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        with self._lock:
            found = self._codes.get(authorization_code)
        if found is None or found[0].client_id != client.client_id:
            return None
        return found[0]

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        with self._lock:  # used once: the second exchange finds nothing
            found = self._codes.pop(authorization_code.code, None)
        if found is None or found[0].client_id != client.client_id:
            raise TokenError("invalid_grant", "the code was used or has expired")
        return self._tokens(found[1], client.client_id or "")

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        payload = sealed.unseal(self.auth.secret, REFRESH, refresh_token, self._now())
        if payload is None or payload.get("cid") != client.client_id:
            return None
        if payload.get("aud") != self.resource:
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=payload["cid"],
            scopes=[SCOPE],
            expires_at=payload["exp"],
            resource=self.resource,
        )

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        payload = sealed.unseal(self.auth.secret, REFRESH, refresh_token.token, self._now())
        if payload is None:
            raise TokenError("invalid_grant", "the refresh token has expired")
        user = await anyio.to_thread.run_sync(self._user_of_session, payload["sh"])
        if user is None:  # signed out there, or the account is gone
            raise TokenError("invalid_grant", "the sign-in this was allowed from has ended")
        return self._tokens(payload["sh"], client.client_id or "")

    async def load_access_token(self, token: str) -> AccessToken | None:
        payload = self._access(token)
        if payload is None:
            return None
        return AccessToken(
            token=token,
            client_id=payload["cid"],
            scopes=[SCOPE],
            expires_at=payload["exp"],
            resource=self.resource,
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        """Not offered (nothing is stored to revoke): a token ends with its session."""

    async def exchange_identity_assertion(
        self, client: OAuthClientInformationFull, params: IdentityAssertionParams
    ) -> OAuthToken:
        """Enterprise identity assertions (SEP-990): not offered, nor advertised."""
        raise TokenError("unsupported_grant_type", "not offered here")

    def _tokens(self, session: str, client_id: str) -> OAuthToken:
        """`session`: the stored hash of the session that allowed it."""
        claims = {"sh": session, "cid": client_id, "aud": self.resource}
        now = self._now()
        return OAuthToken(
            access_token=sealed.seal(self.auth.secret, ACCESS, claims, ACCESS_TTL, now),
            token_type="Bearer",
            expires_in=ACCESS_TTL,
            scope=SCOPE,
            refresh_token=sealed.seal(self.auth.secret, REFRESH, claims, REFRESH_TTL, now),
        )

    def _access(self, token: str) -> dict[str, Any] | None:
        payload = sealed.unseal(self.auth.secret, ACCESS, token, self._now())
        if payload is None or payload.get("aud") != self.resource:  # RFC 8707: for us only
            return None
        return payload

    def _user_of_session(self, session_hash: str) -> User | None:
        if self.auth.paused():
            raise HTTPException(status_code=503, detail="try again in a moment")
        return self.auth.accounts.user_for_hash(session_hash)

    def user(self, token: str) -> User | None:
        """Whose access token this is, while the session it names lasts; None for any
        other value (another site's token, an expired one, one for another purpose)."""
        payload = self._access(token)
        if payload is None:
            return None
        return self._user_of_session(str(payload.get("sh", "")))

    def challenge(self, invalid: bool = False) -> str:
        """The WWW-Authenticate header of a 401 from /mcp: where to learn how to sign in."""
        said = f'Bearer resource_metadata="{build_resource_metadata_url(url(self.resource))}"'
        return f'{said}, error="invalid_token"' if invalid else said


# --- the routes --------------------------------------------------------------------------

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">{head}
<title>{title} · PermitNav</title></head>
<body><main><h1>{title}</h1>{body}</main></body></html>"""
NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def _page(title: str, body: str, status: int = 200, head: str = "") -> HTMLResponse:
    return HTMLResponse(
        PAGE.format(title=html.escape(title), body=body, head=head), status, NO_STORE
    )


def _back(to: str) -> HTMLResponse:
    """Back to the assistant. Not a redirect: the site's Content-Security-Policy
    (form-action 'self') stops a form's redirect to another site, not a page that moves on."""
    where = html.escape(to, quote=True)
    return _page(
        "Returning to your assistant",
        f'<p><a href="{where}">Continue</a> if nothing happens.</p>',
        head=f'\n<meta http-equiv="refresh" content="0;url={where}">',
    )


def add_routes(app: FastAPI, grants: Grants) -> None:
    auth = grants.auth
    issuer = url(auth.origin)
    routes = [
        *create_protected_resource_routes(
            resource_url=url(grants.resource),
            authorization_servers=[issuer],
            scopes_supported=[SCOPE],
            resource_name="PermitNav",
        ),
        *create_auth_routes(
            grants,
            issuer_url=issuer,
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]
            ),
            revocation_options=RevocationOptions(enabled=False),
        ),
    ]
    app.router.routes.extend(routes)

    def expired() -> HTMLResponse:
        return _page(
            "This request has expired",
            "<p>Start again from your assistant: connect PermitNav once more.</p>",
            400,
        )

    async def described(asked: dict[str, Any]) -> tuple[str, str]:
        client = await grants.get_client(asked["cid"])
        name = (client.client_name if client else None) or "An assistant"
        return html.escape(name[:80]), html.escape(urlparse(asked["uri"]).netloc or asked["uri"])

    @app.get(CONSENT_PATH, include_in_schema=False)
    async def consent_page(http: Request, request: str = "") -> HTMLResponse:
        asked = grants.asked(request)
        if asked is None:
            return expired()
        name, back_to = await described(asked)
        user = await anyio.to_thread.run_sync(auth.user, http)
        if user is None:
            return _page(
                "Sign in to PermitNav first",
                f"<p><b>{name}</b> asks to use PermitNav for you.</p>"
                '<p><a href="/" target="_blank" rel="noopener">Sign in to PermitNav</a>'
                " in a new tab, then come back here.</p>"
                f'<p><a href="{CONSENT_PATH}?{urlencode({"request": request})}">'
                "I have signed in: continue</a></p>",
            )
        field = html.escape(request, quote=True)
        return _page(
            "Allow an assistant to use PermitNav?",
            f"<p><b>{name}</b> (returning to {back_to}) asks to use PermitNav as"
            f" <b>{html.escape(user.email)}</b>.</p>"
            "<p>It will be able to search PermitNav's sources and ask PermitNav questions, which"
            " count against your questions for the day. Nothing it asks is kept with your"
            " conversations.</p>"
            "<p>Signing out of PermitNav in this browser, or everywhere, ends its access.</p>"
            f'<form method="post" action="{CONSENT_PATH}">'
            f'<input type="hidden" name="request" value="{field}">'
            '<button type="submit" name="decision" value="allow">Allow</button> '
            '<button type="submit" name="decision" value="deny">Do not allow</button>'
            "</form>"
            "<p>PermitNav is not legal advice.</p>",
        )

    @app.post(CONSENT_PATH, include_in_schema=False)
    async def consent(http: Request) -> HTMLResponse:
        auth.same_origin(http)  # our own page's form, never another site's
        form = parse_qs((await http.body()).decode("utf-8", "replace"), max_num_fields=4)
        asked = grants.asked((form.get("request") or [""])[0])
        if asked is None:
            return expired()
        if (form.get("decision") or [""])[0] != "allow":
            return _back(grants.refuse(asked))
        session = http.cookies.get(SESSION)
        user = await anyio.to_thread.run_sync(auth.user, http)
        if user is None or not session:
            raise HTTPException(status_code=401, detail="not signed in")
        return _back(grants.allow(asked, session))
