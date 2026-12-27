"""Shared by the Dot desk and proxy. Keep this module stdlib-only and standalone."""
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
import hashlib
import http.client
import json
import logging
import os
import tempfile
import threading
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
_failed = {}
_failed_lock = threading.Lock()


LEGACY_ROOT = 'dotjjonku'   # the profile folder's name before 2026-12-17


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


@contextmanager
def locked(home, *, wait=True):
    # A stable sidecar survives auth.json replacement. Closing releases the OS lock
    # even after a crash. Windows byte-range locks can extend past EOF.
    with (home / 'refresh.lock').open('a+b') as stream:
        if os.name == 'nt':
            import msvcrt
            stream.seek(0)
            deadline = time.monotonic() + LOCK_WAIT_S
            while True:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except PermissionError:
                    if not wait or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            try:
                yield
            finally:
                # Closing may release the lock late; unlock explicitly.
                stream.seek(0)
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
        else:
            import fcntl
            fcntl.flock(stream, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)


def _exchange(refresh):
    body = urlencode({'grant_type': 'refresh_token', 'refresh_token': refresh, 'client_id': CLIENT_ID})
    conn = http.client.HTTPSConnection('auth.openai.com', timeout=EXCHANGE_TIMEOUT_S)
    try:
        conn.request('POST', '/oauth/token', body, {'Content-Type': 'application/x-www-form-urlencoded'})
        response = conn.getresponse()
        if response.status != 200:
            raise RefreshError()
        return json.loads(response.read(256 * 1024))
    finally:
        conn.close()


def _save(path, data):
    data['last_refresh'] = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    stream = tempfile.NamedTemporaryFile(dir=path.parent, mode='w', encoding='utf-8', delete=False)
    try:
        with stream:
            json.dump(data, stream, indent=2)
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


def current(home, validate):
    """Validate the pinned account before exchange and again before publishing.
    The common fresh path is read-only. Re-read under lock after waiting for another writer.
    """
    path = home / 'auth.json'
    data = json.loads(path.read_text(encoding='utf-8'))
    if validate(data) > time.time() + MARGIN:
        return data
    try:
        with locked(home):
            data = json.loads(path.read_text(encoding='utf-8'))
            if validate(data) > time.time() + MARGIN:
                return data
            grant = data['tokens']
            account = grant['account_id']
            refresh = grant['refresh_token']
            if not isinstance(refresh, str) or not refresh:
                raise RefreshError()
            mark = (str(path), hashlib.sha256(refresh.encode('utf-8')).hexdigest())
            with _failed_lock:
                if time.monotonic() - _failed.get(mark, -FAILURE_HOLD_S) < FAILURE_HOLD_S:
                    raise RefreshError()
            try:
                reply = _exchange(refresh)
                if not reply.get('access_token') or reply.get('account_id', account) != account:
                    raise RefreshError()
                for key in ('access_token', 'refresh_token', 'id_token'):
                    if reply.get(key):
                        if not isinstance(reply[key], str):
                            raise RefreshError()
                        grant[key] = reply[key]
                # Account and pin checks gate the write; a grant for another account is never stored.
                expiry = validate(data)
                # Refresh tokens are single-use: once exchanged, keep the rotation even if the new
                # access token is short-lived, or the next sign-in is forced.
                _save(path, data)
                if expiry <= time.time() + MARGIN:
                    rotated = grant['refresh_token'].encode('utf-8')
                    with _failed_lock:
                        _failed[(str(path), hashlib.sha256(rotated).hexdigest())] = time.monotonic()
                    raise RefreshError()
            except BaseException:
                with _failed_lock:
                    _failed[mark] = time.monotonic()
                raise
    except Exception:
        raise RefreshError() from None
    logging.getLogger(__name__).warning('Dot refresh account=%s exp=%d',
                                        hashlib.sha256(account.encode('ascii')).hexdigest()[:12], expiry)
    return data
