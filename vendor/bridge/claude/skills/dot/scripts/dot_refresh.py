"""Shared by the Dot desk and proxy. Keep this module stdlib-only and standalone."""
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import http.client
import json
import logging
import os
import ssl
import stat
import tempfile
import time
from urllib.parse import urlencode

# proxy.CodexAuth.get / _refresh. Importing proxy would initialize the account pools.
MARGIN = 300
CLIENT_ID = 'app_EMoamEEZ73f0CkXaXp7hrann'
# Two socket operations of the exchange must end before a waiter on the lock gives up.
EXCHANGE_TIMEOUT_S = 10
LOCK_WAIT_S = 45
# A refused or unreachable refresh is not retried by every request; fail fast for a while.
FAILURE_HOLD_S = 60
# Windows readers without delete-sharing make os.replace fail briefly.
REPLACE_RETRY_S = 2.0
context_factory = None
LEGACY_ROOT = 'dotjjonku'   # the profile folder's name before 2026-12-17


def https_context() -> ssl.SSLContext:
    if context_factory is not None:
        return context_factory()
    ctx = ssl.create_default_context()
    if hasattr(ctx, 'set_alpn_protocols'):
        ctx.set_alpn_protocols(['http/1.1'])
    return ctx


def profile_root():
    """~/.codex-bridge/otorii. A profile still under the old folder name is moved there once; if an older
    process holds it open the move waits for a later call and the old folder keeps working."""
    base = Path.home() / '.codex-bridge'
    root, legacy = base / 'otorii', base / LEGACY_ROOT
    if root.exists() or not legacy.is_dir() or legacy.is_symlink():
        return root
    if os.environ.get('CODEX_BRIDGE_PROFILE_MIGRATION') == '0':   # the test suite: never move a real profile
        return legacy
    try:
        os.rename(legacy, root)
    except OSError:
        return legacy
    return root


class RefreshError(RuntimeError):
    """No endpoint response or credential material may escape this boundary."""

    def __init__(self, message='', *, reason='failed', cause=None):
        super().__init__(message)
        self.reason = reason
        self.cause = cause


@contextmanager
def locked(home, *, wait=True):
    # A stable sidecar survives auth.json replacement. Closing releases the OS lock
    # even after a crash. Windows byte-range locks can extend past EOF.
    path = home / 'refresh.lock'
    if path.is_symlink():
        raise PermissionError('unsafe refresh lock')
    flags = os.O_RDWR | os.O_CREAT | getattr(os, 'O_NOFOLLOW', 0)
    with os.fdopen(os.open(path, flags, 0o600), 'r+b') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise PermissionError('unsafe refresh lock')
        if os.name == 'nt':
            import msvcrt
        else:
            import fcntl
            os.fchmod(stream.fileno(), 0o600)
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                if os.name == 'nt':
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (BlockingIOError, PermissionError):
                if not wait:
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RefreshError('refresh lock timeout', reason='busy') from None
                time.sleep(min(0.05, remaining))
        try:
            yield
        finally:
            if os.name == 'nt':
                # Closing may release the lock late; unlock explicitly.
                stream.seek(0)
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


def _exchange(refresh):
    body = urlencode({'grant_type': 'refresh_token', 'refresh_token': refresh, 'client_id': CLIENT_ID})
    conn = http.client.HTTPSConnection('auth.openai.com', timeout=EXCHANGE_TIMEOUT_S, context=https_context())
    try:
        conn.request('POST', '/oauth/token', body, {'Content-Type': 'application/x-www-form-urlencoded'})
        response = conn.getresponse()
        if response.status in (400, 401, 403):
            raise RefreshError(reason='rejected')
        if response.status != 200:
            raise RefreshError(reason='network' if response.status == 429 or response.status >= 500 else 'failed')
        return json.loads(response.read(256 * 1024))
    finally:
        conn.close()


def _save(path, data):
    data['last_refresh'] = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    _atomic_write(path, json.dumps(data, indent=2))


def _atomic_write(path, text):
    stream = tempfile.NamedTemporaryFile(dir=path.parent, mode='w', encoding='utf-8', delete=False)
    try:
        with stream:
            if os.name != 'nt':
                os.fchmod(stream.fileno(), 0o600)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        deadline = time.monotonic() + REPLACE_RETRY_S
        while True:
            try:
                os.replace(stream.name, path)
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)
    except BaseException:
        os.unlink(stream.name)
        raise


def _cooling_down(path, digest):
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > 1024:
            return None
        failure = json.loads(path.read_text(encoding='utf-8'))
        when = failure['failed_at']
        reason = failure['reason']
        if (failure['token_sha256'] == digest
                and reason in ('busy', 'network', 'tls', 'rejected', 'persist', 'cooldown', 'invalid', 'failed')
                and type(when) in (int, float) and 0 <= time.time() - when < FAILURE_HOLD_S):
            return reason
    except (OSError, ValueError, TypeError, KeyError, OverflowError):
        pass
    return None


def _refresh_locked(path, data, validate):
    grant = data['tokens']
    account = grant['account_id']
    refresh = grant.get('refresh_token')
    if not isinstance(refresh, str) or not refresh:
        raise RefreshError(reason='invalid')
    digest = hashlib.sha256(refresh.encode('utf-8')).hexdigest()
    failed = path.with_name('refresh.failed')
    if stored := _cooling_down(failed, digest):
        raise RefreshError('refresh cooldown', reason='cooldown', cause=stored)

    try:
        reply = _exchange(refresh)
        if (not isinstance(reply, dict) or not reply.get('access_token')
                or reply.get('account_id', account) != account):
            raise RefreshError(reason='invalid')
        # Keep the original grant intact until the replacement has passed all identity checks.
        rotated = grant.copy()
        for key in ('access_token', 'refresh_token', 'id_token'):
            if key in reply:
                if not isinstance(reply[key], str) or not reply[key]:
                    raise RefreshError(reason='invalid')
                rotated[key] = reply[key]
        candidate = dict(data, tokens=rotated)
        try:
            expiry = validate(candidate)
        except Exception:
            raise RefreshError(reason='invalid') from None
    except RefreshError as exc:
        reason = exc.reason
    except ssl.SSLError:
        reason = 'tls'
    except (OSError, http.client.HTTPException):
        reason = 'network'
    except (ValueError, TypeError, RecursionError):
        reason = 'invalid'
    except Exception as exc:
        reason = 'tls' if getattr(exc, 'code', None) == 'tls_error' else 'failed'
    else:
        try:
            # Refresh tokens are single-use. Preserve a rotation even for a short-lived access token.
            _save(path, candidate)
            failed.unlink(missing_ok=True)
        except OSError:
            reason = 'persist'
        else:
            if expiry > time.time() + MARGIN:
                logging.getLogger(__name__).warning('Dot refresh account=%s exp=%d',
                                                    hashlib.sha256(account.encode('ascii')).hexdigest()[:12], expiry)
                return candidate
            digest = hashlib.sha256(rotated['refresh_token'].encode('utf-8')).hexdigest()
            reason = 'invalid'

    try:
        _atomic_write(failed, json.dumps({'token_sha256': digest, 'failed_at': time.time(), 'reason': reason}))
    except OSError:
        pass  # The same disk error can prevent recording a persistence failure.
    raise RefreshError(reason=reason) from None


def current(home, validate):
    """Validate the pinned account before exchange and again before publishing.
    The common fresh path is read-only. Re-read under lock after waiting for another writer.
    """
    path = home / 'auth.json'
    data = json.loads(path.read_text(encoding='utf-8'))
    exp = validate(data)
    if exp > time.time() + MARGIN:
        return data
    try:
        with locked(home):
            data = json.loads(path.read_text(encoding='utf-8'))
            exp = validate(data)
            if exp > time.time() + MARGIN:
                return data
            return _refresh_locked(path, data, validate)
    except RefreshError as exc:
        if exc.reason in ('network', 'tls', 'busy', 'cooldown') and exp > time.time() + 30:
            return data
        raise
