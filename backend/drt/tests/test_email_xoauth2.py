"""drt_core.mail.XOAuth2EmailBackend against a fake SMTP server that speaks
SASL XOAUTH2 the way Office 365 does, and the production settings that select it."""
import base64
import json
import os
import smtplib
import socketserver
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.core.mail import EmailMultiAlternatives, get_connection
from django.test import SimpleTestCase, override_settings

from drt_core import mail as drt_mail

BACKEND = "drt_core.mail.XOAuth2EmailBackend"
SENDER = "drt@example.org"
O365_ERROR = b'{"status":"401","schemes":"bearer","scope":"https://outlook.office365.com/.default"}'


class _FakeSMTPHandler(socketserver.StreamRequestHandler):
    def _send(self, line: str) -> None:
        self.wfile.write((line + "\r\n").encode())

    def handle(self):
        srv = self.server
        self._send("220 fake ESMTP")
        while True:
            raw = self.rfile.readline()
            if not raw:
                return
            line = raw.decode().rstrip("\r\n")
            cmd = line.upper()
            if cmd.startswith("EHLO"):
                self._send("250-fake.example.org")
                self._send("250 AUTH LOGIN XOAUTH2")
            elif cmd.startswith("HELO"):
                self._send("250 fake.example.org")
            elif cmd.startswith("AUTH XOAUTH2"):
                parts = line.split(" ", 2)
                if len(parts) == 3:
                    response = parts[2]
                else:
                    self._send("334 ")
                    response = self.rfile.readline().decode().strip()
                decoded = base64.b64decode(response).decode()
                srv.xoauth2.append(decoded)
                if f"auth=Bearer {srv.valid_token}\x01" in decoded:
                    self._send("235 2.7.0 Authentication successful")
                else:
                    # Office 365: a 334 challenge with the JSON reason, an empty
                    # client response, then the final 535.
                    self._send("334 " + base64.b64encode(O365_ERROR).decode())
                    self.rfile.readline()
                    self._send("535 5.7.3 Authentication unsuccessful")
            elif cmd.startswith("AUTH"):
                srv.other_auth.append(line)
                self._send("504 5.7.4 Unrecognized authentication type")
            elif cmd.startswith("MAIL FROM"):
                self._send("250 2.1.0 Sender OK")
            elif cmd.startswith("RCPT TO"):
                srv.recipients.append(line.split(":", 1)[1].strip(" <>"))
                self._send("250 2.1.5 Recipient OK")
            elif cmd == "DATA":
                self._send("354 Start mail input")
                body = []
                while (data := self.rfile.readline()) not in (b".\r\n", b""):
                    body.append(data)
                srv.messages.append(b"".join(body).decode())
                self._send("250 2.6.0 Queued")
            elif cmd in ("RSET", "NOOP"):
                self._send("250 OK")
            elif cmd == "QUIT":
                self._send("221 2.0.0 Bye")
                return
            else:
                self._send("502 5.5.2 Command not implemented")


class FakeSMTPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, valid_token: str):
        super().__init__(("127.0.0.1", 0), _FakeSMTPHandler)
        self.valid_token = valid_token
        self.xoauth2: list[str] = []
        self.other_auth: list[str] = []
        self.recipients: list[str] = []
        self.messages: list[str] = []


def token_response(token="tok-1", status=200, expires_in=3600):
    response = MagicMock(status_code=status)
    if status == 200:
        response.json.return_value = {"access_token": token, "expires_in": expires_in, "token_type": "Bearer"}
    else:
        response.json.return_value = {"error": "invalid_client",
                                      "error_description": "AADSTS7000215: Invalid client secret provided."}
    return response


class XOAuth2BackendTests(SimpleTestCase):
    def setUp(self):
        drt_mail.clear_oauth_token_cache()
        self.server = FakeSMTPServer(valid_token="tok-1")
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        settings = override_settings(
            EMAIL_BACKEND=BACKEND,
            EMAIL_HOST="127.0.0.1",
            EMAIL_PORT=self.server.server_address[1],
            EMAIL_USE_TLS=False,
            EMAIL_USE_SSL=False,
            EMAIL_TIMEOUT=5,
            EMAIL_HOST_USER=SENDER,
            EMAIL_HOST_PASSWORD="",
            EMAIL_OAUTH_TOKEN_URL="https://login.example.org/tenant/oauth2/v2.0/token",
            EMAIL_OAUTH_CLIENT_ID="client-id",
            EMAIL_OAUTH_CLIENT_SECRET="client-secret",
            EMAIL_OAUTH_SCOPE="https://outlook.office365.com/.default",
            DEFAULT_FROM_EMAIL=f"DRT <{SENDER}>",
        )
        settings.enable()
        self.addCleanup(settings.disable)

    def send(self, to="owner@example.org", **connection_kwargs):
        msg = EmailMultiAlternatives("Subject", "text body", to=[to],
                                     connection=get_connection(**connection_kwargs))
        msg.attach_alternative("<p>html body</p>", "text/html")
        return msg.send()

    @patch("drt_core.mail.requests.post")
    def test_sends_with_an_xoauth2_login(self, post):
        post.return_value = token_response("tok-1")

        self.assertEqual(self.send(), 1)

        self.assertEqual(self.server.xoauth2, [f"user={SENDER}\x01auth=Bearer tok-1\x01\x01"])
        self.assertEqual(self.server.other_auth, [])
        self.assertEqual(self.server.recipients, ["owner@example.org"])
        self.assertIn("html body", self.server.messages[0])
        post.assert_called_once()
        self.assertEqual(post.call_args.kwargs["data"], {
            "grant_type": "client_credentials",
            "client_id": "client-id",
            "client_secret": "client-secret",
            "scope": "https://outlook.office365.com/.default",
        })

    @patch("drt_core.mail.requests.post")
    def test_token_is_reused_across_connections(self, post):
        post.return_value = token_response("tok-1")

        self.send(to="a@example.org")
        self.send(to="b@example.org")

        post.assert_called_once()
        self.assertEqual(len(self.server.xoauth2), 2)
        self.assertEqual(self.server.recipients, ["a@example.org", "b@example.org"])

    @patch("drt_core.mail.time.monotonic")
    @patch("drt_core.mail.requests.post")
    def test_token_is_refreshed_shortly_before_expiry(self, post, monotonic):
        post.side_effect = [token_response("tok-1", expires_in=3600), token_response("tok-1", expires_in=3600)]
        monotonic.return_value = 1000.0
        self.send()
        monotonic.return_value = 1000.0 + 3600 - drt_mail.TOKEN_EXPIRY_MARGIN_SECONDS - 1
        self.send()
        self.assertEqual(post.call_count, 1)
        monotonic.return_value = 1000.0 + 3600 - drt_mail.TOKEN_EXPIRY_MARGIN_SECONDS + 1
        self.send()
        self.assertEqual(post.call_count, 2)

    @patch("drt_core.mail.requests.post")
    def test_token_request_runs_outside_the_cache_lock(self, post):
        """A slow token endpoint must not block other threads' cache lookups."""
        held_during_request = []

        def request(*args, **kwargs):
            held_during_request.append(drt_mail._token_cache_lock.locked())
            return token_response("tok-1")

        post.side_effect = request
        self.assertEqual(self.send(), 1)
        self.assertEqual(held_during_request, [False])

    @patch("drt_core.mail.requests.post")
    def test_rejected_token_raises_with_the_server_reason(self, post):
        post.return_value = token_response("tok-not-allowed")

        with self.assertRaises(smtplib.SMTPAuthenticationError) as ctx:
            self.send()

        self.assertEqual(ctx.exception.smtp_code, 535)
        self.assertIn(O365_ERROR, ctx.exception.smtp_error)
        self.assertEqual(self.server.messages, [])

    @patch("drt_core.mail.requests.post")
    def test_token_endpoint_error_raises_and_fail_silently_drops_it(self, post):
        post.return_value = token_response(status=401)

        with self.assertRaises(drt_mail.OAuthTokenError) as ctx:
            self.send()
        self.assertIn("AADSTS7000215", str(ctx.exception))
        self.assertIsInstance(ctx.exception, OSError)

        self.assertEqual(self.send(fail_silently=True), 0)
        self.assertEqual(self.server.messages, [])

    @patch("drt_core.mail.requests.post")
    def test_unreachable_token_endpoint_is_an_smtp_error(self, post):
        import requests
        post.side_effect = requests.ConnectionError("no route to host")

        with self.assertRaises(drt_mail.OAuthTokenError):
            self.send()

    @patch("drt_core.mail.requests.post")
    def test_scope_is_sent_only_when_configured(self, post):
        post.return_value = token_response("tok-1")
        with override_settings(EMAIL_OAUTH_SCOPE=""):
            self.assertEqual(self.send(), 1)
        self.assertNotIn("scope", post.call_args.kwargs["data"])

    def test_mailbox_is_required(self):
        with override_settings(EMAIL_HOST_USER=""), self.assertRaises(ValueError):
            get_connection()

    def test_oauth_client_is_required(self):
        with override_settings(EMAIL_OAUTH_CLIENT_SECRET=""), self.assertRaises(ValueError):
            get_connection()

    @patch("drt_core.mail.requests.post")
    def test_password_backend_is_untouched(self, post):
        """The default backend still logs in with a password and never asks for a token."""
        with override_settings(EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend",
                               EMAIL_HOST_PASSWORD="pw"):
            with self.assertRaises(smtplib.SMTPException):
                self.send()  # the fake server only offers LOGIN/XOAUTH2 and refuses LOGIN
        post.assert_not_called()
        self.assertEqual(self.server.xoauth2, [])
        self.assertTrue(self.server.other_auth)


BACKEND_DIR = Path(__file__).resolve().parents[2]
BASE_ENV = {
    "DJANGO_SECRET_KEY": "x" * 50,
    "DJANGO_ALLOWED_HOSTS": "drt.example.org",
    "CSRF_TRUSTED_ORIGINS": "https://drt.example.org",
    "FRONTEND_BASE_URL": "https://drt.example.org",
    "POSTGRES_DB": "drt", "POSTGRES_USER": "drt", "POSTGRES_PASSWORD": "drt", "POSTGRES_HOST": "db",
    "REDIS_URL": "redis://redis:6379/1",
    "EMAIL_HOST": "smtp.office365.com",
    "EMAIL_HOST_USER": SENDER,
    "DEFAULT_FROM_EMAIL": SENDER,
}


def load_production_settings(**env) -> subprocess.CompletedProcess:
    """Import the production settings in a clean interpreter; print the email ones."""
    code = (
        "import json, drt_core.settings.production as s; "
        "print(json.dumps({k: getattr(s, k, None) for k in "
        "('EMAIL_BACKEND', 'EMAIL_HOST_PASSWORD', 'EMAIL_OAUTH_SCOPE')}))"
    )
    full_env = {"PATH": os.environ.get("PATH", ""), **BASE_ENV, **env}
    return subprocess.run([sys.executable, "-c", code], cwd=BACKEND_DIR, env=full_env,
                          capture_output=True, text=True, timeout=60)


class ProductionEmailSettingsTests(SimpleTestCase):
    def test_password_is_the_default_and_requires_the_password(self):
        r = load_production_settings()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("EMAIL_HOST_PASSWORD is not set", r.stderr)

        r = load_production_settings(EMAIL_HOST_PASSWORD="pw")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["EMAIL_BACKEND"], "django.core.mail.backends.smtp.EmailBackend")

    def test_xoauth2_needs_no_password_but_the_oauth_keys(self):
        oauth = {"EMAIL_AUTH_METHOD": "xoauth2",
                 "EMAIL_OAUTH_TOKEN_URL": "https://login.example.org/t/oauth2/v2.0/token",
                 "EMAIL_OAUTH_CLIENT_ID": "id", "EMAIL_OAUTH_CLIENT_SECRET": "secret"}
        r = load_production_settings(**oauth)
        self.assertEqual(r.returncode, 0, r.stderr)
        loaded = json.loads(r.stdout)
        self.assertEqual(loaded["EMAIL_BACKEND"], BACKEND)
        self.assertEqual(loaded["EMAIL_HOST_PASSWORD"], "")
        # No provider-specific default: the scope is whatever the deployment sets.
        self.assertEqual(loaded["EMAIL_OAUTH_SCOPE"], "")

        missing = {k: v for k, v in oauth.items() if k != "EMAIL_OAUTH_CLIENT_SECRET"}
        r = load_production_settings(**missing)
        self.assertIn("EMAIL_OAUTH_CLIENT_SECRET is not set", r.stderr)

    def test_unknown_method_is_refused(self):
        r = load_production_settings(EMAIL_AUTH_METHOD="oauth")
        self.assertIn("EMAIL_AUTH_METHOD must be", r.stderr)
