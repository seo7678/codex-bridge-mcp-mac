"""Keep the machine's own Claude Code login fresh for Remote Control tunnels.

A session in the ``claude ssh`` tunnel shape (every bridge session that can
use Remote Control) holds only a placeholder token and never refreshes the
saved ``/login``; the bridge swaps the placeholder for that login on each
request. With no ordinary session left to refresh it, the access token would
expire and every tunnel session would be logged out at the same second (the
2026-09-12 failure). This module refreshes it the way Claude Code does:

- it takes both of Claude Code's refresh locks (``<config>/.oauth_refresh.lock``
  first, then the legacy ``<config>.lock``; proper-lockfile directories, stale
  after 60s) and keeps their mtime fresh every 5s while it holds them, so a
  native session and the bridge never spend the same refresh token;
- after the locks it re-reads the store; a token that changed meanwhile was
  refreshed by someone else and is used as is;
- it posts the same grant Claude Code posts and writes the rotated token back
  into the same JSON, atomically, keeping every other field.

A granted refresh token is the only valid one, so it is journaled before the
credentials file is replaced. If Windows refuses the swap (a reader holding the
file open), the journal is applied on the next request instead of being lost.

Residual window, shared with Claude Code's own refresh: a writer that ignores
the locks (a /login) landing between the last ownership/lineage check and the
replace is overwritten by the refreshed login. Closing it would need a store
protocol that /login also follows.

Only the credentials file is written. A macOS Keychain login is returned as
read; refreshing it is left to native sessions (the wrappers do not tunnel a
Keychain login by default).
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import threading
import time
from pathlib import Path

from backends.claude_saved_login import CREDENTIALS_NAME, SavedLoginError, load_saved_login

REFRESH_SKEW_S = 300.0
LOCK_STALE_S = 60.0
LOCK_HEARTBEAT_S = 5.0
LOCK_WAIT_S = 10.0
REPLACE_RETRY_S = 5.0
FAILURE_BACKOFF_S = 60.0
JOURNAL_SUFFIX = ".bridge-pending"

_LOCK = threading.Lock()
_FAILED_AT: dict[str, float] = {}
_MEMORY: dict[str, dict] = {}  # a refresh neither the file nor the journal took


class PrimaryLoginError(Exception):
    """The saved login has no usable access token."""


def _log(log_fn, message):
    if log_fn is not None:
        try:
            log_fn(message)
        except Exception:
            pass


def _oauth(value):
    oauth = value.get("claudeAiOauth") if isinstance(value, dict) else None
    if not isinstance(oauth, dict):
        raise PrimaryLoginError("saved login has no claudeAiOauth")
    token = oauth.get("accessToken")
    if not isinstance(token, str) or not token:
        raise PrimaryLoginError("saved login has no access token")
    return oauth, token


def _expires_s(oauth):
    raw = oauth.get("expiresAt")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    value = float(raw) / 1000.0
    return value if math.isfinite(value) and value > 0 else None


def _needs_refresh(oauth, now):
    expires = _expires_s(oauth)
    return expires is not None and expires - REFRESH_SKEW_S <= now


class _DirLock:
    """A proper-lockfile lock: an exclusive mkdir, stale once its mtime is old.

    The holder refreshes the mtime (``touch``) and removes the directory only
    while the mtime is still the one it wrote; a different mtime means another
    process judged the lock stale and took it over."""

    def __init__(self, path: Path, now):
        self.path = path
        self.now = now
        self.held = False
        self.mtime = None

    def acquire(self, deadline):
        while True:
            try:
                os.mkdir(self.path)
                self.held = True
                self.mtime = os.stat(self.path).st_mtime
                return True
            except FileExistsError:
                try:
                    age = self.now() - os.stat(self.path).st_mtime
                except FileNotFoundError:
                    age = None  # released between mkdir and stat: retry at once
                if age is not None and age > LOCK_STALE_S:
                    try:
                        os.rmdir(self.path)
                        continue
                    except OSError:
                        pass  # not removable: wait like for a live holder
                elif age is None and self.now() < deadline:
                    continue
            if self.now() >= deadline:
                return False
            time.sleep(0.25)

    def touch(self):
        if not self.held:
            return
        try:
            if os.stat(self.path).st_mtime != self.mtime:
                self.held = False  # taken over; never remove it
                return
            os.utime(self.path, None)
            self.mtime = os.stat(self.path).st_mtime
        except OSError:
            self.held = False

    def release(self):
        if not self.held:
            return
        self.held = False
        try:
            if os.stat(self.path).st_mtime == self.mtime:
                os.rmdir(self.path)
        except OSError:
            pass


class _Heartbeat:
    def __init__(self, locks):
        self.locks = locks
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self.stop.wait(LOCK_HEARTBEAT_S):
            for lock in self.locks:
                lock.touch()

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(timeout=1.0)


def _legacy_lock_path(config_dir: Path) -> Path:
    try:
        resolved = config_dir.resolve()
    except OSError:
        resolved = config_dir
    return Path(str(resolved) + ".lock")


def _write_file(path: Path, data: bytes, retry_s: float = 0.0, still_ok=None) -> bool:
    """Atomically put ``data`` at ``path``; False when the swap kept failing or
    ``still_ok()`` turned false before an attempt."""
    descriptor, temporary = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.chmod(temporary, 0o600)
        except OSError:
            pass
        deadline = time.monotonic() + retry_s
        while True:
            if still_ok is not None and not still_ok():
                return False
            try:
                os.replace(temporary, path)
                return True
            except PermissionError:
                # Windows refuses the swap while a reader holds the file open.
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.1)
    finally:
        if os.path.exists(temporary):
            try:
                os.unlink(temporary)
            except OSError:
                pass


def _encode(value):
    return json.dumps(value, ensure_ascii=False).encode("utf-8")


def _journal_path(path: Path) -> Path:
    return path.with_name(path.name + JOURNAL_SUFFIX)


# Recovery records. Each one says which credentials file it supersedes: the
# refresh token the file held (``fileRefreshToken``) when the grant was made.
# A record applies only while the file still holds that token, and the file is
# written only while it does (compare-and-swap), so a /login or another
# process's refresh in between is never overwritten by an older result.


_UNREADABLE = object()


def _file_refresh(path: Path):
    """The refresh token the credentials file holds right now, or _UNREADABLE
    (a read error is not evidence that the file changed)."""
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
        return (value.get("claudeAiOauth") or {}).get("refreshToken")
    except (OSError, ValueError, AttributeError):
        return _UNREADABLE


def _write_if_unchanged(path: Path, value: dict, file_refresh: str, locks) -> str:
    """'written', 'moved' (the file no longer holds file_refresh) or 'busy'
    (unreadable, refused, or a lock lost: the record waits for the next call).

    Checked again before every replace attempt. Without a shared store protocol
    a writer that ignores the locks (a /login) can still land between the check
    and the replace; it is the same window Claude Code's own refresh has."""
    moved = []

    def still_ok():
        for lock in locks:
            lock.touch()  # verifies ownership by mtime, then refreshes it
        if not all(lock.held for lock in locks):
            return False
        current = _file_refresh(path)
        if current is _UNREADABLE:
            return False
        if current != file_refresh:
            moved.append(True)
            return False
        return True

    try:
        written = _write_file(path, _encode(value), retry_s=REPLACE_RETRY_S, still_ok=still_ok)
    except OSError:
        written = False
    if written:
        return "written"
    return "moved" if moved else "busy"


def _drop_records(path: Path, journal: Path):
    _MEMORY.pop(str(path), None)
    try:
        journal.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass  # a stale journal that cannot be removed is ignored by lineage


def _persist(path: Path, value: dict, file_refresh: str, locks, log_fn) -> None:
    """Journal first, then compare-and-swap the file; a busy file leaves the
    journal (or, if even that failed, an in-memory copy) for the next call."""
    journal = _journal_path(path)
    record = {"fileRefreshToken": file_refresh, "credentials": value}
    try:
        journaled = _write_file(journal, _encode(record), retry_s=REPLACE_RETRY_S)
    except OSError:
        journaled = False
    if journaled:
        _MEMORY.pop(str(path), None)  # the journal is newer than any memory copy
    else:
        _MEMORY[str(path)] = record
    outcome = _write_if_unchanged(path, value, file_refresh, locks)
    if outcome == "written":
        _drop_records(path, journal)
    elif outcome == "moved":
        # A /login or another refresh replaced the file meanwhile; ours is
        # the older lineage and must not overwrite it.
        _drop_records(path, journal)
        _log(log_fn, "claude primary login: credentials changed during refresh; kept the newer ones")
    else:
        _log(log_fn, "WARN claude primary login: credentials file busy; refreshed login "
                     "kept (%s) and retried next request" % ("journal" if journaled else "memory"))


def _records(path: Path, file_refresh, log_fn):
    """(record that supersedes the file as it is now, or None; blocked).

    ``blocked`` means a journal exists but could not be read right now: it may
    hold the only valid refresh token, so no new grant may be made."""
    journal = _journal_path(path)
    chosen = None
    memory = _MEMORY.get(str(path))
    if memory is not None:
        if memory.get("fileRefreshToken") == file_refresh:
            chosen = memory
        else:
            _MEMORY.pop(str(path), None)
    try:
        raw = journal.read_text(encoding="utf-8")
    except FileNotFoundError:
        return chosen, False
    except OSError:
        return chosen, chosen is None
    try:
        disk = json.loads(raw)
        _oauth(disk["credentials"])
        base = disk["fileRefreshToken"]
    except (ValueError, KeyError, TypeError, PrimaryLoginError):
        _log(log_fn, "WARN claude primary login: malformed refresh journal discarded")
        disk, base = None, None
    if disk is not None and base == file_refresh:
        # The memory copy, when it also matches, was made after this journal
        # (it exists only because writing a journal failed).
        return (chosen or disk), False
    try:
        journal.unlink()  # older lineage or malformed
    except OSError:
        pass
    return chosen, False


def _grant(oauth, http, token_urls, client_id):
    from backends.claude_auth import _invalid_grant  # noqa: PLC0415
    scopes = oauth.get("scopes")
    payload = {
        "grant_type": "refresh_token",
        "refresh_token": oauth["refreshToken"],
        "client_id": oauth.get("clientId") or client_id,
    }
    if isinstance(scopes, list) and scopes:
        payload["scope"] = " ".join(str(scope) for scope in scopes)
    status = None
    for url in token_urls:
        try:
            response = http.post(url, json=payload, timeout=15.0)
        except Exception:
            continue
        status = response.status_code
        try:
            body = response.json()
        except Exception:
            body = None
        if 200 <= status < 300 and isinstance(body, dict) and body.get("access_token"):
            return body
        if 400 <= status < 500 and _invalid_grant(body):
            raise PrimaryLoginError("refresh token rejected (invalid_grant); run /login")
        if status not in (404, 405, 410):
            break
    raise PrimaryLoginError("refresh failed (HTTP %s)" % status)


def _refreshed(oauth, body, now):
    updated = dict(oauth)
    updated["accessToken"] = body["access_token"]
    rotated = body.get("refresh_token")
    if isinstance(rotated, str) and rotated:
        updated["refreshToken"] = rotated
    lifetime = body.get("expires_in")
    if isinstance(lifetime, bool) or not isinstance(lifetime, (int, float)) or lifetime <= 0:
        lifetime = 3600
    updated["expiresAt"] = int((now + float(lifetime)) * 1000)
    refresh_lifetime = body.get("refresh_token_expires_in")
    if isinstance(refresh_lifetime, (int, float)) and not isinstance(refresh_lifetime, bool) \
            and refresh_lifetime > 0:
        updated["refreshTokenExpiresAt"] = int((now + float(refresh_lifetime)) * 1000)
    scope = body.get("scope")
    if isinstance(scope, str) and scope.strip():
        updated["scopes"] = scope.split()
    return updated


def fresh_access_token(credentials_path=None, *, http=None, now=None, log_fn=None,
                       token_urls=None, client_id=None) -> str:
    """The saved login's access token, refreshed first when it is about to
    expire and nobody else has refreshed it. Raises PrimaryLoginError (or
    SavedLoginError) when there is no token at all; a failed refresh returns
    the current token so the caller still sends what Claude Code would."""
    now = now or time.time
    value, source = load_saved_login(credentials_path=credentials_path)
    oauth, token = _oauth(value)
    if credentials_path is not None:
        path = Path(credentials_path).expanduser()
    elif source.endswith(CREDENTIALS_NAME):
        path = Path(source)
    else:
        return token  # Keychain: native sessions own its refresh.
    journal = _journal_path(path)
    due = _needs_refresh(oauth, now()) and bool(oauth.get("refreshToken"))
    if not due and not journal.exists() and str(path) not in _MEMORY:
        return token
    key = str(path)
    with _LOCK:
        config_dir = path.parent
        locks = [_DirLock(config_dir / ".oauth_refresh.lock", now),
                 _DirLock(_legacy_lock_path(config_dir), now)]
        deadline = now() + LOCK_WAIT_S
        try:
            for lock in locks:
                if not lock.acquire(deadline):
                    # Someone else is refreshing; their token lands on disk.
                    return token
            with _Heartbeat(locks):
                value, _source = load_saved_login(credentials_path=path)
                disk_oauth, disk_token = _oauth(value)
                file_refresh = disk_oauth.get("refreshToken")
                record, blocked = _records(path, file_refresh, log_fn)
                if record is not None:
                    # Our own earlier refresh that the file never took: apply it
                    # now if the file lets us, and use it either way.
                    value = record["credentials"]
                    if _write_if_unchanged(path, value, file_refresh, locks) == "written":
                        _drop_records(path, _journal_path(path))
                        # The file now holds the record's token: that is the
                        # lineage any further grant supersedes.
                        file_refresh = (value.get("claudeAiOauth") or {}).get("refreshToken")
                        _log(log_fn, "claude primary login: journaled refresh applied")
                elif disk_token != token:
                    return disk_token  # refreshed meanwhile, as Claude Code checks
                oauth, current = _oauth(value)
                if blocked:
                    return current
                for lock in locks:
                    lock.touch()  # never start a grant after losing a lock
                if not all(lock.held for lock in locks):
                    return current
                if not _needs_refresh(oauth, now()) or not oauth.get("refreshToken"):
                    return current
                if now() - _FAILED_AT.get(key, -FAILURE_BACKOFF_S) < FAILURE_BACKOFF_S:
                    return current
                if token_urls is None or client_id is None:
                    from backends.claude_login import CLIENT_ID, TOKEN_URLS  # noqa: PLC0415
                    token_urls = token_urls or TOKEN_URLS
                    client_id = client_id or CLIENT_ID
                owned = http is None
                if owned:
                    import httpx  # noqa: PLC0415
                    http = httpx.Client()
                try:
                    body = _grant(oauth, http, token_urls, client_id)
                except PrimaryLoginError as exc:
                    _FAILED_AT[key] = now()
                    _log(log_fn, "WARN claude primary login refresh failed: %s" % exc)
                    return current
                finally:
                    if owned:
                        http.close()
                updated = dict(value)
                updated["claudeAiOauth"] = _refreshed(oauth, body, now())
                # Persist even if a lock was lost meanwhile: the rotated
                # refresh token is now the only valid one. The file is swapped
                # only while it still holds file_refresh (a /login wins).
                _persist(path, updated, file_refresh, locks, log_fn)
                _FAILED_AT.pop(key, None)
                _log(log_fn, "claude primary login refreshed (expires in %ds)" % int(
                    _expires_s(updated["claudeAiOauth"]) - now()))
                return updated["claudeAiOauth"]["accessToken"]
        finally:
            for lock in reversed(locks):
                lock.release()


__all__ = ["PrimaryLoginError", "SavedLoginError", "fresh_access_token"]
