"""Free-tier OpenCode serving path.

Isolated from the account-keyed Go path in ``opencode.py``.
DeepSeek Free uses only the official OpenCode CLI. Legacy, unrelated rows
still use their original transport. Never fall back between free transports.

Selected ONLY by an explicit registry row with ``opencode_endpoint: "free"``
(which the registry pairs with ``wallet_class: "free"``). No account key is
read here, and the paid builders refuse that endpoint, so neither side can
carry the other's credential.

The public interface is ``iter_free_events`` which yields the same
``(kind, value)`` tuples as ``opencode.iter_events`` so the proxy's
existing SSE writer works unchanged.
"""
import hashlib
import json
import logging
import os
import random
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path

from . import opencode

logger = logging.getLogger("codex-bridge.opencode-free")

_RELAY_SCRIPT = str(Path(__file__).with_name("opencode_free_relay.js"))
FREE_ENDPOINT = "free"
# Pre-output retries only, like the paid ladder, but short: a free-tier 429
# is a shared quota that rarely clears within one request's patience.
RETRY_ATTEMPTS = 3
RETRY_MAX_S = 20.0


def effort_labels(body, wire_model):
    """Requested label (including Auto) and the actual CLI variant."""
    from . import opencode_cli
    if wire_model != opencode_cli.MODEL:
        return "", ""
    config = body.get("output_config")
    _, label = opencode.resolve_model(body["model"], config.get("effort") if isinstance(config, dict) else None)
    params = opencode._tier_params(wire_model, label, opencode.think_override(body))
    return label, params.get("reasoning_effort", opencode_cli.DEFAULT_VARIANT)


def is_free_model(wire_model, record=None):
    """True only for an explicit free-endpoint registry row."""
    if record is None:
        try:
            import model_registry
            record = model_registry.model("opencode", wire_model) or {}
        except Exception:
            return False
    return record.get("opencode_endpoint") == FREE_ENDPOINT


def _node():
    node = shutil.which("node")
    if not node:
        raise opencode.OpencodeError(
            503, "free-tier relay needs Node.js >= 18 on PATH")
    return node


def _spec_dir():
    # ASCII-only directory: the relay crashed on a non-ASCII temp path
    # (0xC0000409, measured 2026-10-16 under a Korean user profile).
    for candidate in (os.environ.get("CODEX_BRIDGE_FREE_RELAY_TMP"),
                      os.path.join(os.environ.get("PUBLIC", r"C:\Users\Public"),
                                   "codex-bridge-free")):
        if candidate:
            try:
                os.makedirs(candidate, exist_ok=True)
                return candidate
            except OSError:
                continue
    return tempfile.gettempdir()


class _RelayFailure(Exception):
    def __init__(self, error, retry_after=None):
        super().__init__(str(error))
        self.error = error
        self.retry_after = retry_after


# Bounded, process-local aliases keep private caller IDs off the wire. Existing
# OpenCode IDs pass through. Restarts/eviction lose aliases (documented gap).
_ID_LOCK = threading.Lock()
_IDS = OrderedDict()
_ID_LIMIT = 4096
_ID_TS = 0
_ID_COUNTER = 0
_BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def _wire_id(prefix, key=None):
    if isinstance(key, str) and re.fullmatch(prefix + r"_[0-9a-f]{12}[A-Za-z0-9]{14}", key):
        return key
    cache_key = (prefix, hashlib.sha256(str(key).encode("utf-8")).hexdigest()) if key else None
    global _ID_TS, _ID_COUNTER
    with _ID_LOCK:
        if cache_key in _IDS:
            _IDS.move_to_end(cache_key)
            return _IDS[cache_key]
        now = int(time.time() * 1000)
        _ID_COUNTER = _ID_COUNTER + 1 if now == _ID_TS else 1
        _ID_TS = now
        value = now * 0x1000 + _ID_COUNTER
        if prefix == "ses":
            value = ~value
        result = "%s_%012x%s" % (prefix, value & 0xffffffffffff,
                                 "".join(_BASE62[b % 62] for b in secrets.token_bytes(14)))
        if cache_key:
            _IDS[cache_key] = result
            while len(_IDS) > _ID_LIMIT:
                _IDS.popitem(last=False)
        return result


def _relay_identity(body, session_id=None, parent_session_id=None, request_id=None):
    """One OpenCode user-message ID per human turn, not per tool-loop request."""
    session = _wire_id("ses", session_id or opencode.conversation_key(body))
    user = None
    index = None
    for i, message in enumerate(body.get("messages") or []):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        # Anthropic encodes tool outputs as role=user; they are not new users.
        if isinstance(content, list) and content and all(
                isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            continue
        user, index = message, i
    supplied = request_id or (user or {}).get("id")
    key = supplied or (session + ":" + str(index) + ":" + json.dumps(
        user, sort_keys=True, separators=(",", ":"), ensure_ascii=True))
    result = {"session_id": session, "request_id": _wire_id("msg", key)}
    if parent_session_id:
        result["parent_session_id"] = _wire_id("ses", parent_session_id)
    return result


class _RelayControl:
    """Reach the child even while the reader is blocked in stdout.readline."""

    def __init__(self):
        self._lock = threading.Lock()
        self._cancelled = False
        self._proc = None

    def attach(self, proc):
        with self._lock:
            self._proc = proc
            if self._cancelled:
                self._kill()

    def _kill(self):
        if self._proc is not None and self._proc.poll() is None:
            try:
                self._proc.kill()
            except ProcessLookupError:
                pass  # the child exited between poll and kill

    def cancel(self):
        with self._lock:
            self._cancelled = True
            self._kill()


def _relay_lines(payload, identity=None, control=None):
    """Run the relay once; yield SSE lines as they arrive.

    Raises ``_RelayFailure`` before the first line when the upstream refused
    the request, so the caller can retry or surface it pre-output.
    """
    control = control or _RelayControl()
    spec = json.dumps({"payload": payload, **(identity or {})},
                      ensure_ascii=True, separators=(",", ":"))
    fd, spec_path = tempfile.mkstemp(suffix=".json", prefix="oc-free-",
                                     dir=_spec_dir())
    proc = None
    try:
        with os.fdopen(fd, "w", encoding="ascii") as fh:
            fh.write(spec)
        proc = subprocess.Popen(
            [_node(), _RELAY_SCRIPT, spec_path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        control.attach(proc)
        first = proc.stdout.readline()
        if first.startswith("{"):
            # Only an error report starts with "{": SSE lines start "data:".
            proc.wait()
            try:
                err = json.loads(first)
            except json.JSONDecodeError:
                err = {"error": 502, "body": first[:400]}
            status = int(err.get("error") or 502)
            body = str(err.get("body") or "")
            retry_after = None
            try:
                retry_after = float(err.get("retry_after"))
            except (TypeError, ValueError):
                retry_after = opencode._body_retry_hint_s(body)
            raise _RelayFailure(opencode.OpencodeError(
                status if status >= 400 else 502,
                opencode.safe_error_message(status or 502, body)
                if status else "free-tier relay failed: %s" % body[:200]),
                retry_after)
        if first:
            yield first.rstrip("\n")
        for line in proc.stdout:
            yield line.rstrip("\n")
        if proc.wait() != 0:
            raise opencode.OpencodeError(
                502, "free-tier relay exited %d mid-stream" % proc.returncode)
    finally:
        try:
            control.cancel()
            if proc is not None:
                proc.wait()
                proc.stdout.close()
        finally:
            try:
                os.unlink(spec_path)
            except OSError:
                pass


def iter_free_events(body, session_id=None, wire_model=None, attempts=None,
                     parent_session_id=None, request_id=None):
    """Yield (kind, value) event tuples from a free-tier model call.

    Drop-in replacement for ``opencode.iter_events`` for free models.
    Retries 429/5xx only before any substantive event, like the paid ladder.
    """
    req = opencode.build_free_request(body, session_id=session_id,
                                      wire_model=wire_model)
    from . import opencode_cli
    if req['payload']['model'].removesuffix('[1m]') == opencode_cli.MODEL:
        yield from opencode_cli.events(body, req, _RelayControl)
        return
    metadata = body.get("metadata") if isinstance(body.get("metadata"), dict) else {}
    identity = _relay_identity(body, session_id,
                               parent_session_id or metadata.get("parent_session_id"), request_id)
    attempts = max(1, int(attempts or RETRY_ATTEMPTS))
    for attempt in range(attempts):
        try:
            control = _RelayControl()
            lines = opencode._heartbeat_lines(
                _relay_lines(req["payload"], identity, control=control),
                on_cancel=control.cancel)
            try:
                yield from opencode.parse_openai_events(lines, req["context"])
            finally:
                lines.close()
            return
        except _RelayFailure as failure:
            err = failure.error
            if (attempt == attempts - 1
                    or err.status not in opencode.RETRYABLE_STATUSES):
                raise err
            delay = failure.retry_after
            if delay is None:
                delay = min(opencode.RETRY_BASE_S * (2 ** attempt) * 4, RETRY_MAX_S)
            delay = min(delay, RETRY_MAX_S) * (0.8 + random.random() * 0.4)
            logger.info("free-tier relay HTTP %s, retry in %.1fs", err.status, delay)
            time.sleep(delay)
