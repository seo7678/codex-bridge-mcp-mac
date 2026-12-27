"""Browser OAuth flow for adding a Claude subscription account.

The vendor CLI's ``claude auth login`` returns its authorization code through
``platform.claude.com`` and asks the operator to paste it back into a console.
This module runs the same authorization against a loopback redirect instead, so
the browser round-trip completes on its own and nothing has to be copied.

The sign-in URL is opened in a private browser window: the operator is adding a
SECOND subscription, and a normal window would silently reuse the claude.ai
session that is already signed in and approve the wrong account.

Security invariant: authorization codes, PKCE material, OAuth state, and tokens
are never logged.  Polling exposes only the non-secret fields below.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx

from .login_lifecycle import LoopbackLoginLifecycle


CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
AUTHORIZE_URL = "https://claude.ai/oauth/authorize"
# The vendor moved these hosts once already; try each in order.
TOKEN_URLS = (
    "https://platform.claude.com/v1/oauth/token",
    "https://console.anthropic.com/v1/oauth/token",
)
DEFAULT_PORT = 54545
CALLBACK_PATH = "/callback"
SCOPES = "org:create_api_key user:profile user:inference"


class ClaudeLoginError(Exception):
    """The browser login could not be started."""


def generate_pkce():
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


# macOS: Chromium browsers in the system or per-user Applications folder,
# launched through `open -na` so a running instance still gets the flags.
MAC_PRIVATE_BROWSERS = (
    ("Google Chrome.app", "--incognito"),
    ("Brave Browser.app", "--incognito"),
    ("Microsoft Edge.app", "--inprivate"),
)


def _mac_private_window_command(url):
    for root in (Path("/Applications"), Path.home() / "Applications"):
        for app, flag in MAC_PRIVATE_BROWSERS:
            path = root / app
            if path.is_dir():
                return ["/usr/bin/open", "-na", str(path), "--args", flag, "--new-window", url]
    return None


# Windows: the https handler ProgId names the operator's default browser.
# Opening the private window there lands it in the instance they already have
# open, instead of cold-starting another browser behind their windows.
WINDOWS_DEFAULT_BROWSER_KEY = (
    r"Software\Microsoft\Windows\Shell\Associations\UrlAssociations\https\UserChoice")
_WINDOWS_PROGID_BROWSER = (
    ("BraveHTML", "brave"),
    ("ChromeHTML", "chrome"),
    ("MSEdgeHTM", "edge"),
)


def windows_default_browser():
    """Return "brave"/"chrome"/"edge" for the default browser, or None."""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, WINDOWS_DEFAULT_BROWSER_KEY) as key:
            progid = str(winreg.QueryValueEx(key, "ProgId")[0] or "")
    except (ImportError, OSError):
        return None
    for prefix, browser in _WINDOWS_PROGID_BROWSER:
        # Chrome channels and Brave variants append suffixes (ChromeHTML.ABC...).
        if progid.startswith(prefix):
            return browser
    return None


def _windows_private_window_command(url, default_browser):
    program_files = os.environ.get("ProgramFiles", r"C:\Program Files")
    program_files_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local_app_data = os.environ.get("LOCALAPPDATA", "")
    roots = [Path(program_files), Path(program_files_x86)]
    if local_app_data:
        roots.append(Path(local_app_data))
    installs = (
        ("brave", "BraveSoftware/Brave-Browser/Application/brave.exe", "--incognito"),
        ("chrome", "Google/Chrome/Application/chrome.exe", "--incognito"),
        ("edge", "Microsoft/Edge/Application/msedge.exe", "--inprivate"),
    )
    # The default browser first, then the fixed order.
    ordered = sorted(installs, key=lambda row: row[0] != default_browser)
    for _name, relative, flag in ordered:
        for root in roots:
            path = root / relative
            if path.is_file():
                return [str(path), flag, "--new-window", url]
    return None


def private_window_command(url, default_browser=None):
    """Return an argv that opens ``url`` in a private window, or None."""
    if sys.platform == "darwin":
        return _mac_private_window_command(url)
    if default_browser is None:
        default_browser = windows_default_browser()
    return _windows_private_window_command(url, default_browser)


def open_private_window(url):
    """Open ``url`` in a private browser window; True when one was launched."""
    argv = private_window_command(url)
    if argv is None:
        return False
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        if sys.platform == "darwin":
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                threading.Thread(target=proc.wait, daemon=True).start()
                return True
            return proc.returncode == 0
    except OSError:
        return False
    return True


class ClaudeLoginManager(LoopbackLoginLifecycle):
    """Own one short-lived loopback OAuth callback listener."""

    _login_kind = "claude"
    _login_error = ClaudeLoginError
    _finish_message = "Claude browser login finished"
    _cancel_current_timer = True
    _pending_private_window = True

    def __init__(
        self,
        client_id=CLIENT_ID,
        token_urls=TOKEN_URLS,
        authorize_url=AUTHORIZE_URL,
        http=None,
        port=DEFAULT_PORT,
        log_fn=None,
        on_tokens=None,
        opener=None,
        now=None,
        timeout=600.0,
    ):
        self.client_id = client_id
        self.token_urls = tuple(token_urls)
        self.authorize_url = authorize_url
        self.http = http
        self.port = int(port)
        self.log_fn = log_fn
        self.on_tokens = on_tokens
        self.opener = opener if opener is not None else self._open_private_window
        self.now = now or time.time
        self.timeout = float(timeout)
        super().__init__()

    def _open_private_window(self, url):
        return open_private_window(url)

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
                "Claude login and try again")

            redirect_uri = "http://localhost:%d%s" % (server.server_address[1], CALLBACK_PATH)
            query = urlencode({
                "code": "true",
                "client_id": self.client_id,
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "scope": SCOPES,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "state": oauth_state,
            })
            auth_url = self.authorize_url + (
                "&" if "?" in self.authorize_url else "?") + query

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

        result = self._open_login(login_id, auth_url)
        self._log("Claude browser login listener started")
        return result

    def _write_page(self, handler, status, heading):
        body = ("<!doctype html><meta charset=utf-8><title>Claude login</title>"
                "<h1>%s</h1><p>You can close this tab.</p>" % heading).encode("utf-8")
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
            if (login is None or login["login_id"] != login_id
                    or login["state"] != "pending" or login.get("committing") is not None):
                self._write_page(handler, 410, "Login no longer active")
                return
            expected_state = login["oauth_state"]
            verifier = login["verifier"]
            redirect_uri = login["redirect_uri"]

        supplied = (query.get("state") or [""])[0]
        # The vendor appends "#<state>" to the code in its paste flow; tolerate both.
        code = (query.get("code") or [""])[0]
        if "#" in code:
            code, _, embedded = code.partition("#")
            supplied = supplied or embedded

        if not secrets.compare_digest(supplied, expected_state):
            self._finish(login_id, "error", error="OAuth state mismatch")
            self._write_page(handler, 400, "Login failed")
            return
        if query.get("error"):
            self._finish(login_id, "error", error="authorization was denied")
            self._write_page(handler, 400, "Login failed")
            return
        if not code:
            self._finish(login_id, "error", error="authorization code missing")
            self._write_page(handler, 400, "Login failed")
            return

        claim = None
        try:
            tokens = self._exchange(code, verifier, redirect_uri, expected_state)
            with self._lock:
                if (self._login is not login or login["state"] != "pending"
                        or login.get("committing") is not None):
                    self._write_page(handler, 410, "Login no longer active")
                    return
                # Only this callback may finish once registration starts. Keep
                # vendor requests and registration outside the manager lock.
                claim = login["committing"] = object()
            account = self.on_tokens(tokens) if self.on_tokens else {}
            account = account if isinstance(account, dict) else {}
        except _SafeExchangeError as exc:
            self._finish(login_id, "error", error=str(exc), claim=claim)
            self._write_page(handler, 502, "Login failed")
            return
        except ValueError as exc:
            self._finish(login_id, "error", error=_safe_reason(exc), claim=claim)
            self._write_page(handler, 400, "Login failed")
            return
        except Exception:
            self._finish(login_id, "error", error="account registration failed", claim=claim)
            self._write_page(handler, 500, "Login failed")
            return

        self._finish(login_id, "done", account=account, claim=claim)
        self._write_page(handler, 200, "Login complete")

    def _exchange(self, code, verifier, redirect_uri, state):
        client = self.http
        owned = client is None
        if owned:
            client = httpx.Client(timeout=30.0)
        payload = {
            "grant_type": "authorization_code",
            "client_id": self.client_id,
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
            "state": state,
        }
        last = "token exchange failed"
        try:
            for url in self.token_urls:
                try:
                    response = client.post(url, json=payload)
                except Exception:
                    last = "token exchange request failed"
                    continue
                if 200 <= response.status_code < 300:
                    try:
                        body = response.json()
                    except Exception:
                        raise _SafeExchangeError(
                            "token endpoint returned invalid JSON") from None
                    if not isinstance(body, dict) or not body.get("access_token"):
                        raise _SafeExchangeError(
                            "token endpoint returned incomplete credentials")
                    # Preserve a distinguishable vendor tier when the token response
                    # supplies one. The registration callback decides how to store it.
                    if "rateLimitTier" in body and "rate_limit_tier" not in body:
                        body["rate_limit_tier"] = body["rateLimitTier"]
                    return body
                last = _http_error(response, code, verifier)
                if response.status_code not in (404, 405, 410):
                    break
            raise _SafeExchangeError(last)
        finally:
            if owned:
                client.close()


def _http_error(response, *secrets_to_scrub):
    message = ""
    try:
        body = response.json()
        if isinstance(body, dict):
            parts = [body.get("error"), body.get("error_description"),
                     body.get("message")]
            message = ": ".join(str(p) for p in parts if p)
    except Exception:
        pass
    if not message:
        return "token exchange failed (HTTP %d)" % response.status_code
    for secret in secrets_to_scrub:
        if secret:
            message = message.replace(secret, "[redacted]")
    return "token exchange failed (HTTP %d): %s" % (
        response.status_code, " ".join(message.split())[:200])


def _safe_reason(exc, fallback="account registration failed"):
    message = " ".join(str(exc).split())[:200]
    if not message or "sk-ant" in message.lower() or "eyj" in message.lower():
        return fallback
    return message


class _SafeExchangeError(Exception):
    pass


__all__ = [
    "CLIENT_ID", "SCOPES", "ClaudeLoginError", "ClaudeLoginManager",
    "generate_pkce", "private_window_command",
]
