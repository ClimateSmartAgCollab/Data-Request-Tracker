"""Django SMTP email backend that logs in with OAuth2 (SASL XOAUTH2).

An option on top of the default password login (EMAIL_AUTH_METHOD=xoauth2),
for SMTP servers that only accept OAuth2 access tokens, such as Microsoft 365.
The backend gets a token from any OAuth2 token endpoint with the client
credentials grant and presents it with `AUTH XOAUTH2`. Everything else
(TLS/SSL, timeouts, connection reuse, fail_silently) is Django's SMTP backend
unchanged.

Settings (see settings/production.py and .env.example):
    EMAIL_HOST_USER            the mailbox to send as, sent as the XOAUTH2 user
    EMAIL_OAUTH_TOKEN_URL      the provider's token endpoint
    EMAIL_OAUTH_CLIENT_ID      OAuth2 client allowed to send as EMAIL_HOST_USER
    EMAIL_OAUTH_CLIENT_SECRET
    EMAIL_OAUTH_SCOPE          optional; sent only when set (Microsoft 365 needs
                               https://outlook.office365.com/.default)
"""
import base64
import smtplib
import threading
import time

import requests
from django.conf import settings
from django.core.mail.backends.smtp import EmailBackend

# Refresh a token this many seconds before it actually expires.
TOKEN_EXPIRY_MARGIN_SECONDS = 60

# Tokens are cached per (token_url, client_id, scope) for the life of the
# process, so each email does not cost a token request. Gunicorn workers each
# hold their own cache, which is fine: a token lasts about an hour.
_token_cache: dict[tuple[str, str, str], tuple[str, float]] = {}
_token_cache_lock = threading.Lock()


class OAuthTokenError(smtplib.SMTPException):
    """The token endpoint refused or failed. An SMTPException (an OSError),
    so Django's fail_silently and callers' SMTP error handling cover it."""


def fetch_oauth_token(token_url: str, client_id: str, client_secret: str, scope: str = "",
                      timeout: float | None = 30) -> str:
    """Access token from the OAuth2 client credentials grant, cached until
    shortly before it expires. `scope` is sent only when non-empty.

    The lock covers only the cache: the token request runs outside it, so a
    slow or unreachable token endpoint does not block sends that could use a
    cached token. Concurrent misses may each request a token; the last one
    stored wins, and every one of them is valid.
    """
    key = (token_url, client_id, scope)
    with _token_cache_lock:
        cached = _token_cache.get(key)
        if cached and cached[1] > time.monotonic():
            return cached[0]

    data = {
        "grant_type": "client_credentials",
        "client_id": client_id,
        "client_secret": client_secret,
    }
    if scope:
        data["scope"] = scope
    try:
        response = requests.post(token_url, data=data, timeout=timeout)
        payload = response.json()
    except (requests.RequestException, ValueError) as e:
        raise OAuthTokenError(f"SMTP OAuth token request failed: {e}") from e

    if response.status_code != 200 or "access_token" not in payload:
        error = payload.get("error_description") or payload.get("error")
        raise OAuthTokenError(
            f"Failed to obtain SMTP OAuth token ({response.status_code}): {error}"
        )

    expires_in = int(payload.get("expires_in", 3600))
    expires_at = time.monotonic() + max(expires_in - TOKEN_EXPIRY_MARGIN_SECONDS, 0)
    with _token_cache_lock:
        _token_cache[key] = (payload["access_token"], expires_at)
    return payload["access_token"]


def clear_oauth_token_cache() -> None:
    with _token_cache_lock:
        _token_cache.clear()


def xoauth2_login(connection: smtplib.SMTP, user: str, token: str) -> tuple[int, bytes]:
    """`AUTH XOAUTH2` on an open (and, if wanted, STARTTLS'd) connection."""
    auth_string = f"user={user}\x01auth=Bearer {token}\x01\x01"
    errors: list[bytes] = []

    def authobject(challenge: bytes | None = None) -> str:
        if challenge is None:
            return auth_string
        # On failure the server sends a 334 challenge holding a JSON error and
        # expects an empty response before its final 535: keep the JSON, it
        # says why (e.g. the app is not allowed to send as this mailbox).
        errors.append(challenge)
        return ""

    connection.ehlo_or_helo_if_needed()
    try:
        return connection.auth("XOAUTH2", authobject)
    except smtplib.SMTPAuthenticationError as e:
        if errors:
            raise smtplib.SMTPAuthenticationError(e.smtp_code, e.smtp_error + b" " + errors[0]) from e
        raise


class XOAuth2EmailBackend(EmailBackend):
    """Django's SMTP backend, logging in with an OAuth2 token instead of a password."""

    def __init__(self, token_url=None, client_id=None, client_secret=None, scope=None, **kwargs):
        super().__init__(**kwargs)
        self.token_url = token_url or settings.EMAIL_OAUTH_TOKEN_URL
        self.client_id = client_id or settings.EMAIL_OAUTH_CLIENT_ID
        self.client_secret = client_secret or settings.EMAIL_OAUTH_CLIENT_SECRET
        self.scope = scope if scope is not None else getattr(settings, "EMAIL_OAUTH_SCOPE", "")
        if not self.username:
            raise ValueError("XOAuth2EmailBackend needs EMAIL_HOST_USER, the mailbox to send as")
        if not (self.token_url and self.client_id and self.client_secret):
            raise ValueError("XOAuth2EmailBackend needs EMAIL_OAUTH_TOKEN_URL, "
                             "EMAIL_OAUTH_CLIENT_ID and EMAIL_OAUTH_CLIENT_SECRET")
        # Django's open() calls connection.login() only when a password is set.
        # The connection class below ignores this value and logs in with a token.
        self.password = "<oauth2 token>"

    def oauth_token(self) -> str:
        return fetch_oauth_token(self.token_url, self.client_id, self.client_secret,
                                 self.scope, timeout=self.timeout or 30)

    @property
    def connection_class(self):
        base = super().connection_class  # SMTP, or SMTP_SSL when EMAIL_USE_SSL
        backend = self

        class XOAuth2Connection(base):
            def login(self, user, password, *, initial_response_ok=True):
                return xoauth2_login(self, user, backend.oauth_token())

        return XOAuth2Connection


def encode_xoauth2(user: str, token: str) -> str:
    """The base64 initial response a server receives; for tests and debugging."""
    return base64.b64encode(f"user={user}\x01auth=Bearer {token}\x01\x01".encode()).decode()
