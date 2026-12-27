#!/usr/bin/env python3
"""codex-bridge backend: OpenCode Zen / Go API-key credential store.

The OpenCode Go gateway authenticates with a console-issued API key (no OAuth,
no refresh), so this store is deliberately much smaller than
``antigravity_auth``: one file, one secret, read on every request.

Interface for proxy.py / dashboard
----------------------------------
  OpencodeAuthError                classified credential failure
  default_auth_file()              ~/.codex-bridge/opencode-auth.json
                                   (override: OPENCODE_AUTH_FILE)
  auth_header_name()               single chokepoint for the header NAME
  auth_header_value(api_key)       single chokepoint for the header VALUE
  OpencodeAuth
      .get()                       {"api_key": ...}; raises when absent
      .set_api_key(key, label="")  atomic write + Windows ACL hardening;
                                   refuses a target that declares another
                                   store's ``type`` (see _foreign_declaration)
      .clear()                     forget the stored key
      .status()                    non-secret snapshot for the dashboard
  accounts_dir()                   ~/.codex-bridge/opencode-accounts
                                   (override: OPENCODE_ACCOUNTS_DIR)
  OpenCodeAccountStore             N console accounts, one key each, one file
                                   per account; adding one never rewrites
                                   another (see the section at the bottom)
  absorb_legacy_key()              seed the account store from the single-key
                                   file without disturbing it

Deliberate design points
------------------------
* ``get()`` re-reads the file on every call, so replacing the key from the
  dashboard takes effect without restarting the proxy (a restart would kill
  every in-flight worker stream).
* The file carries a ``type`` tag; a credential file written by another leg is
  refused outright, so codex / Claude / Antigravity tokens can never leak here.
* Header name and value live in two one-line functions. The upstream docs do
  not specify the header (they only say "copy your API key"), so if the
  Bearer-style guess is ever contradicted the change is a single line, not a
  hunt through the request builder.
* Nothing here ever logs, echoes, or returns key material outside ``get()``.
"""
import getpass
import json
import logging
import os
import re
import secrets
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from bridge_settings import settings_lock
from backends.private_acl import private_json_children, try_private_acl

# Type tag: refuse to consume any other leg's credential file.
STORE_TYPE = "opencode-apikey"

# The stored-secret schema version, so a later format change is detectable.
STORE_VERSION = 1

# Per-account store (one console account, one key, one file). Tagged with
# ``bridge_store`` the way claude_pool tags its account files, and kept
# deliberately distinct from STORE_TYPE so neither store can read the other's
# files even though they can share a directory tree.
ACCOUNT_STORE_TYPE = "opencode-account-v1"
ACCOUNT_STORE_VERSION = 1


class OpencodeAuthError(Exception):
    """Missing / unusable OpenCode credentials."""


def default_auth_file():
    override = os.environ.get("OPENCODE_AUTH_FILE")
    if override:
        return Path(override)
    home = os.environ.get("CODEX_BRIDGE_HOME")
    base = Path(home) if home else Path.home() / ".codex-bridge"
    return base / "opencode-auth.json"


def accounts_dir():
    """Directory holding one JSON file per console account.

    Same resolution shape as ``default_auth_file``: an explicit override wins,
    then the bridge home, then the real home.
    """
    override = os.environ.get("OPENCODE_ACCOUNTS_DIR")
    if override:
        return Path(override)
    home = os.environ.get("CODEX_BRIDGE_HOME")
    base = Path(home) if home else Path.home() / ".codex-bridge"
    return base / "opencode-accounts"


def new_account_id():
    """A fresh account id. Random, never derived from the key: an id derived
    from key material would leak a little of it into logs and filenames."""
    return "oc-" + secrets.token_hex(4)


# ---------------------------------------------------------------------------
# Auth header chokepoint (A1)
# ---------------------------------------------------------------------------
#
# The OpenCode Zen/Go docs (checked 2026-08-07) document the endpoints and that
# a console-issued API key exists, but never name the HTTP header. Every
# third-party integration of the same gateway (Zed, Mastra, the AI SDK
# openai-compatible provider) sends the OpenAI-standard
# ``Authorization: Bearer <key>``, and the endpoint is OpenAI-compatible, so
# that is what we send. Both halves are isolated here: if a live 401 ever proves
# otherwise, the fix is one of these two returns.

def auth_header_name():
    return "Authorization"


def auth_header_value(api_key):
    return "Bearer %s" % (api_key or "")


def auth_headers(api_key):
    """The complete auth header mapping for one upstream request."""
    return {auth_header_name(): auth_header_value(api_key)}


# ---------------------------------------------------------------------------
# Storage helpers (mirrors claude_pool._harden_path / _atomic_write_json)
# ---------------------------------------------------------------------------

# Re-hardening a directory re-propagates its ACL to every descendant: ~6 s over
# the bridge home's 18K entries (measured 2026-10-20), on every state write and
# inside the pool lock, so each new OpenCode conversation waited ~8 s before its
# upstream call. A directory's ACL does not drift by itself; harden each one
# once per process. Files keep their per-write hardening (~0.05 s).
_HARDENED_DIRS = set()
_HARDENED_LOCK = threading.Lock()


def _dir_key(path):
    """Path plus file identity, so a directory deleted and recreated at the
    same path is hardened again. None (always harden) when it cannot be read."""
    try:
        return (os.path.normcase(os.path.abspath(str(path))), os.stat(path).st_ino)
    except OSError:
        return None


def _harden_path(path, directory=False):
    """Best-effort user-only permissions. Never raises: a hardening failure
    must not make credential persistence fail."""
    key = _dir_key(path) if directory else None
    if key is not None:
        with _HARDENED_LOCK:
            if key in _HARDENED_DIRS:
                return
    try:
        os.chmod(path, 0o700 if directory else 0o600)
    except OSError:
        pass
    if os.name != "nt":
        return
    if try_private_acl(path, directory) and (not directory or private_json_children(path)):
        if key is not None:
            with _HARDENED_LOCK:
                _HARDENED_DIRS.add(key)
        return
    try:
        username = os.environ.get("USERNAME") or getpass.getuser()
    except Exception:
        username = ""
    if not username:
        return
    grant = "%s:(OI)(CI)F" % username if directory else "%s:(F)" % username
    try:
        completed = subprocess.run(
            ["icacls", str(path), "/inheritance:r", "/grant:r", grant],
            capture_output=True, timeout=10, check=False,
            # pythonw.exe has no console: spawning one would flash a window.
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return
    if key is not None and completed.returncode == 0:
        with _HARDENED_LOCK:
            _HARDENED_DIRS.add(key)


def _atomic_write_json(target, data, prefix=".opencode-auth.", *, harden=True):
    """Atomic, hardened JSON write. ``prefix`` names the temp file so a second
    writer of a different kind (the pool state in ``opencode_pool``) is
    identifiable in the directory listing instead of masquerading as a
    credential file; the default keeps every existing caller unchanged.

    Transactional callers prepare the hardened directory before locking and
    harden the replaced file after unlocking, passing ``harden=False`` here so
    slow ACL subprocesses cannot exhaust another writer's file-lock wait.
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    if harden:
        _harden_path(target.parent, directory=True)
    fd, tmp = tempfile.mkstemp(prefix=prefix, suffix=".tmp",
                               dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # Windows readers can briefly deny replacement. Keep the same synced
        # file and writer lock; never fall back to truncating the destination.
        for attempt in range(4):
            try:
                os.replace(tmp, target)
                break
            except PermissionError as exc:
                if attempt == 3 or getattr(exc, 'winerror', None) not in (5, 32):
                    raise
                time.sleep(0.01 * (2 ** attempt))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    if harden:
        _harden_path(target)


def _iso(ts):
    try:
        return datetime.fromtimestamp(
            float(ts), tz=timezone.utc).astimezone().isoformat(timespec="seconds")
    except (OverflowError, OSError, ValueError, TypeError):
        return ""


def key_fingerprint(api_key):
    """Non-secret display handle for a stored key: length plus the last four
    characters, the way a payment form shows a card. Never enough to
    reconstruct the key, always enough to tell two keys apart."""
    key = api_key if isinstance(api_key, str) else ""
    if len(key) < 8:
        return ""
    return "…%s (%d chars)" % (key[-4:], len(key))


class OpencodeAuth:
    """Isolated OpenCode API-key store.

    Unlike the OAuth legs there is nothing to refresh, so ``get()`` simply
    re-reads the file. That read-per-request is the point: the dashboard can
    replace the key while workers are streaming, and the next request picks it
    up without a proxy restart.
    """

    def __init__(self, path=None):
        self.path = Path(path) if path else default_auth_file()
        self.lock = threading.Lock()

    @contextmanager
    def _transaction(self):
        # Order everywhere: instance lock -> cross-process sidecar lock.
        # Lock the sidecar, not the JSON inode replaced by atomic writes.
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            _harden_path(self.path.parent, directory=True)
            with settings_lock(self.path.with_name(self.path.name + ".lock")):
                yield

    # -- storage ------------------------------------------------------------

    def _read(self):
        """Parsed credential dict, or None when missing/corrupt/foreign."""
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        declared = data.get("type")
        if declared is not None and declared != STORE_TYPE:
            return None  # never consume codex / Claude / antigravity credentials
        return data

    def _foreign_declaration(self):
        """The ``type`` of a file on disk that belongs to some OTHER store, or
        None when there is nothing here worth preserving.

        A lenient read needs a guarded write. ``_read`` already refuses a
        foreign tag, but ``set_api_key``'s ``os.replace`` landed on it anyway,
        so pointing OPENCODE_AUTH_FILE at a pool account file destroyed that
        account's key with no error anywhere -- and an overwritten API key is
        gone for good. The test is the exact mirror of ``_read``'s barrier, and
        no wider: missing, empty, untagged, null-tagged and corrupt files all
        answer None, because that is the rollback route and it must stay as
        writable as it has always been.
        """
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        declared = data.get("type")
        if declared is None or declared == STORE_TYPE:
            return None
        return declared

    def _stored_key(self):
        data = self._read()
        if not isinstance(data, dict):
            return ""
        key = data.get("api_key")
        return key.strip() if isinstance(key, str) else ""

    # -- public API ---------------------------------------------------------

    def get(self, force_refresh=False):
        """Credentials for one request. ``force_refresh`` exists so this object
        is drop-in compatible with the other legs' auth providers; an API key
        has nothing to refresh, so it simply re-reads (which every call does
        anyway)."""
        key = self._stored_key()
        if not key:
            raise OpencodeAuthError(
                "no OpenCode API key at %s - add one from the bridge dashboard"
                % self.path)
        return {"api_key": key}

    def set_api_key(self, api_key, label=""):
        """Store (or replace) the API key. Returns the non-secret status."""
        key = api_key.strip() if isinstance(api_key, str) else ""
        if not key:
            raise OpencodeAuthError("API key is required")
        if any(ch.isspace() for ch in key):
            raise OpencodeAuthError("API key must not contain whitespace")
        with self._transaction():
            foreign = self._foreign_declaration()
            if foreign is not None:
                # Never quotes the key (see _clean_account_id's note: proxy.py
                # ships str(e) into HTTP bodies and request-stats.jsonl); the
                # declared tag is not secret and is the one fact the operator
                # needs to see.
                raise OpencodeAuthError(
                    "%s belongs to another credential store (type=%.40s) - "
                    "refusing to overwrite it" % (self.path, str(foreign)))
            previous = self._read() or {}
            record = {
                "type": STORE_TYPE,
                "version": STORE_VERSION,
                "api_key": key,
                "label": str(label or previous.get("label") or ""),
                "updated_at": time.time(),
            }
            _atomic_write_json(self.path, record, harden=False)
        _harden_path(self.path)
        return self.status()

    def clear(self):
        """Forget the stored key. Removing a file that is not ours, or that
        does not exist, is a no-op rather than an error."""
        with self._transaction():
            if self._read() is None and self.path.exists():
                # Foreign or corrupt file: leave it alone rather than deleting
                # another leg's credentials.
                return self.status()
            try:
                os.unlink(self.path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                raise OpencodeAuthError(
                    "could not remove %s: %s" % (self.path, type(exc).__name__))
        return self.status()

    def configured(self):
        return bool(self._stored_key())

    def status(self):
        """Non-secret snapshot (never contains key material)."""
        data = self._read()
        key = ""
        if isinstance(data, dict) and isinstance(data.get("api_key"), str):
            key = data["api_key"].strip()
        if not key:
            return {
                "configured": False,
                "ready": False,
                "path": str(self.path),
                "reason": "no API key stored",
            }
        try:
            updated_at = float(data.get("updated_at") or 0)
        except (TypeError, ValueError):
            updated_at = 0.0
        return {
            "configured": True,
            "ready": True,
            "label": str(data.get("label") or ""),
            "key_fingerprint": key_fingerprint(key),
            "updated_at": updated_at,
            "updated_at_iso": _iso(updated_at),
            "path": str(self.path),
        }


# ---------------------------------------------------------------------------
# Per-account store (N console accounts, one key each)
# ---------------------------------------------------------------------------
#
# ``OpencodeAuth`` above stays exactly as it is: it remains the rollback route,
# and ``set_api_key`` deliberately keeps its replace-the-whole-file semantics.
# The pool needs the opposite -- adding an account must never touch another
# account's key -- so it gets its own store, one file per account, and appends.


def _clean_api_key(api_key):
    """Validate a key the way ``OpencodeAuth.set_api_key`` does."""
    key = api_key.strip() if isinstance(api_key, str) else ""
    if not key:
        raise OpencodeAuthError("API key is required")
    if any(ch.isspace() for ch in key):
        raise OpencodeAuthError("API key must not contain whitespace")
    return key


# An account id is also a filename, and it is the argument most likely to be
# handed a key by a caller that slipped a column (``store.get(row["api_key"])``).
# Pinning it to the exact shape ``new_account_id`` produces does both jobs at
# once: no path separator can appear in it, and no key can reach a message. That
# matters because proxy.py ships ``str(e)`` from here into the HTTP 401 body and
# into request-stats.jsonl, where a leaked key would be irreversible -- so none
# of the raises below quote their argument.
_ACCOUNT_ID_RE = re.compile(r"^oc-[0-9a-f]{8}$")


def _clean_account_id(account_id):
    """The account id, or a raise whose message never contains the argument."""
    value = account_id.strip() if isinstance(account_id, str) else ""
    if not value:
        raise OpencodeAuthError("an OpenCode account id is required")
    if not _ACCOUNT_ID_RE.match(value):
        raise OpencodeAuthError(
            "malformed OpenCode account id "
            "(expected oc- followed by 8 hex characters)")
    return value


class OpenCodeAccountStore:
    """One JSON file per OpenCode console account.

    Every write is atomic and hardened exactly like the single-key store, and
    every read re-reads from disk so the dashboard can add or rotate an account
    while workers are streaming.
    """

    #: Written into every file and checked on every read, so two gateways'
    #: stores can never consume each other's accounts even if they were
    #: pointed at one directory. A subclass serving a different gateway
    #: overrides this, and that override is the whole barrier -- see
    #: ``commandcode_accounts.CommandCodeAccountStore``.
    STORE_TYPE = ACCOUNT_STORE_TYPE
    #: Gateway name for the messages an operator reads.
    LABEL = "OpenCode"
    #: Account ids are namespaced per gateway too, so a CommandCode account is
    #: never called ``oc-…`` and two stores sharing a directory cannot even
    #: generate the same filename. Both are overridden together: a subclass
    #: that changed one and not the other would mint ids its own validator
    #: rejects.
    ID_PREFIX = "oc-"
    ID_RE = _ACCOUNT_ID_RE

    def __init__(self, directory=None):
        self.directory = Path(directory) if directory else self.default_directory()
        self.lock = threading.Lock()
        self._warned_numeric_paths = set()

    @contextmanager
    def _transaction(self):
        """Instance lock -> directory sidecar lock; disk I/O only inside.

        One shared lock covers every account mutation, including the existence
        and ordinal checks when adding. Readers need no transaction: writes
        atomically replace complete records. Pool transactions may read these
        records but never acquire this lock, and no credential transaction calls
        back into the pool.
        """
        with self.lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            _harden_path(self.directory, directory=True)
            with settings_lock(self.directory / ".accounts.lock"):
                yield

    @classmethod
    def default_directory(cls):
        return accounts_dir()

    @classmethod
    def new_account_id(cls):
        """A fresh id in THIS store's namespace. Random, never derived from
        the key -- an id derived from key material would leak a little of it
        into logs and filenames."""
        return cls.ID_PREFIX + secrets.token_hex(4)

    @classmethod
    def clean_account_id(cls, account_id):
        """The id, or a raise whose message never contains the argument."""
        value = account_id.strip() if isinstance(account_id, str) else ""
        if not value:
            raise OpencodeAuthError(
                "a %s account id is required" % cls.LABEL)
        if not cls.ID_RE.match(value):
            raise OpencodeAuthError(
                "malformed %s account id (expected %s followed by 8 hex "
                "characters)" % (cls.LABEL, cls.ID_PREFIX))
        return value

    # -- storage ------------------------------------------------------------

    def path_for(self, account_id):
        return self.directory / ("%s.json" % self.clean_account_id(account_id))

    def _read_path(self, path):
        """Parsed account record, or None when missing/corrupt/foreign."""
        try:
            with open(path, encoding="utf-8") as stream:
                data = json.load(stream)
        except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        if data.get("bridge_store") != self.STORE_TYPE:
            return None  # never consume another store's file
        declared = data.get("type")
        if declared is not None and declared != self.STORE_TYPE:
            return None  # lenient on v1 files written before the second tag
        # Filename and record must agree, the way claude_pool._valid_file_id
        # insists: otherwise two files can claim one account_id and the pool
        # sees one id twice with two different keys.
        if str(data.get("account_id") or "") != path.stem:
            return None
        return data

    def _read(self, account_id):
        return self._read_path(self.path_for(account_id))

    def _records(self):
        """(path, record) for every readable account file, unsorted."""
        out = []
        try:
            paths = sorted(self.directory.glob("*.json"))
        except OSError:
            return out
        for path in paths:
            record = self._read_path(path)
            if record is None:
                continue  # unreadable or foreign: skipped, never raised
            out.append((path, record))
        return out

    @staticmethod
    def _int(value, default=0):
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    def _status(self, record, path):
        """Non-secret snapshot of one account (never contains key material)."""
        key = record.get("api_key")
        key = key.strip() if isinstance(key, str) else ""
        try:
            updated_at = float(record.get("updated_at") or 0)
        except (TypeError, ValueError):
            updated_at = 0.0
        return {
            "account_id": str(record.get("account_id") or path.stem),
            "ordinal": self._int(record.get("ordinal")),
            "label": str(record.get("label") or ""),
            # The record's ``priority`` is an ADD-TIME SEED, not a live value:
            # the live one is owned by the pool state (opencode_pool.py, §9.1 of
            # notes/oc-pool-contract.md). The key is named for what it is --
            # ``priority`` here would be read as current by the next caller and
            # would put a second, stale truth on the dashboard.
            "priority_seed": self._int(record.get("priority")),
            "key_fingerprint": key_fingerprint(key),
            "needs_replacement": not bool(key),
            "credential_generation": self._int(record.get("credential_generation"), 1),
            "updated_at": updated_at,
            "updated_at_iso": _iso(updated_at),
            "path": str(path),
        }

    # -- public API ---------------------------------------------------------

    def add_account(self, api_key, label="", *, account_id=None, ordinal=None,
                    priority=0):
        """Append one account. Never reads or rewrites another account's file."""
        key = _clean_api_key(api_key)
        with self._transaction():
            existing = self._records()
            if account_id is None:
                taken = {str(record.get("account_id") or path.stem)
                         for path, record in existing}
                new_id = self.new_account_id()
                while new_id in taken:
                    new_id = self.new_account_id()
            else:
                new_id = self.clean_account_id(account_id)
                # Existence is decided by the FILE, never by a record that
                # happens to parse: a foreign or corrupt file sitting at that
                # path is still taken, and _atomic_write_json's os.replace would
                # destroy it silently. remove_account already refuses it.
                if self.path_for(new_id).exists():
                    raise OpencodeAuthError(
                        "that %s account id is taken" % self.LABEL)
            if ordinal is None:
                ordinals = [self._int(record.get("ordinal")) for _, record in existing]
                ordinal = max(ordinals) + 1 if ordinals else 0
            record = {
                "bridge_store": self.STORE_TYPE,
                # Also carried as ``type`` so the barrier works in BOTH
                # directions: OpencodeAuth._read lets a file with no ``type``
                # key through, so without this an account file handed to
                # OPENCODE_AUTH_FILE would be consumed, rewritten and cleared by
                # the single-key store.
                "type": self.STORE_TYPE,
                "version": ACCOUNT_STORE_VERSION,
                "account_id": new_id,
                "ordinal": self._int(ordinal),
                "label": str(label or ""),
                "priority": self._int(priority),
                "api_key": key,
                "credential_generation": 1,
                "updated_at": time.time(),
            }
            path = self.path_for(new_id)
            _atomic_write_json(path, record, harden=False)
        _harden_path(path)
        return self._status(record, path)

    def replace_key(self, account_id, api_key):
        """Rotate one account's key in place: everything else is preserved and
        ``credential_generation`` advances so a cached header can be spotted."""
        key = _clean_api_key(api_key)
        with self._transaction():
            record = self._read(account_id)
            if record is None:
                raise OpencodeAuthError("unknown %s account" % self.LABEL)
            updated = dict(record)
            # A v1 file written before the second tag existed gets it here.
            updated["type"] = self.STORE_TYPE
            updated["api_key"] = key
            updated["credential_generation"] = self._int(
                record.get("credential_generation"), 1) + 1
            updated["updated_at"] = time.time()
            path = self.path_for(account_id)
            _atomic_write_json(path, updated, harden=False)
        _harden_path(path)
        return self._status(updated, path)

    def set_label(self, account_id, label):
        """Rename one account in place. Nothing else changes: the key, the
        generation and the ordinal stay, so a rename is never a credential
        event (owner 2026-09-14: "계정 이름 변경 기능 하나만")."""
        with self._transaction():
            record = self._read(account_id)
            if record is None:
                raise OpencodeAuthError("unknown %s account" % self.LABEL)
            updated = dict(record)
            updated["type"] = self.STORE_TYPE
            updated["label"] = str(label or "")
            updated["updated_at"] = time.time()
            path = self.path_for(account_id)
            _atomic_write_json(path, updated, harden=False)
        _harden_path(path)
        return self._status(updated, path)

    def remove_account(self, account_id):
        """Forget one account. False when it was not there; a file carrying a
        foreign tag is left untouched rather than deleted."""
        with self._transaction():
            path = self.path_for(account_id)
            if self._read_path(path) is None:
                return False
            try:
                os.unlink(path)
            except FileNotFoundError:
                return False
            except OSError as exc:
                raise OpencodeAuthError(
                    "could not remove %s: %s" % (path, type(exc).__name__))
        return True

    def get(self, account_id):
        """Credentials for one request, mirroring ``OpencodeAuth.get()``."""
        record = self._read(account_id)
        if record is None:
            raise OpencodeAuthError("unknown %s account" % self.LABEL)
        key = record.get("api_key")
        key = key.strip() if isinstance(key, str) else ""
        if not key:
            raise OpencodeAuthError(
                "no API key stored for that %s account" % self.LABEL)
        return {"api_key": key}

    def credential_generation(self, account_id):
        record = self._read(account_id)
        if record is None:
            raise OpencodeAuthError("unknown %s account" % self.LABEL)
        return self._int(record.get("credential_generation"), 1)

    def list_accounts(self):
        """Every readable account, in selection order. Non-secret."""
        rows = []
        for path, record in self._records():
            try:
                rows.append(self._status(record, path))
            except OverflowError:
                # One hand-edited numeric field must not hide healthy keys.
                # Do not quote the record: it contains credential material.
                if path not in self._warned_numeric_paths:
                    self._warned_numeric_paths.add(path)
                    logging.getLogger(__name__).warning(
                        "Skipping %s account with invalid numeric metadata: %s",
                        self.LABEL, path.name)
        rows.sort(key=lambda row: (row["priority_seed"], row["ordinal"],
                                   row["account_id"]))
        return rows

    def configured(self):
        return bool(self._records())

    def _account_id_holding(self, api_key):
        """Account id whose stored key equals ``api_key``, else "". Used only to
        keep the legacy absorb idempotent; never returns key material."""
        key = api_key.strip() if isinstance(api_key, str) else ""
        if not key:
            return ""
        for path, record in self._records():
            stored = record.get("api_key")
            stored = stored.strip() if isinstance(stored, str) else ""
            if stored and stored == key:
                return str(record.get("account_id") or path.stem)
        return ""


def absorb_legacy_key(auth=None, store=None):
    """Seed the account store from the single-key file, once.

    The legacy file is READ ONLY here. It stays on disk untouched because it is
    the rollback route: if the pool has to be switched off, the old single-key
    path must still find its key exactly where it left it.

    Returns the account id holding the legacy key, or None when there is no
    legacy key to absorb. Idempotent: a second call finds the account the first
    one created and writes nothing.
    """
    auth = auth if auth is not None else OpencodeAuth()
    store = store if store is not None else OpenCodeAccountStore()
    try:
        key = auth.get()["api_key"]
    except OpencodeAuthError:
        return None
    if not key:
        return None
    existing = store._account_id_holding(key)
    if existing:
        return existing
    label = str(auth.status().get("label") or "")
    return store.add_account(key, label=label, ordinal=0)["account_id"]
