"""Claude subscription-token authentication for pool accounts."""

from __future__ import annotations

import json
import math
import re
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

import httpx

from backends.claude_login import CLIENT_ID, TOKEN_URLS


REFRESH_SKEW_S = 300.0


class ClaudeAuthError(Exception):
    """A Claude pool credential is unavailable or unsupported.

    ``reason`` is a short, credential-free label the pool records and logs:
    ``unreadable``, ``network``, ``http_<status>``, ``invalid_response`` or
    ``expired`` (the access token ran out while no refresh succeeded)."""

    terminal = False

    def __init__(self, message: str = "", reason: str = "unreadable"):
        super().__init__(message)
        self.reason = reason


class ClaudeRefreshRejected(ClaudeAuthError):
    """The refresh grant was terminally rejected and needs a new sign-in.

    ``reason`` is ``login_expired`` when the server says the sign-in reached
    its end (a login lives about four weeks from sign-in and refreshing never
    extends it), otherwise ``login_revoked`` (token not found or invalid)."""

    terminal = True


def _safe_mode(value: Any) -> str:
    text = str(value or "")
    return text if re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", text) else "<invalid>"


def _invalid_grant(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    values = []
    for key in ("error", "error_code", "code", "type", "error_description"):
        value = payload.get(key)
        if isinstance(value, str):
            values.append(value)
        elif isinstance(value, dict):
            values.extend(str(child) for child in value.values() if isinstance(child, str))
    return any(re.search(r"(?i)(?:^|[^a-z0-9])invalid_grant(?:[^a-z0-9]|$)", value)
               for value in values)


def _rejection_reason(payload: Any) -> str:
    """Measured 2026-12-07: the token endpoint answers a refresh token past the
    end of its sign-in with ``Refresh token expired`` and a superseded or
    revoked one with ``Refresh token not found or invalid``."""
    description = payload.get("error_description") if isinstance(payload, dict) else None
    if isinstance(description, str) and re.search(r"(?i)\bexpired\b", description):
        return "login_expired"
    return "login_revoked"


def _login_end(auth: dict, body: dict, now: float) -> Optional[float]:
    """When this sign-in ends: ``refresh_token_expires_in`` from the token
    response, never later than what an earlier response said. Claude Code keeps
    the same minimum (2.1.321 ``refreshTokenExpiresAt``): rotating the refresh
    token does not extend the login."""
    previous = auth.get("refresh_expires_at")
    previous = float(previous) if (
        isinstance(previous, (int, float)) and not isinstance(previous, bool)
        and math.isfinite(previous) and previous > 0) else None
    lifetime = body.get("refresh_token_expires_in")
    current = None
    if (isinstance(lifetime, (int, float)) and not isinstance(lifetime, bool)
            and math.isfinite(lifetime) and lifetime > 0):
        current = now + float(lifetime)
    if previous is None:
        return current
    return previous if current is None else min(previous, current)


class StaticTokenAuth:
    """Read a pool credential on every request and refresh OAuth tokens as needed."""

    def __init__(
        self, path, *, writer: Optional[Callable[[dict], None]] = None,
        http=None, now=None, refresh_skew_s: float = REFRESH_SKEW_S,
    ):
        self.path = Path(path)
        self._writer = writer
        self._http = http
        self._now = now or time.time
        self._refresh_skew_s = float(refresh_skew_s)
        self._lock = threading.Lock()
        self._pending = None

    def _read(self, data=None) -> tuple[dict, dict, str, float, str]:
        try:
            if data is None:
                with open(self.path, encoding="utf-8") as stream:
                    data = json.load(stream)
            auth = data.get("auth") if isinstance(data, dict) else None
            if not isinstance(auth, dict):
                raise ValueError("auth")
            token = auth.get("access_token")
            if not isinstance(token, str) or not token:
                raise ValueError("token")
            raw_expiry = auth.get("expires_at", 0)
            expiry = float(raw_expiry or 0)
            if not math.isfinite(expiry) or expiry < 0:
                raise ValueError("expiry")
            account_id = str(data.get("pool_account_id") or "")
            return data, auth, token, expiry, account_id
        except (OSError, ValueError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
            raise ClaudeAuthError(
                "Claude account credential file is unreadable", "unreadable") from exc

    def _current(self) -> tuple[dict, dict, str, float, str]:
        """Retry a pending rotation before using it, as primary-login recovery does.

        fileRefreshToken is the on-disk lineage, not necessarily the token used
        by the last grant: several rotations can happen while the file is busy.
        An unreadable file is not evidence of a new login.
        """
        record = self._pending
        if record is None:
            return self._read()
        current = self._read(record["credentials"])
        try:
            disk = self._read()
        except ClaudeAuthError:
            return current
        if disk[1].get("refresh_token") != record["fileRefreshToken"]:
            self._pending = None
            return disk
        try:
            self._writer(record["credentials"])
        except Exception:
            return current  # Keep the only valid refresh token for the next call.
        self._pending = None
        return current

    def _rotated_elsewhere(self, sent: str):
        """Another process holding this file (a draining proxy and its
        successor both poll) may have spent the same refresh token a moment
        earlier and written the rotation. Then the rejection is about the
        token we sent, not the login: use what is on disk now."""
        try:
            disk = self._read()
        except ClaudeAuthError:
            return None
        if disk[1].get("refresh_token") in (None, "", sent):
            return None
        self._pending = None
        return disk

    def _refresh(self, data: dict, auth: dict, refresh: str) -> tuple[dict, dict, str, float, str]:
        if self._writer is None:
            raise ClaudeAuthError("Claude account credential persistence is unavailable")
        payload = {
            "grant_type": "refresh_token",
            "client_id": CLIENT_ID,
            "refresh_token": refresh,
        }
        client = self._http
        owned = client is None
        if owned:
            client = httpx.Client(timeout=30.0)
        last_status = None
        try:
            for url in TOKEN_URLS:
                try:
                    response = client.post(url, json=payload)
                except Exception:
                    if url != TOKEN_URLS[-1]:
                        continue
                    raise ClaudeAuthError(
                        "Claude account refresh request failed", "network") from None
                last_status = response.status_code
                try:
                    body = response.json()
                except Exception:
                    body = None
                if 400 <= response.status_code < 500 and _invalid_grant(body):
                    adopted = self._rotated_elsewhere(refresh)
                    if adopted is not None:
                        return adopted
                    raise ClaudeRefreshRejected(
                        "Claude account refresh was rejected", _rejection_reason(body))
                if 200 <= response.status_code < 300:
                    if not isinstance(body, dict):
                        raise ClaudeAuthError(
                            "Claude account refresh returned invalid credentials",
                            "invalid_response")
                    access = body.get("access_token")
                    if not isinstance(access, str) or not access:
                        raise ClaudeAuthError(
                            "Claude account refresh returned invalid credentials",
                            "invalid_response")
                    rotated = body.get("refresh_token")
                    if not isinstance(rotated, str) or not rotated:
                        rotated = refresh
                    expires_in = body.get("expires_in")
                    if not isinstance(expires_in, (int, float)) or isinstance(expires_in, bool):
                        expires_in = 3600.0
                    expires_in = float(expires_in)
                    if not math.isfinite(expires_in) or expires_in <= 0:
                        expires_in = 3600.0
                    updated = dict(data)
                    updated_auth = dict(auth)
                    now = self._now()
                    updated_auth.update({
                        "access_token": access,
                        "refresh_token": rotated,
                        "expires_at": now + expires_in,
                    })
                    login_end = _login_end(auth, body, now)
                    if login_end is not None:
                        updated_auth["refresh_expires_at"] = login_end
                    updated["auth"] = updated_auth
                    # Record first, then compare the file's lineage before writing.
                    # Like claude_primary_login's memory fallback, a busy file
                    # cannot discard the rotated token or make us replay its parent.
                    file_refresh = (self._pending["fileRefreshToken"]
                                    if self._pending is not None else refresh)
                    self._pending = {"fileRefreshToken": file_refresh, "credentials": updated}
                    return self._current()
                if response.status_code not in (404, 405, 410):
                    break
        finally:
            if owned:
                client.close()
        suffix = f" (HTTP {last_status})" if last_status is not None else ""
        raise ClaudeAuthError(
            "Claude account refresh failed" + suffix,
            f"http_{last_status}" if last_status is not None else "network")

    def get(self, force_refresh: bool = False) -> tuple[str, str]:
        with self._lock:
            data, auth, token, expiry, account_id = self._current()
            refresh = auth.get("refresh_token")
            refresh = refresh if isinstance(refresh, str) and refresh else ""
            should_refresh = bool(refresh) and (
                force_refresh
                or expiry <= 0
                or expiry - self._refresh_skew_s <= self._now()
            )
            if should_refresh:
                try:
                    _data, _auth, token, expiry, account_id = self._refresh(data, auth, refresh)
                except ClaudeRefreshRejected:
                    raise
                except ClaudeAuthError:
                    # A transient refusal (outage, 5xx, a server that will not
                    # refresh right now) does not end a token that still works:
                    # keep serving it, as the primary login does, and try the
                    # refresh again next time.
                    if not (expiry > self._now()):
                        raise
            if expiry > 0 and expiry <= self._now():
                raise ClaudeAuthError("Claude account credential has expired", "expired")
            return token, account_id


def auth_factory(path, **kwargs):
    """Construct the supported authentication provider for an account file."""
    try:
        with open(path, encoding="utf-8") as stream:
            data = json.load(stream)
        auth = data.get("auth") if isinstance(data, dict) else None
        mode = auth.get("mode") if isinstance(auth, dict) else None
    except (OSError, ValueError, TypeError, UnicodeError, json.JSONDecodeError) as exc:
        raise ClaudeAuthError("Claude account credential file is unreadable") from exc
    if mode == "static":
        return StaticTokenAuth(path, **kwargs)
    raise ClaudeAuthError(f"Unsupported Claude auth mode: {_safe_mode(mode)}")


__all__ = [
    "ClaudeAuthError", "ClaudeRefreshRejected", "StaticTokenAuth", "auth_factory",
]
