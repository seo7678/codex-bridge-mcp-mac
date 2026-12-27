"""Headless browser OAuth flow for adding a Codex account.

Security invariant: authorization codes, PKCE material, OAuth state, tokens,
email addresses, and HTTP bodies are never logged.  Polling exposes only the
non-secret account identity fields documented by :class:`LoginManager`.
"""

import base64
import hashlib
import json
import os
import secrets
import ssl
import time
import uuid
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from .login_lifecycle import LoopbackLoginLifecycle


AUTHORIZE_URL = "https://auth.openai.com/oauth/authorize"
DEFAULT_PORT = 1455
CALLBACK_PATH = "/auth/callback"
AUTH_CLAIM = "https://api.openai.com/auth"
TOKEN_CERTIFICATE_ERROR = "token exchange TLS certificate verification failed"


class LoginError(Exception):
    """The browser login could not be started."""


def generate_pkce():
    """Return a fresh RFC 7636 verifier and its unpadded S256 challenge."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def _jwt_payload(token):
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        decoded = base64.urlsafe_b64decode(part.encode("ascii"))
        value = json.loads(decoded.decode("utf-8"))
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _identity(payload):
    """Extract the non-secret account identity from token JWT claims."""
    id_claims = _jwt_payload(payload.get("id_token") or "")
    access_claims = _jwt_payload(payload.get("access_token") or "")

    account_id = ""
    plan = ""
    for claims in (id_claims, access_claims):
        auth = claims.get(AUTH_CLAIM)
        auth = auth if isinstance(auth, dict) else {}
        account_id = account_id or claims.get("chatgpt_account_id") or auth.get(
            "chatgpt_account_id"
        )
        plan = plan or claims.get("chatgpt_plan_type") or auth.get(
            "chatgpt_plan_type"
        )
        if not account_id:
            organizations = claims.get("organizations")
            if not isinstance(organizations, list):
                organizations = auth.get("organizations")
            if isinstance(organizations, list) and organizations:
                first = organizations[0]
                if isinstance(first, dict):
                    account_id = first.get("id") or ""

    return {
        "account_id": str(account_id or ""),
        "email": str(id_claims.get("email") or ""),
        "plan": str(plan or ""),
    }


def _public_account(value, fallback):
    value = value if isinstance(value, dict) else {}
    return {
        "account_id": str(
            value.get("account_id")
            or value.get("chatgpt_account_id")
            or fallback.get("account_id")
            or ""
        ),
        "email": str(value.get("email") or fallback.get("email") or ""),
        "plan": str(
            value.get("plan")
            or value.get("plan_type")
            or value.get("chatgpt_plan_type")
            or fallback.get("plan")
            or ""
        ),
    }


def _safe_reason(exc, fallback="account registration failed"):
    """Render a registration rejection without risking credential leakage."""
    message = " ".join(str(exc).split())[:200]
    if not message:
        return fallback
    lowered = message.lower()
    if "eyj" in lowered or "sk-" in lowered or "token" in lowered and "=" in message:
        return fallback
    return message


class LoginManager(LoopbackLoginLifecycle):
    """Own one short-lived localhost OAuth callback listener.

    A second :meth:`begin` while a login is pending returns the existing
    ``login_id`` and authorization URL rather than opening another listener.
    """

    _login_kind = "codex"
    _login_error = LoginError
    _finish_message = "Codex browser login finished"

    def __init__(
        self,
        client_id,
        token_url,
        authorize_url=AUTHORIZE_URL,
        http=None,
        port=DEFAULT_PORT,
        log_fn=None,
        on_tokens=None,
        opener=None,
        now=None,
        timeout=300.0,
        tls_context=None,
    ):
        self.client_id = client_id
        self.token_url = token_url
        self.authorize_url = authorize_url
        self.http = http
        self.tls_context = tls_context
        self.port = int(port)
        self.log_fn = log_fn
        self.on_tokens = on_tokens
        # None = the dashboard link is the only way in (tests, headless hosts).
        self.opener = opener
        self.now = now or time.time
        self.timeout = float(timeout)
        super().__init__()

    def begin(self):
        with self._lock:
            existing = self._pending_login()
            if existing is not None:
                return existing

            verifier, challenge = generate_pkce()
            oauth_state = secrets.token_urlsafe(32)
            login_id = uuid.uuid4().hex

            server = self._bind_callback(
                login_id, "OAuth callback port %d is already in use; close the other "
                "Codex login and try again")

            actual_port = server.server_address[1]
            redirect_uri = "http://localhost:%d%s" % (actual_port, CALLBACK_PATH)
            query = urlencode(
                {
                    "response_type": "code",
                    "client_id": self.client_id,
                    "redirect_uri": redirect_uri,
                    "scope": "openid profile email offline_access",
                    "code_challenge": challenge,
                    "code_challenge_method": "S256",
                    "state": oauth_state,
                    "codex_cli_simplified_flow": "true",
                    "id_token_add_organizations": "true",
                }
            )
            auth_url = self.authorize_url + (
                "&" if "?" in self.authorize_url else "?"
            ) + query
            self._login = {
                "login_id": login_id,
                "state": "pending",
                "account": None,
                "error": None,
                "auth_url": auth_url,
                "oauth_state": oauth_state,
                "verifier": verifier,
                "redirect_uri": redirect_uri,
                "private_window": False,
                "started_at": self.now(),
            }
            self._start_callback(server, login_id)
            self._log("Codex browser login listener started")

        return self._open_login(login_id, auth_url)

    def _write_page(self, handler, status, heading):
        body = (
            "<!doctype html><meta charset=utf-8><title>Codex login</title>"
            "<h1>%s</h1><p>You can close this tab.</p>" % heading
        ).encode("utf-8")
        try:
            handler.send_response(status)
            handler.send_header("Content-Type", "text/html; charset=utf-8")
            handler.send_header("Content-Length", str(len(body)))
            handler.send_header("Connection", "close")
            handler.end_headers()
            handler.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # Browser delivery is best effort, independent of the login result.
            pass

    def _handle_callback(self, login_id, handler):
        parsed = urlsplit(handler.path)
        if parsed.path != CALLBACK_PATH:
            self._write_page(handler, 404, "Not found")
            return
        query = parse_qs(parsed.query)
        with self._lock:
            login = self._login
            if (
                login is None
                or login["login_id"] != login_id
                or login["state"] != "pending"
                or login.get("committing") is not None
            ):
                self._write_page(handler, 410, "Login no longer active")
                return
            expected_state = login["oauth_state"]
            verifier = login["verifier"]
            redirect_uri = login["redirect_uri"]

        supplied_state = (query.get("state") or [""])[0]
        if not supplied_state.isascii() or not secrets.compare_digest(supplied_state, expected_state):
            self._write_page(handler, 400, "Invalid state")
            return
        if query.get("error"):
            self._finish(login_id, "error", error="authorization was denied")
            self._write_page(handler, 400, "Login failed")
            return
        code = (query.get("code") or [""])[0]
        if not code:
            self._finish(login_id, "error", error="authorization code missing")
            self._write_page(handler, 400, "Login failed")
            return

        # Claim the single-use code before making the request. Both loopback listeners
        # share this lock, and a duplicate callback must never exchange it again.
        with self._lock:
            if (self._login is not login or login["state"] != "pending"
                    or login.get("committing") is not None):
                self._write_page(handler, 410, "Login no longer active")
                return
            claim = login["committing"] = object()
        try:
            tokens = self._exchange(code, verifier, redirect_uri)
            identity = _identity(tokens)
            callback_value = self.on_tokens(tokens) if self.on_tokens else identity
            account = _public_account(callback_value, identity)
        except _SafeExchangeError as exc:
            self._finish(login_id, "error", error=str(exc), claim=claim)
            self._write_page(handler, 502, "Login failed")
            return
        except ValueError as exc:
            # The pool rejects an account for authored, non-secret reasons
            # ("primary account cannot be added to the pool"), which the caller
            # can only act on if it survives to the dashboard.
            reason = _safe_reason(exc)
            self._log("Codex browser login rejected: %s" % reason)
            self._finish(login_id, "error", error=reason, claim=claim)
            self._write_page(handler, 400, "Login failed")
            return
        except Exception as exc:
            self._log("Codex browser login failed: %s" % type(exc).__name__)
            self._finish(login_id, "error", error="account registration failed", claim=claim)
            self._write_page(handler, 500, "Login failed")
            return

        self._finish(login_id, "done", account=account, claim=claim)
        self._write_page(handler, 200, "Login complete")

    def _exchange(self, code, verifier, redirect_uri):
        client = self.http
        owned = client is None
        if owned:
            from claude.skills.dot.scripts import dot_refresh

            context = self.tls_context
            if context is None and (dot_refresh.context_factory is not None or os.environ.get("SSL_CERT_FILE")
                                    or os.environ.get("SSL_CERT_DIR")):
                context = dot_refresh.https_context()
            if context is not None:
                client = httpx.Client(timeout=30.0, verify=context)
            else:
                client = httpx.Client(timeout=30.0)
        try:
            try:
                response = client.post(
                    self.token_url,
                    data={
                        "grant_type": "authorization_code",
                        "client_id": self.client_id,
                        "code": code,
                        "redirect_uri": redirect_uri,
                        "code_verifier": verifier,
                    },
                )
            except Exception as exc:
                # httpx and httpcore wrap TLS failures. Bound the walk even for cyclic chains.
                for _ in range(8):
                    if isinstance(exc, ssl.SSLCertVerificationError):
                        raise _SafeExchangeError(TOKEN_CERTIFICATE_ERROR) from None
                    exc = exc.__cause__ or exc.__context__
                    if exc is None:
                        break
                raise _SafeExchangeError("token exchange request failed") from None
            if response.status_code < 200 or response.status_code >= 300:
                raise _SafeExchangeError(self._token_error(response, code, verifier))
            try:
                payload = response.json()
            except Exception:
                raise _SafeExchangeError("token endpoint returned invalid JSON") from None
            if not isinstance(payload, dict):
                raise _SafeExchangeError("token endpoint returned invalid JSON")
            if not payload.get("access_token") or not payload.get("refresh_token"):
                raise _SafeExchangeError("token endpoint returned incomplete credentials")
            return payload
        finally:
            if owned:
                client.close()

    @staticmethod
    def _token_error(response, code, verifier):
        message = ""
        try:
            body = response.json()
            if isinstance(body, dict):
                parts = [body.get("error"), body.get("error_description")]
                message = ": ".join(str(p) for p in parts if p)
        except Exception:
            pass
        if not message:
            return "token exchange failed (HTTP %d)" % response.status_code
        for secret in (code, verifier):
            if secret:
                message = message.replace(secret, "[redacted]")
        message = " ".join(message.split())[:200]
        return "token exchange failed (HTTP %d): %s" % (response.status_code, message)


class _SafeExchangeError(Exception):
    pass
