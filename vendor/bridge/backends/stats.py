"""Process-lifetime request statistics containing metadata only.

The store has a fixed field whitelist and never accepts request or response
payloads. Account identity is retained only when supplied as an ordinal.
"""

from collections import deque
from itertools import chain
import hashlib
import math
import re
import threading
import time
import weakref

from .request_purpose import PURPOSE_LABELS


_BACKENDS = ("codex", "antigravity", "opencode", "claude", "commandcode", "opencode-free", "opendesign", "dot")
_OUTCOMES = ("done", "error", "disconnect")
FAILURE_CATEGORIES = (
    "한도 초과",
    "서버 오류",
    "요청 과다 길이",
    "스트림 중단",
    "요청 거절",
    "인증 오류",
    "사용 보류",
    "모델 미지원",
    "기타",
)
_MAX_TEXT = 128
_TOKEN_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
QUOTA_SAMPLE_LIMIT = 12
MAX_TOKEN_BUCKETS = 256
QUOTA_MIN_SPAN_S = 600.0
_QUOTA_WINDOWS = ("session", "weekly", "monthly")
_ORDINAL = re.compile(r"#[0-9]+\Z")
_PROMPT_TOO_LONG = (
    "prompt is too long",
    "prompt too long",
    "context length exceeded",
    "exceeds the context window",
    "maximum context length",
    "input is too long",
    "too many input tokens",
)
_STREAM_EXCEPTIONS = (
    "brokenpipe",
    "connectionaborted",
    "connectionreset",
    "remoteprotocol",
    "readerror",
    "writeerror",
    "networkerror",
    "connectionerror",
    "streamerror",
)


def _text(value):
    try:
        return str(value)[:_MAX_TEXT]
    except Exception:
        return ""


def _count(value):
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def _duration(value):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(result) or result < 0:
        return 0.0
    return round(result, 3)


class QuotaHistory:
    """Bounded, process-only quota samples and conservative exhaustion ETAs."""

    def __init__(self, limit=QUOTA_SAMPLE_LIMIT):
        self.limit = max(2, int(limit))
        self._samples = {}

    def sync_accounts(self, account_keys):
        live = set(account_keys)
        for key in list(self._samples):
            if key not in live:
                del self._samples[key]

    def record(self, account_key, quota, collected_at):
        try:
            at = float(collected_at)
        except (TypeError, ValueError, OverflowError):
            return
        if not math.isfinite(at):
            return
        quota = quota if isinstance(quota, dict) else {}
        account = self._samples.setdefault(account_key, {})
        for name in _QUOTA_WINDOWS:
            raw = quota.get(name)
            if not isinstance(raw, dict) or "used_percent" not in raw:
                continue
            try:
                used = float(raw.get("used_percent"))
            except (TypeError, ValueError, OverflowError):
                continue
            if not math.isfinite(used):
                continue
            used = max(0.0, min(100.0, used))
            try:
                reset = float(raw.get("reset_at"))
            except (TypeError, ValueError, OverflowError):
                reset = None
            if reset is not None and not math.isfinite(reset):
                reset = None
            samples = account.setdefault(name, deque(maxlen=self.limit))
            if samples and at < samples[-1][0]:
                continue
            if samples and (reset != samples[-1][2] or used < samples[-1][1]):
                samples.clear()
            sample = (at, used, reset)
            if samples and at == samples[-1][0]:
                samples[-1] = sample
            else:
                samples.append(sample)

    def sample_count(self, account_key, window):
        return len(self._samples.get(account_key, {}).get(window, ()))

    def eta(self, account_key, window, reset_at=None):
        samples = list(self._samples.get(account_key, {}).get(window, ()))
        if len(samples) < 2:
            return None
        start_at, start_used, _start_reset = samples[0]
        end_at, end_used, _end_reset = samples[-1]
        span = end_at - start_at
        consumed = end_used - start_used
        if span < QUOTA_MIN_SPAN_S or consumed <= 0:
            return None
        if any(samples[index][1] < samples[index - 1][1]
               for index in range(1, len(samples))):
            return None
        rate = consumed / span
        eta_at = end_at + ((100.0 - end_used) / rate)
        try:
            reset = float(reset_at)
        except (TypeError, ValueError, OverflowError):
            reset = None
        if reset is not None and math.isfinite(reset) and eta_at > reset:
            return None
        return {"at": eta_at, "sample_count": len(samples)}


# Error codes are untrusted too. A character/length filter would admit account
# IDs, tokens and prompt fragments. Only these constants may cross either API.
_FAILURE_REASONS = frozenset("""
    invalid_request_error authentication_error permission_error not_found_error
    request_too_large rate_limit_error api_error overloaded_error server_error
    billing_error insufficient_quota usage_limit_reached context_length_exceeded
    model_not_found model_access_denied model_not_allowed subscription_tier_required
    thread_not_found thread_unsupported_request thread_expired invalid_thread
    account_usage_limit rate_limited account_auth account_model_unavailable
    tenant_unavailable pool_exhausted bad_messages assistant_prefill disabled
    turn_failed turn_interrupted stream_lost stream_ended thread_gone unknown_model
    unsupported_model updateconfig_http_200 addusermessage_transport prewarm_transport
    client_disconnect stream_interrupted transport_error timeout context_guard
    antigravity_hold translation_error missing_usage upstream_error request_error refresh_rejected
""".split())
_EXCEPTION_TAGS = {
    "ContextGuardError": "context_guard", "ClaudeRefreshRejected": "refresh_rejected",
    "_CodexStreamTruncated": "stream_ended", "ReadTimeout": "timeout",
    "ConnectTimeout": "timeout", "TimeoutError": "timeout",
    "ConnectError": "transport_error", "RemoteProtocolError": "transport_error",
}


def safe_reason(*values):
    for value in values:
        if isinstance(value, str) and len(value) <= 48:
            tag = _EXCEPTION_TAGS.get(value, value.lower())
            if tag in _FAILURE_REASONS:
                return tag
    return ""


def exception_reason(exc):
    return safe_reason(getattr(exc, "error_code", None), getattr(exc, "error_type", None),
                       getattr(exc, "kind", None), type(exc).__name__)


def failure_fields(outcome, status, reason, category):
    if outcome not in ("error", "disconnect"):
        return {}
    if type(status) is not int or not 100 <= status <= 599:
        status = None  # no HTTP response, e.g. the caller disconnected
    tag = safe_reason(reason)
    if not tag:
        if outcome == "disconnect":
            tag = "client_disconnect"
        elif category == "요청 과다 길이":
            tag = "context_length_exceeded"
        elif category == "스트림 중단":
            tag = "stream_interrupted"
        else:
            tag = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error",
                   404: "not_found_error", 429: "rate_limit_error", 529: "overloaded_error"}.get(
                       status, "upstream_error" if status and status >= 500 else "request_error")
    return {"http_status": status, "failure_reason": tag}


def normalize_failure(outcome, *, status=None, exc_type=None, message=None):
    """Map failure metadata to a closed Korean category allowlist."""
    if outcome == "disconnect":
        return "스트림 중단"
    try:
        status = int(status)
    except (TypeError, ValueError, OverflowError):
        status = None
    lowered_message = _text(message).lower()
    lowered_type = _text(exc_type).lower()
    if exc_type == "antigravity_hold":
        return "사용 보류"
    if exc_type == "unsupported_model":
        return "모델 미지원"
    if status == 429:
        return "한도 초과"
    if status is not None and 500 <= status <= 599:
        return "서버 오류"
    if status == 413:
        return "요청 과다 길이"
    if status == 400 and any(
            marker in lowered_message for marker in _PROMPT_TOO_LONG):
        return "요청 과다 길이"
    if status in (401, 403):
        return "인증 오류"
    if status is not None and 400 <= status < 500:
        return "요청 거절"
    if any(marker in lowered_type for marker in _STREAM_EXCEPTIONS):
        return "스트림 중단"
    return "기타"


def _session_rows(history, live, now):
    # Aggregate off the request lock. A missing session is not a shared identity.
    sessions = {}
    for row in chain(history, live):
        at = row.get("at", now)
        sid = row["session"]
        if not sid or at < now - 3600:
            continue
        if sid not in sessions:
            sessions[sid] = {
                "session": sid, "label": "", "models": {},
                "requests": 0, "errors": 0, "live": 0, **dict.fromkeys(_TOKEN_FIELDS, 0),
            }
        group = sessions[sid]
        group["last_at"] = at
        group["label"] = row["label"] or group["label"]
        group["backend"] = row["backend"]
        if row["model"]:
            group["models"][row["model"]] = None
        if "at" not in row:
            group["live"] += 1
        else:
            group["requests"] += 1
            group["errors"] += row["outcome"] != "done"
            for field in _TOKEN_FIELDS:
                group[field] += row.get(field, 0)
    rows = sorted(sessions.values(), key=lambda r: r["last_at"], reverse=True)[:40]
    for row in rows:
        row["models"] = list(row["models"])
    return rows


class RequestStats:
    """Thread-safe aggregate and bounded recent-request metadata store."""

    def __init__(self, recent=50, now=None):
        try:
            recent = max(0, int(recent))
        except (TypeError, ValueError, OverflowError):
            recent = 50
        self._now = now or time.time
        self._lock = threading.Lock()
        self._started_at = float(self._now())
        self._totals = {
            backend: {outcome: 0 for outcome in _OUTCOMES}
            for backend in _BACKENDS
        }
        self._retries = {backend: 0 for backend in _BACKENDS}
        self._failure_categories = {
            backend: {category: 0 for category in FAILURE_CATEGORIES}
            for backend in _BACKENDS
        }
        self._tokens = {
            backend: {field: 0 for field in _TOKEN_FIELDS}
            for backend in _BACKENDS
        }
        self._tokens_by_model_effort = {}
        self._recent = deque(maxlen=recent)
        self._live = {}
        self._activity = deque(maxlen=300)
        # Session totals must outlive the recent ring, even on a busy bridge.
        self._history = deque(maxlen=65536)

    def begin_live(self, req_id, session):
        sid = hashlib.sha256(session.encode()).hexdigest()[:12] if session else ""
        with self._lock:
            if len(self._live) >= 4096:
                self._live.pop(next(iter(self._live)))
            self._live[req_id] = {
                "req_id": req_id, "started_at": self._now(), "session": sid,
                "label": "", "backend": "unknown", "model": "", "effort": "",
                "account": "", "purpose": "", "_metrics": None, "_done": False,
            }

    def update_live(self, req_id, *, backend=None, model=None, effort=None,
                    account=None, purpose=None, label=None, metrics=None):
        with self._lock:
            row = self._live.get(req_id)
            if not row:
                return
            if backend:
                row["backend"] = self._backend(backend)
            for key, value in (("model", model), ("effort", effort), ("label", label)):
                if isinstance(value, str):
                    row[key] = value[:_MAX_TEXT]
            if account and _ORDINAL.fullmatch(account):
                row["account"] = _text(account)
            if purpose in PURPOSE_LABELS:
                row["purpose"] = purpose
            if metrics is not None:
                # Observe the existing first-event clock; never retain a stream.
                # A new leg after a recorded failure is live again.
                row["_done"] = False
                row["_metrics"] = weakref.ref(metrics)

    def end_live(self, req_id):
        with self._lock:
            self._live.pop(req_id, None)

    def activity(self, reveal_pii=True):
        with self._lock:
            now = self._now()
            for key in list(self._live):
                if self._live[key]["started_at"] < now - 6 * 3600:
                    self._live.pop(key)
            live = [row.copy() for row in self._live.values() if not row["_done"]]
            recent = [row.copy() for row in reversed(self._activity)]
            while self._history and self._history[0]["at"] < now - 3600:
                self._history.popleft()
            history = list(self._history)
        for row in live:
            ref = row.pop("_metrics")
            row.pop("_done")
            first = getattr(ref() if ref else None, "first_event_at", None)
            row["first_token_at"] = now - (time.monotonic() - first) if first is not None else None
        sessions = _session_rows(history, live, now)
        if not reveal_pii:
            for row in live + recent + sessions:
                row["label"] = ""
        return {"now": now, "started_at": self._started_at, "live": live,
                "recent": recent, "sessions": sessions}

    @staticmethod
    def _backend(value):
        return value if value in _BACKENDS else "unknown"

    @staticmethod
    def _outcome(value):
        return value if value in _OUTCOMES else "unknown"

    def record(self, backend, outcome, *, req_id="?", model="", effort="",
               wire_effort="", duration_s=0.0, retries=0, account="",
               failure_category="", http_status=None, failure_reason="",
               requested_model="", effective_model="",
               route_marker_applied=False, effort_marker_applied=False,
               fallback=False, usage=None, purpose="", provider=""):
        """Record one request.

        ``backend`` is which wire module served it. ``provider`` is the wallet
        that actually paid: for every leg that exists today they are the same
        name, so an omitted ``provider`` defaults to ``backend`` and no caller
        had to change. A second gateway can name itself in its own bucket
        without pretending to be a different protocol.
        """
        backend = self._backend(backend)
        # ``or`` before the coercion: an empty (or absent) provider is the
        # backend, and a non-string one is bounded like every other label.
        provider = _text(provider or backend)
        outcome = self._outcome(outcome)
        account = _text(account)
        if not _ORDINAL.fullmatch(account):
            account = ""
        if purpose not in PURPOSE_LABELS:
            purpose = ""
        effective_model = _text(effective_model or model)
        raw_usage = usage if isinstance(usage, dict) else {}
        token_counts = {field: _count(raw_usage.get(field)) for field in _TOKEN_FIELDS}
        entry = {
            "backend": backend,
            "outcome": outcome,
            "req_id": _text(req_id),
            "model": effective_model,
            "effort": _text(effort),
            # What actually left the bridge (e.g. the DeepSeek Think-Max pin
            # overriding a low label). Empty = same as the requested effort.
            "wire_effort": _text(wire_effort),
            "duration_s": _duration(duration_s),
            "retries": _count(retries),
            "account": account,
            "failure_category": (
                failure_category if failure_category in FAILURE_CATEGORIES else ""
            ),
            "requested_model": _text(requested_model or effective_model),
            "effective_model": effective_model,
            "route_marker_applied": bool(route_marker_applied),
            "effort_marker_applied": bool(effort_marker_applied),
            "fallback": bool(fallback),
            "purpose": purpose,
        }
        entry.update(failure_fields(outcome, http_status, failure_reason, failure_category))
        for field in (*_TOKEN_FIELDS, "reasoning_tokens"):
            if type(raw_usage.get(field)) is int and raw_usage[field] >= 0:
                entry[field] = raw_usage[field]
        with self._lock:
            counts = self._totals.setdefault(
                backend, {item: 0 for item in _OUTCOMES})
            counts[outcome] = counts.get(outcome, 0) + 1
            if entry["failure_category"]:
                categories = self._failure_categories.setdefault(
                    backend, {category: 0 for category in FAILURE_CATEGORIES})
                categories[entry["failure_category"]] = (
                    categories.get(entry["failure_category"], 0) + 1
                )
            totals = self._tokens.setdefault(
                backend, {field: 0 for field in _TOKEN_FIELDS})
            for field, value in token_counts.items():
                totals[field] = totals.get(field, 0) + value
            key = (backend, provider, effective_model, entry["effort"],
                   entry["wire_effort"], purpose)
            if key not in self._tokens_by_model_effort:
                # Reserve one overflow slot per backend, including unknown.
                # Providers are unbounded: overflow deliberately loses wallet
                # identity, never borrowing a named model or another backend.
                detail_limit = MAX_TOKEN_BUCKETS - len(_BACKENDS) - 1
                if len(self._tokens_by_model_effort) >= detail_limit:
                    key = (backend, "unknown", "기타", "", "", "")
            detail = self._tokens_by_model_effort.setdefault(
                key, {field: 0 for field in _TOKEN_FIELDS})
            for field, value in token_counts.items():
                detail[field] += value
            entry["at"] = self._now()
            self._recent.append(entry)
            live = self._live.get(entry["req_id"], {})
            ref = live.get("_metrics")
            ttft = getattr(ref() if ref else None, "ttft_s", None)
            row = dict(entry, ttft_s=None if ttft is None else _duration(ttft),
                       session=live.get("session", ""), label=live.get("label", ""))
            self._activity.append(row)
            if live:  # counted from here on; end_live() follows once the socket closes
                live["_done"] = True
            if row["session"]:
                self._history.append({key: row[key] for key in (
                    "at", "session", "label", "backend", "model", "outcome", *_TOKEN_FIELDS)
                    if key in row})

    def record_retry(self, backend):
        backend = self._backend(backend)
        with self._lock:
            self._retries[backend] = self._retries.get(backend, 0) + 1

    def snapshot(self):
        with self._lock:
            started_at = self._started_at
            totals = {
                backend: dict(counts)
                for backend, counts in self._totals.items()
            }
            retries = dict(self._retries)
            failures = {
                backend: dict(categories)
                for backend, categories in self._failure_categories.items()
            }
            tokens = {
                backend: dict(counts)
                for backend, counts in self._tokens.items()
            }
            token_details = [
                {
                    "backend": backend,
                    "provider": provider,
                    "model": model,
                    "effort": effort,
                    "wire_effort": wire_effort,
                    "purpose": purpose,
                    **dict(counts),
                }
                for (backend, provider, model, effort, wire_effort, purpose),
                counts in sorted(self._tokens_by_model_effort.items())
            ]
            recent = [dict(entry) for entry in reversed(self._recent)]
            uptime_s = max(0.0, float(self._now()) - started_at)
        return {
            "started_at": started_at,
            "uptime_s": round(uptime_s, 3),
            "totals": totals,
            "retries": retries,
            "failure_categories": failures,
            "tokens": tokens,
            "tokens_by_model_effort": token_details,
            "recent": recent,
        }
