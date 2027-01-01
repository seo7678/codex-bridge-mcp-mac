"""Multi-account Codex credential and quota pool.

Security invariant: this module never logs credentials, HTTP bodies, JWT claims, or
request data.  Loader warnings contain only the path of the rejected file; normal
account references in logs are ordinal numbers.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import math
import os
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

import httpx

from atomic_json import atomic_write_json
from backends import pool_policy

from .stats import QuotaHistory


STORE_TYPE = "codex-account-v1"
STATE_TYPE = "codex-pool-state-v1"
DEFAULT_SWAP_THRESHOLD = 80
DEFAULT_QUOTA_COOLDOWN_S = 18_000
DEFAULT_TIER_TABLE = {"plus": 10, "pro": 20}
DEFAULT_AFFINITY_CAP = 64
DEFAULT_AFFINITY_TTL_S = 6 * 60 * 60
DEFAULT_AFFINITY_EVICT_GRACE_S = 5 * 60
DEFAULT_MODEL_BLOCK_TTL_S = 24 * 60 * 60
# "Not supported when using Codex with a ChatGPT account" on a paid plan: an old client version gets the
# same text, so it is not proof of a missing entitlement. Long enough to stop a swap on every request.
PAID_PLAN_REFUSAL_TTL_S = 10 * 60
MODEL_BLOCK_REV = 1
WHAM_URL = "https://chatgpt.com/backend-api/wham/usage"
_OFF = {"0", "off", "false", "disable", "disabled", "no"}
_POSITIONS = {"primary": "session", "secondary": "weekly", "tertiary": "monthly"}
_WINDOWS = ("session", "weekly", "monthly")


def pool_home() -> Path:
    value = os.environ.get("CODEX_BRIDGE_HOME")
    return Path(value) if value else Path.home() / ".codex-bridge"


def accounts_dir() -> Path:
    return pool_home() / "codex-accounts"


def state_path() -> Path:
    return pool_home() / "codex-pool.json"


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() not in _OFF


def pool_enabled() -> bool:
    return _env_bool("CODEX_BRIDGE_POOL", True)


def tier_scheduler_enabled() -> bool:
    return _env_bool("POOL_TIER_SCHED", True)


def _env_number(name: str, default: float, *, integer: bool = False) -> Any:
    raw = os.environ.get(name)
    if raw is None:
        return int(default) if integer else default
    try:
        value = int(raw) if integer else float(raw)
    except (TypeError, ValueError):
        return int(default) if integer else default
    if not math.isfinite(float(value)) or value < 0:
        return int(default) if integer else default
    return value


def swap_threshold() -> int:
    raw = os.environ.get("CODEX_BRIDGE_SWAP_THRESHOLD")
    if raw is None:
        return DEFAULT_SWAP_THRESHOLD
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_SWAP_THRESHOLD
    return max(0, min(100, value))


def quota_cooldown_s() -> int:
    raw = os.environ.get("CODEX_BRIDGE_QUOTA_COOLDOWN_S")
    if raw is None:
        return DEFAULT_QUOTA_COOLDOWN_S
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_QUOTA_COOLDOWN_S
    return value if value >= 0 else DEFAULT_QUOTA_COOLDOWN_S


def classify_window(seconds: Any) -> str:
    try:
        duration = float(seconds)
    except (TypeError, ValueError):
        duration = 0.0
    if duration >= 28 * 24 * 60 * 60:
        return "monthly"
    if duration >= 24 * 60 * 60:
        return "weekly"
    return "session"


def classify_window_minutes(minutes: Any) -> str:
    try:
        return classify_window(float(minutes) * 60)
    except (TypeError, ValueError):
        return "session"


def _finite_number(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _percent(value: Any) -> Optional[float]:
    number = _finite_number(value)
    if number is None:
        return None
    return max(0.0, min(100.0, number))


def _header_get(headers: Mapping[str, Any], name: str) -> Any:
    try:
        value = headers.get(name)
        if value is not None:
            return value
        # Ordinary dicts are not necessarily case-insensitive; httpx.Headers is.
        target = name.lower()
        for key, candidate in headers.items():
            if str(key).lower() == target:
                return candidate
    except Exception:
        return None
    return None


def parse_quota_headers(headers: Mapping[str, Any]) -> Optional[dict]:
    if headers is None or not hasattr(headers, "get"):
        return None
    result: dict[str, dict[str, float]] = {}
    for position, fallback in _POSITIONS.items():
        used = _percent(_header_get(headers, f"x-codex-{position}-used-percent"))
        reset = _finite_number(_header_get(headers, f"x-codex-{position}-reset-at"))
        minutes = _finite_number(_header_get(headers, f"x-codex-{position}-window-minutes"))
        window_name = classify_window_minutes(minutes) if minutes is not None else fallback
        window: dict[str, float] = {}
        if used is not None:
            window["used_percent"] = used
        if reset is not None:
            window["reset_at"] = reset
        if window:
            # When an upstream repeats a classification, keep all known fields and
            # let the later position replace only fields it actually supplied.
            result.setdefault(window_name, {}).update(window)
    return result or None


def parse_credit_headers(headers: Mapping[str, Any]) -> Optional[dict]:
    """The account's Codex credit balance and which limit is serving it.

    Every response carries ``x-codex-credits-balance`` (a decimal string,
    e.g. "47161.8029483355") and ``x-codex-active-limit`` ("premium" while the
    plan's own limits serve, checked 2026-10-19). Use past a spent window is
    drawn from this balance, so the usage ledger keeps it per row to tell
    credit use apart from the subscription's."""
    if headers is None or not hasattr(headers, "get"):
        return None
    out: dict[str, Any] = {}
    balance = _finite_number(_header_get(headers, "x-codex-credits-balance"))
    if balance is not None:
        out["balance"] = balance
    limit = _header_get(headers, "x-codex-active-limit")
    if isinstance(limit, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", limit.strip()):
        out["limit"] = limit.strip().lower()
    return out or None


def parse_wham_credits(obj: Any) -> Optional[dict]:
    credits = obj.get("credits") if isinstance(obj, dict) else None
    balance = _finite_number(credits.get("balance")) if isinstance(credits, dict) else None
    return {"balance": balance} if balance is not None else None


def parse_wham_payload(obj: Any) -> Optional[dict]:
    if not isinstance(obj, dict):
        return None
    rate_limit = obj.get("rate_limit")
    if not isinstance(rate_limit, dict):
        return None
    result: dict[str, dict[str, float]] = {}
    for position, fallback in _POSITIONS.items():
        raw = rate_limit.get(f"{position}_window")
        if not isinstance(raw, dict):
            continue
        duration = _finite_number(raw.get("limit_window_seconds"))
        window_name = classify_window(duration) if duration is not None else fallback
        used = _percent(raw.get("used_percent"))
        reset = _finite_number(raw.get("reset_at"))
        window: dict[str, float] = {}
        if used is not None:
            window["used_percent"] = used
        if reset is not None:
            window["reset_at"] = reset
        if window:
            result.setdefault(window_name, {}).update(window)
    return result or None


def score(quota: Any) -> Optional[float]:
    if not isinstance(quota, dict):
        return None
    known = []
    for name in _WINDOWS:
        window = quota.get(name)
        if isinstance(window, dict):
            value = _percent(window.get("used_percent"))
            if value is not None:
                known.append(value)
    return max(known) if known else None


def _jwt_payload(token: Any) -> dict:
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        payload = json.loads(base64.urlsafe_b64decode(part))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _identity_from_tokens(tokens: dict) -> tuple[str, str, str]:
    identity = _jwt_payload(tokens.get("id_token"))
    auth_claim = identity.get("https://api.openai.com/auth")
    if not isinstance(auth_claim, dict):
        auth_claim = {}
    account_id = auth_claim.get("chatgpt_account_id") or ""
    email = identity.get("email") or ""
    plan = auth_claim.get("chatgpt_plan_type") or ""
    return str(account_id), str(email), str(plan)


def token_plan(access: Any) -> str:
    """The plan baked into an access token at issue time ("" when absent).

    The Codex backend gates models on this claim, not on the live
    subscription: after a free -> paid change the old token keeps answering
    400 "...not supported when using Codex with a ChatGPT account" until it
    is re-issued (openai/codex #53020, #36082, #35923)."""
    claim = _jwt_payload(access).get("https://api.openai.com/auth")
    plan = claim.get("chatgpt_plan_type") if isinstance(claim, dict) else None
    return plan.strip().lower() if isinstance(plan, str) and plan.strip() else ""


def _wham_plan(body: Any) -> str:
    plan = body.get("plan_type") if isinstance(body, dict) else None
    return plan.strip().lower() if isinstance(plan, str) and plan.strip() else ""


def _probe_plan(access: Any, body: Any) -> str:
    """The plan the server reports right now: WHAM's own field, else the access token claim."""
    return _wham_plan(body) or token_plan(access)


# A token whose plan claim disagrees with the live plan is re-issued at most
# this often per account, so a genuinely free account is not refreshed per request.
PLAN_REFRESH_MIN_S = 10 * 60
# An account every request finds blocked is asked again at most this often.
BLOCK_RECHECK_MIN_S = 60


def _safe_plan(plan: Any) -> str:
    value = str(plan or "")
    return value if re.fullmatch(r"[a-z0-9_.-]{1,32}", value) else "<invalid>"


def _empty_quota() -> dict:
    return {name: {} for name in _WINDOWS}


def _normalise_quota(value: Any) -> dict:
    result = _empty_quota()
    if not isinstance(value, dict):
        return result
    for name in _WINDOWS:
        raw = value.get(name)
        if not isinstance(raw, dict):
            continue
        used = _percent(raw.get("used_percent"))
        reset = _finite_number(raw.get("reset_at"))
        if used is not None:
            result[name]["used_percent"] = used
        if reset is not None:
            result[name]["reset_at"] = reset
    return result


def _merge_quota(current: Any, update: dict) -> dict:
    result = _normalise_quota(current)
    for name, fields in update.items():
        if name in result and isinstance(fields, dict):
            result[name].update(fields)
    return result


def _expired_windows_dropped(quota: Any, now: float) -> dict:
    """Forget a window's utilisation once its own reset time has passed.

    Header-derived quota only refreshes while an account is serving traffic, so
    an account that stopped being chosen because a window was spent never learns
    that the window refilled. Selection already disregards a reset in the past
    (``window_view`` skips it, ``_blocking_quota_resets`` requires ``reset >
    now``); this keeps the display and ``score`` from disagreeing with it.
    """
    result = _normalise_quota(quota)
    for window in result.values():
        reset = _finite_number(window.get("reset_at"))
        if reset is not None and reset <= now:
            window.pop("used_percent", None)
            window.pop("exhausted", None)
            window.pop("reset_at", None)
    return result


def _blocking_quota_resets(quota: Any, now: float) -> list[float]:
    if not isinstance(quota, dict):
        return []
    blocking = []
    for window in quota.values():
        if not isinstance(window, dict):
            continue
        used = _finite_number(window.get("used_percent"))
        reset = _finite_number(window.get("reset_at"))
        exhausted = window.get("exhausted") is True
        if ((exhausted or (used is not None and used >= 100.0))
                and reset is not None and reset > now):
            blocking.append(reset)
    return blocking


DEFAULT_RESET_GRACE_S = 120


def reset_grace_s() -> float:
    """How long a window that just rolled over may still be refusing upstream.

    A 429 that lands within this many seconds after a spent window's recorded
    reset is attributed to that boundary (the upstream clock lags ours, or the
    reset header was rounded) and costs a cooldown of this length -- not the
    unattributable-backoff fallback, which idled a Max account for five hours
    on 2026-09-05 because the reset had passed one second earlier.
    """
    return float(_env_number("POOL_RESET_GRACE_S", DEFAULT_RESET_GRACE_S))


def _boundary_reset(quota: Any, now: float, grace: float) -> Optional[float]:
    """Return the reset of a spent window that rolled over within ``grace``."""
    if not isinstance(quota, dict):
        return None
    latest = None
    for window in quota.values():
        if not isinstance(window, dict):
            continue
        reset = _finite_number(window.get("reset_at"))
        if reset is None or reset > now or reset < now - max(0.0, grace):
            continue
        used = _finite_number(window.get("used_percent"))
        spent = (
            window.get("exhausted") is True
            or str(window.get("status") or "").strip().lower() == "rejected"
            or (used is not None and used >= 100.0)
        )
        if spent and (latest is None or reset > latest):
            latest = reset
    return latest


def _cooldown_clearable(reason: Any, cooldown_until: float, now: float,
                        backoff_ceiling: float) -> bool:
    """Whether a live cooldown may be lifted early by fresh quota data.

    ``attributed`` cooldowns took their expiry from a blocking window, so data
    showing nothing blocked contradicts the reason they exist -> clearable.
    ``backoff`` cooldowns exist precisely because no window could be blamed, so
    fresh data cannot contradict them; clearing one lets the next poller cycle
    re-select an account upstream is still refusing, which is the failure this
    whole path exists to prevent.  An empty reason means the cooldown came from
    disk (the field is not persisted), so fall back to length: only an
    attributed expiry can exceed the backoff ceiling.
    """
    if cooldown_until <= now:
        return False
    if reason == "attributed":
        return True
    if reason == "backoff":
        return False
    return cooldown_until - now > backoff_ceiling


@dataclass
class _AuthState:
    provider: Any = field(default=None, repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)


@dataclass
class AccountRecord:
    key: str
    ordinal: int
    account_id: str = ""
    epoch: int = 0
    credential_identity: str = field(default="", repr=False)
    # Per-machine ordering preference; lower first, 0 unset. Local state only --
    # see the Claude pool: a preference copied with credentials would make both
    # machines drive the same account.
    priority: int = 0
    email: str = ""
    plan: str = ""
    path: Optional[Path] = None
    auth_factory: Optional[Callable[[Path], Any]] = field(default=None, repr=False)
    primary_get: Optional[Callable[..., tuple[str, str]]] = field(default=None, repr=False)
    quota: dict = field(default_factory=_empty_quota)
    # Latest Codex credit reading ({"balance", "limit"}), in memory only: the
    # usage ledger stores it per row, so a restart loses nothing it needs.
    credits: dict = field(default_factory=dict)
    quota_source: str = ""
    quota_at: float = 0.0
    cooldown_until: float = 0.0
    # Why the current cooldown was set: "attributed" (a blocking window supplied
    # the expiry) or "backoff" (no window could be blamed). Deliberately NOT
    # persisted: after a restart it reads "" and the self-heal falls back to the
    # length heuristic, which is what recovers a stale long cooldown from disk.
    cooldown_reason: str = ""
    needs_reauth: bool = False
    consecutive_failures: int = 0
    added_at: float = 0.0
    readable: bool = True
    tier_manual: str = ""
    tier_detected: str = ""
    model_blocks: dict = field(default_factory=dict)
    # The plan each model block was learned under (family -> plan); a block from
    # another plan says nothing about this one.
    model_block_plans: dict = field(default_factory=dict)
    # Last forced re-issue for a stale plan claim, and last on-demand recheck of
    # a blocked account; in memory only.
    plan_refresh_at: float = float("-inf")
    block_recheck_at: float = float("-inf")
    # Share the lazy slot as well as its lock across unchanged reloads, including
    # when an old handle first calls get() after the record has been rebuilt.
    _auth_state: _AuthState = field(
        default_factory=_AuthState, init=False, repr=False, compare=False)

    @property
    def _auth(self):
        return self._auth_state.provider

    @_auth.setter
    def _auth(self, value):
        self._auth_state.provider = value

    @property
    def _auth_lock(self):
        return self._auth_state.lock

    def get(self, force_refresh: bool = False) -> tuple[str, str]:
        if self.primary_get is not None:
            return self.primary_get(force_refresh=force_refresh)
        if self._auth is None:
            # Serialize construction only. Auth.get() may perform network I/O and
            # owns its own refresh lock, so it must run outside this record lock.
            with self._auth_lock:
                if self._auth is None:
                    if self.auth_factory is None or self.path is None:
                        raise RuntimeError("account auth is unavailable")
                    self._auth = self.auth_factory(self.path)
        return self._auth.get(force_refresh=force_refresh)


class AccountHandle:
    """Small request-facing facade; it intentionally exposes no token state."""

    def __init__(self, pool: "CodexPool", record: AccountRecord):
        self._pool = pool
        self._record = record
        self.epoch = record.epoch

    @property
    def ordinal(self) -> int:
        return self._record.ordinal

    @property
    def key(self) -> str:
        return self._record.key

    def get(self, force_refresh: bool = False) -> tuple[str, str]:
        return self._record.get(force_refresh=force_refresh)

    def note_headers(self, headers: Mapping[str, Any]) -> None:
        self._pool.note_headers(self, headers)

    def claim_plan_refresh(self) -> bool:
        return self._pool.claim_plan_refresh(self)

    def note_plan_refreshed(self, before: str, after: str) -> None:
        self._pool.note_plan_refreshed(self, before, after)


class CodexPool:
    def __init__(self, primary_get, auth_factory, http=None, log_fn=None, now=None,
                 primary_identity=None):
        self.primary_get = primary_get
        # Optional: returns the primary's id_token payload. Pooled accounts read
        # identity from their id_token; without this the primary had only its
        # access token, which carries the plan but no email, and so was the one
        # row that could never name itself.
        self.primary_identity = primary_identity
        self.auth_factory = auth_factory
        self.http = http
        self.log_fn = log_fn
        self.now = now or time.time
        self._lock = threading.RLock()
        self._records: dict[str, AccountRecord] = {}
        self._epochs: dict[str, int] = {}
        self._handles: dict[str, AccountHandle] = {}
        self._active_key = "primary"
        self._affinity: dict[str, dict] = {}
        self._pin: Optional[dict] = None
        self._drain: bool = False
        self._preserved_state: dict = {}
        self._last_passive_write = float("-inf")
        self._prime_thread: Optional[threading.Thread] = None
        self._quota_history = QuotaHistory()
        self.reload()

    def _warn_path(self, path: Path) -> None:
        if self.log_fn is not None:
            try:
                try:
                    display = path.resolve().relative_to(pool_home().resolve())
                except (OSError, ValueError):
                    display = Path(path.name)
                safe = re.sub(
                    r"(?i)[a-z0-9.!#$%&'*+=?^_`{|}~-]+@[a-z0-9.-]+",
                    "<redacted-email>", str(display))
                self.log_fn(f"WARN codex account refused path={safe}")
            except Exception:
                pass

    def _load_state(self) -> dict:
        try:
            with open(state_path(), encoding="utf-8") as stream:
                data = json.load(stream)
        except (OSError, ValueError, UnicodeError):
            return {}
        if not isinstance(data, dict) or data.get("type") != STATE_TYPE:
            return {}
        return data

    def _state_for(self, state: dict, key: str) -> dict:
        accounts = state.get("accounts")
        value = accounts.get(key) if isinstance(accounts, dict) else None
        return value if isinstance(value, dict) else {}

    def _apply_cached(self, record: AccountRecord, cached: dict) -> None:
        # Credential-derived identity wins; cache fills only unavailable fields.
        record.email = record.email or str(cached.get("email") or "")
        record.plan = record.plan or str(cached.get("plan") or "")
        record.quota = _expired_windows_dropped(cached.get("quota"), self.now())
        try:
            record.priority = int(cached.get("priority", 0) or 0)
        except (TypeError, ValueError):
            record.priority = 0
        source = cached.get("quota_source")
        record.quota_source = source if source in ("headers", "wham") else ""
        record.quota_at = _finite_number(cached.get("quota_at")) or 0.0
        record.cooldown_until = _finite_number(cached.get("cooldown_until")) or 0.0
        record.needs_reauth = bool(cached.get("needs_reauth", False))
        try:
            record.consecutive_failures = max(0, int(cached.get("consecutive_failures", 0)))
        except (TypeError, ValueError):
            record.consecutive_failures = 0
        record.added_at = _finite_number(cached.get("added_at")) or 0.0
        record.tier_manual = str(cached.get("tier_manual") or "").strip().lower()
        record.tier_detected = str(cached.get("tier_detected") or "").strip().lower()
        blocks = cached.get("model_blocks")
        plans = cached.get("model_block_plans")
        plans = plans if isinstance(plans, dict) else {}
        if isinstance(blocks, dict) and cached.get("model_block_rev") != MODEL_BLOCK_REV:
            # Saved before MODEL_BLOCK_REV: a block learned on a paid plan may be a day-long verdict on the
            # client version. Forget it once; a real refusal costs one request to learn again.
            blocks = {family: until for family, until in blocks.items()
                      if not self._paid_plan(plans.get(family) or record.plan)}
        if isinstance(blocks, dict):
            record.model_blocks = {
                pool_policy.model_family(family): until
                for family, until in blocks.items()
                if pool_policy.model_family(family) and _finite_number(until) is not None
            }
        record.model_block_plans = {
            pool_policy.model_family(family): str(plan)
            for family, plan in plans.items()
            if pool_policy.model_family(family) in record.model_blocks
            and isinstance(plan, str)
        }

    @staticmethod
    def _paid_plan(plan: Any) -> bool:
        return str(plan or "").strip().lower() not in ("", "free", "go")

    @staticmethod
    def _detected_tier(plan: Any) -> str:
        value = str(plan or "").strip().lower()
        return value if value in ("plus", "pro") else ""

    @staticmethod
    def _binding_data(account_id: str, now: float) -> dict:
        return {
            "account_id": account_id, "armed_at": None, "deadline": None,
            "last_swap_at": None, "last_seen": now, "generation": 0,
        }

    def _normalise_binding(self, value: Any, fallback: str, now: float) -> dict:
        raw = value if isinstance(value, dict) else {}
        account_id = str(raw.get("account_id") or fallback)
        if account_id not in self._records:
            account_id = fallback if fallback in self._records else "primary"
        result = self._binding_data(account_id, now)
        for name in ("armed_at", "deadline", "last_swap_at", "last_seen"):
            number = _finite_number(raw.get(name))
            result[name] = number if number is not None else (now if name == "last_seen" else None)
        try:
            result["generation"] = max(0, int(raw.get("generation", 0)))
        except (TypeError, ValueError):
            result["generation"] = 0
        return result

    def _affinity_limits(self) -> tuple[int, float, float]:
        cap = max(1, int(_env_number("POOL_AFFINITY_CAP", DEFAULT_AFFINITY_CAP, integer=True)))
        ttl = float(_env_number("POOL_AFFINITY_TTL_S", DEFAULT_AFFINITY_TTL_S))
        grace = float(_env_number(
            "POOL_AFFINITY_EVICT_GRACE_S", DEFAULT_AFFINITY_EVICT_GRACE_S))
        return cap, ttl, grace

    def _cleanup_affinity(self, now: float) -> bool:
        if not tier_scheduler_enabled():
            return False
        changed = False
        cap, ttl, grace = self._affinity_limits()
        for key, binding in list(self._affinity.items()):
            if key != "default" and now - float(binding.get("last_seen") or 0) >= ttl:
                del self._affinity[key]
                changed = True
        excess = len(self._affinity) - cap
        if excess > 0:
            victims = sorted(
                (
                    (key, value) for key, value in self._affinity.items()
                    if key != "default"
                    and now - float(value.get("last_seen") or 0) >= grace
                ),
                key=lambda item: (float(item[1].get("last_seen") or 0), item[0]),
            )[:excess]
            for key, _value in victims:
                del self._affinity[key]
                changed = True
        return changed

    def _session_binding(self, session_key: Any, now: float) -> tuple[str, dict, bool]:
        key = str(session_key) if session_key is not None else "default"
        key = key or "default"
        self._cleanup_affinity(now)
        binding = self._affinity.get(key)
        created = binding is None
        if binding is None:
            default = self._affinity.get("default")
            fallback = str((default or {}).get("account_id") or self._active_key)
            binding = self._binding_data(fallback, now)
            self._affinity[key] = binding
            self._cleanup_affinity(now)
            binding = self._affinity.get(key) or self._affinity["default"]
        binding["last_seen"] = now
        return key, binding, created

    def _warn_policy_file(self, path: Path) -> None:
        if self.log_fn is not None:
            try:
                self.log_fn(f"WARN codex pool policy invalid path={path.name}")
            except Exception:
                pass

    def _tier_table(self) -> dict:
        path = pool_home() / "tiers.json"
        try:
            with open(path, encoding="utf-8") as stream:
                value = json.load(stream)
        except FileNotFoundError:
            return dict(DEFAULT_TIER_TABLE)
        except (OSError, ValueError, UnicodeError):
            self._warn_policy_file(path)
            return dict(DEFAULT_TIER_TABLE)
        if not isinstance(value, dict):
            self._warn_policy_file(path)
            return dict(DEFAULT_TIER_TABLE)
        return value

    def _tier_policy(self) -> dict:
        path = pool_home() / "tier_policy.json"
        try:
            with open(path, encoding="utf-8") as stream:
                value = json.load(stream)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, UnicodeError):
            self._warn_policy_file(path)
            return {}
        if not isinstance(value, dict):
            self._warn_policy_file(path)
            return {}
        return value

    @staticmethod
    def _hard_threshold() -> float:
        return float(_env_number("POOL_TIER_HARD", pool_policy.PolicyConfig.hard))

    def _policy_config(self, *, tier_table=None, model_policy=None) -> pool_policy.PolicyConfig:
        return pool_policy.PolicyConfig(
            soft=float(swap_threshold()),
            hard=self._hard_threshold(),
            urgent_s=float(_env_number("POOL_TIER_URGENT_S", pool_policy.URGENT_S)),
            drain_lead=float(_env_number("POOL_TIER_DRAIN_LEAD_S", 300.0)),
            max_arm_wait=float(_env_number(
                "POOL_TIER_MAX_ARM_WAIT_S",
                pool_policy.PolicyConfig.max_arm_wait)),
            urgent_arm_wait=float(_env_number("POOL_TIER_URGENT_ARM_WAIT_S", 120.0)),
            cheap_prompt_tokens=int(_env_number("POOL_TIER_CHEAP_PROMPT_TOKENS", 4000, integer=True)),
            min_dwell=float(_env_number("POOL_TIER_MIN_DWELL_S", 600.0)),
            tier_table=self._tier_table() if tier_table is None else tier_table,
            model_policy=self._tier_policy() if model_policy is None else model_policy,
            drain=self._drain,
        )

    def _policy_candidates(self, now: float, readable=None) -> tuple[pool_policy.Candidate, ...]:
        result = []
        for record in self._records.values():
            reason = "reauth"
            if record.cooldown_until > now:
                reason = "hard_quota"
            result.append(pool_policy.Candidate(
                account_id=record.key, quota=record.quota, ordinal=record.ordinal,
                tier_manual=record.tier_manual, tier_detected=record.tier_detected,
                eligible=self._eligible(record, now, readable), model_blocks=record.model_blocks,
                ineligible_reason=reason, priority=record.priority,
                # The end of the Codex priority scale is the explicit reserve.
                last_resort=record.priority == 99,
            ))
        return tuple(result)

    @staticmethod
    def _policy_binding(binding: dict) -> pool_policy.Binding:
        return pool_policy.Binding(
            account_id=str(binding.get("account_id") or ""),
            armed_at=_finite_number(binding.get("armed_at")),
            deadline=_finite_number(binding.get("deadline")),
            last_swap_at=_finite_number(binding.get("last_swap_at")),
        )

    def _pinned_key(self, now: float) -> str:
        live = self._live_pin(now)
        return str(live.get("account_id") or "") if live else ""

    def _live_pin(self, now: float) -> Optional[dict]:
        if self._pin is not None:
            until = _finite_number(self._pin.get("until"))
            if until is not None and until <= now:
                self._pin = None
                self._persist(immediate=True)
        return dict(self._pin) if self._pin is not None else None

    def reload(self) -> None:
        with self._lock:
            state = self._load_state()
            self._preserved_state = copy.deepcopy(state)
            access = ""
            primary_id = ""
            primary_email = ""
            primary_plan = ""
            primary_readable = True
            try:
                access, primary_id = self.primary_get(force_refresh=False)
                payload = _jwt_payload(access)
                claim = payload.get("https://api.openai.com/auth")
                if not isinstance(claim, dict):
                    claim = {}
                primary_plan = str(claim.get("chatgpt_plan_type") or "")
                primary_id = str(primary_id or claim.get("chatgpt_account_id") or "")
                identity = {}
                if self.primary_identity is not None:
                    try:
                        found = self.primary_identity()
                        identity = found if isinstance(found, dict) else {}
                    except Exception:
                        identity = {}
                # The email claim is absent from the access token; fall back to it
                # anyway so a future format change cannot silently regress.
                primary_email = str(identity.get("email") or payload.get("email") or "")
            except Exception:
                primary_readable = False

            records: dict[str, AccountRecord] = {}
            primary = AccountRecord(
                key="primary", ordinal=0, account_id=primary_id,
                email=primary_email, plan=primary_plan,
                primary_get=self.primary_get, readable=primary_readable,
                credential_identity=hashlib.sha256(str(access).encode("utf-8")).hexdigest(),
            )
            self._apply_cached(primary, self._state_for(state, "primary"))
            records["primary"] = primary

            directory = accounts_dir()
            paths = sorted(directory.glob("*.json")) if directory.is_dir() else []
            for path in paths:
                try:
                    with open(path, encoding="utf-8") as stream:
                        data = json.load(stream)
                    if not isinstance(data, dict) or data.get("bridge_store") != STORE_TYPE:
                        raise ValueError("foreign")
                    if data.get("type") not in (None, ""):
                        raise ValueError("foreign")
                    tokens = data.get("tokens")
                    if not isinstance(tokens, dict):
                        raise ValueError("tokens")
                    token_id = str(tokens.get("account_id") or "")
                    jwt_id, email, plan = _identity_from_tokens(tokens)
                    if not token_id or path.stem != token_id or jwt_id != token_id:
                        raise ValueError("identity")
                    if primary_id and token_id == primary_id:
                        raise ValueError("duplicate")
                    if token_id in records:
                        raise ValueError("duplicate")
                except Exception:
                    self._warn_path(path)
                    continue
                record = AccountRecord(
                    key=token_id, ordinal=len(records), account_id=token_id,
                    email=email, plan=plan, path=path,
                    auth_factory=self.auth_factory, readable=True,
                    credential_identity=hashlib.sha256(json.dumps(tokens, sort_keys=True)
                                                      .encode("utf-8")).hexdigest(),
                )
                self._apply_cached(record, self._state_for(state, token_id))
                records[token_id] = record

            requested = state.get("active_account_id")
            if requested == primary_id and primary_id:
                requested = "primary"
            self._active_key = requested if requested in records else "primary"
            for key, record in records.items():
                old = self._records.get(key)
                epoch = self._epochs.get(key, -1)
                if (old is None or old.account_id != record.account_id
                        or old.path != record.path
                        or old.credential_identity != record.credential_identity):
                    epoch += 1
                else:
                    record._auth_state = old._auth_state
                record.epoch = epoch
                self._epochs[key] = epoch
            self._records = records
            self._handles = {key: AccountHandle(self, record) for key, record in records.items()}
            self._quota_history.sync_accounts(records)
            raw_pin = state.get("pin")
            self._pin = dict(raw_pin) if isinstance(raw_pin, dict) and raw_pin.get("account_id") else None
            if self._pin is not None:
                # The CLI can log in as the pinned account, which drops its pooled
                # copy: follow the pin to the row that stands for it now.
                self._pin["account_id"] = self._resolve_key(
                    self._pin["account_id"]) or self._pin["account_id"]
            self._drain = bool(state.get("drain"))
            if tier_scheduler_enabled():
                now = self.now()
                for record in records.values():
                    record.tier_detected = self._detected_tier(record.plan)
                raw_affinity = state.get("affinity")
                self._affinity = {}
                if isinstance(raw_affinity, dict):
                    for key, value in raw_affinity.items():
                        self._affinity[str(key)] = self._normalise_binding(value, self._active_key, now)
                if "default" not in self._affinity:
                    self._affinity["default"] = self._binding_data(self._active_key, now)
                self._active_key = self._affinity["default"]["account_id"]
                self._cleanup_affinity(now)
            else:
                self._affinity = {}

    def pool_active(self) -> bool:
        with self._lock:
            return pool_enabled() and len(self._records) > 1

    def _primary_superseded(self) -> bool:
        """The primary login is gone and a pooled account now holds its identity.

        With no readable ``~/.codex/auth.json`` (the Codex CLI can keep its login
        in the OS keyring instead) the primary has no account id, so re-logging
        the same account from the dashboard cannot be recognised as the primary
        and lands as a new pool account. The dead row keeps its cached email and
        cannot be removed, which left two rows for one account (2026-09-27).
        It is already ineligible for selection; this only hides it. Once the
        file is readable again the pooled copy is refused as a duplicate and the
        primary comes back on its own."""
        primary = self._records.get("primary")
        if primary is None or primary.readable:
            return False
        email = primary.email.strip().lower()
        return bool(email) and any(
            key != "primary" and record.email.strip().lower() == email
            for key, record in self._records.items())

    @contextmanager
    def _selection_inputs(self, *, status=False):
        # reload publishes a new dict. Retry a raced snapshot rather than
        # applying an old account's readability to its replacement. No cache:
        # operators can change policy or remove a file between any two turns.
        files = {}
        if tier_scheduler_enabled():
            files["tier_table"] = self._tier_table()
            if not status:
                files["model_policy"] = self._tier_policy()
        while True:
            records = self._records
            readable = {key: self._readable(row) for key, row in records.items()}
            with self._lock:
                if records is self._records:
                    yield readable, files
                    return

    @staticmethod
    def _readable(record: AccountRecord) -> bool:
        readable = record.readable
        if record.path is not None:
            try:
                readable = record.path.is_file() and os.access(record.path, os.R_OK)
            except OSError:
                readable = False
        return readable

    def _eligible(self, record: AccountRecord, now: float, readable=None) -> bool:
        available = self._readable(record) if readable is None else readable[record.key]
        return available and not record.needs_reauth and record.cooldown_until <= now

    @staticmethod
    def _rank(record: AccountRecord) -> tuple[int, float, int]:
        value = score(record.quota)
        return (value is None, value if value is not None else 0.0, record.ordinal)

    def _make_active(self, key: str) -> bool:
        if key == self._active_key:
            return False
        self._active_key = key
        self._persist(immediate=True)
        return True

    def _commit_binding(self, binding: dict, expected_generation: int,
                        decision: pool_policy.Decision, now: float) -> bool:
        if int(binding.get("generation", 0)) != expected_generation:
            return False
        updated = decision.binding
        before = (
            binding.get("account_id"), binding.get("armed_at"), binding.get("deadline"),
            binding.get("last_swap_at"),
        )
        after = (updated.account_id, updated.armed_at, updated.deadline, updated.last_swap_at)
        binding.update({
            "account_id": updated.account_id or binding.get("account_id") or "primary",
            "armed_at": updated.armed_at, "deadline": updated.deadline,
            "last_swap_at": updated.last_swap_at, "last_seen": now,
        })
        if before != after:
            binding["generation"] = expected_generation + 1
            return True
        return False

    def _select_policy(self, req_id: Any, session_key: Any, model: Any,
                       prompt_tokens: Optional[int], request_generation: Any = None, *,
                       readable, files) -> AccountHandle:
        now = self.now()
        key, binding, created = self._session_binding(session_key, now)
        expected = int(binding.get("generation", 0))
        previous = str(binding.get("account_id") or "primary")
        decision = pool_policy.decide(
            pool_policy.Binding() if created else self._policy_binding(binding),
            self._policy_candidates(now, readable), now, self._policy_config(**files),
            # A new session has no account-local prompt cache to preserve, so start
            # it unbound and let policy.choose select the optimum immediately.
            prompt_tokens=prompt_tokens, model=model, pin=self._live_pin(now),
        )
        if decision.action == "hold" and decision.reason == "model_gate":
            raise pool_policy.NoEligibleAccountError(
                "no eligible account for requested model")
        changed = self._commit_binding(binding, expected, decision, now)
        if isinstance(request_generation, list):
            request_generation[:] = [int(binding.get("generation", expected))]
        selected = str(binding.get("account_id") or previous)
        if key == "default":
            self._active_key = selected
        if created or changed:
            self._persist(immediate=True)
        else:
            self._persist(immediate=False)
        if changed and selected != previous and self.log_fn is not None:
            try:
                old = self._records.get(previous)
                new = self._records.get(selected)
                self.log_fn(
                    f"codex account-swap req={req_id} from=#{old.ordinal if old else 0} "
                    f"to=#{new.ordinal if new else 0} reason={decision.reason} "
                    f"tier={new.tier_manual or new.tier_detected if new else ''} session={key} "
                    f"est_tokens={prompt_tokens}"
                )
            except Exception:
                pass
        return self._handles.get(selected) or self._handles["primary"]

    def select_for_turn(self, req_id, *, session_key=None, model=None,
                        prompt_tokens=None, request_generation=None) -> AccountHandle:
        with self._selection_inputs() as (readable, files):
            if not files:
                active = self._records.get(self._active_key) or self._records["primary"]
                if not self.pool_active():
                    return self._handles["primary"]
                now = self.now()
                eligible = [record for record in self._records.values() if self._eligible(record, now, readable)]
                if not self._eligible(active, now, readable) and eligible:
                    chosen = min(eligible, key=self._rank)
                    self._make_active(chosen.key)
                    return self._handles[chosen.key]

                threshold = swap_threshold()
                active_score = score(active.quota)
                if threshold > 0 and active_score is not None and active_score >= threshold:
                    known = [record for record in eligible if score(record.quota) is not None]
                    if known:
                        chosen = min(known, key=self._rank)
                        if chosen.key != active.key:
                            previous = active.ordinal
                            self._make_active(chosen.key)
                            if self.log_fn is not None:
                                try:
                                    self.log_fn(
                                        f"codex account-swap req={req_id} from=#{previous} "
                                        f"to=#{chosen.ordinal} reason=threshold"
                                    )
                                except Exception:
                                    pass
                            return self._handles[chosen.key]
                return self._handles[active.key]
            if not self.pool_active():
                return self._handles["primary"]
            return self._select_policy(
                req_id, session_key, model, prompt_tokens, request_generation,
                readable=readable, files=files)

    def next_account(self, req_id, exclude, reason, *, session_key=None,
                     model=None, expected_generation=None) -> Optional[AccountHandle]:
        if not tier_scheduler_enabled():
            del req_id, reason, session_key, model, expected_generation
            with self._selection_inputs() as (readable, files):
                if not self.pool_active():
                    return None
                excluded = set(exclude or ())
                now = self.now()
                candidates = [
                    record for record in self._records.values()
                    if record.key not in excluded and self._eligible(record, now, readable)
                ]
                if not candidates:
                    return None
                chosen = min(candidates, key=self._rank)
                self._make_active(chosen.key)
                return self._handles[chosen.key]
        del reason
        with self._selection_inputs() as (readable, files):
            if not self.pool_active():
                return None
            now = self.now()
            key, binding, created = self._session_binding(session_key, now)
            current_generation = int(binding.get("generation", 0))
            expected = (
                current_generation if expected_generation is None
                else int(expected_generation)
            )
            decision = pool_policy.next_candidate(
                self._policy_binding(binding), self._policy_candidates(now, readable), exclude,
                now, self._policy_config(**files), model=model, pin=self._live_pin(now),
            )
            if decision.action != "swap" or not decision.account_id:
                if created:
                    self._persist(immediate=True)
                return None
            changed = self._commit_binding(binding, expected, decision, now)
            if key == "default" and changed:
                self._active_key = str(binding.get("account_id") or "primary")
            if created or changed:
                self._persist(immediate=True)
            if not changed and current_generation != expected:
                return self._handles.get(str(decision.account_id))
            return self._handles.get(str(binding.get("account_id")))

    @staticmethod
    def _qacct(record: AccountRecord) -> str:
        """Cross-PC account id for the usage ledger: a short one-way hash of
        the ChatGPT account id (email as fallback). quota_snapshot writes it
        and account_index keys names by it, so both must come from here —
        the ledger has carried this unprefixed form since July."""
        ident = record.account_id or record.email
        return hashlib.sha256(ident.encode("utf-8")).hexdigest()[:10] if ident else ""

    def account_index(self) -> dict:
        """``{qacct: {"tier", "name"}}`` for the dashboard."""
        out = {}
        with self._lock:
            for record in self._records.values():
                key = self._qacct(record)
                if key:
                    out[key] = {"tier": record.tier_manual or record.tier_detected or "",
                                "name": record.email or ("#%s" % record.ordinal)}
        return out

    def _record_for_handle(self, handle: AccountHandle) -> Optional[AccountRecord]:
        key = getattr(handle, "key", None)
        record = self._records.get(key)
        if record is None or getattr(handle, "epoch", None) != record.epoch:
            return None
        return record

    def quota_snapshot(self, handle) -> dict:
        """Quota for the identity that served the request, not its old ordinal."""
        out = {}
        with self._lock:
            record = self._record_for_handle(handle)
            if record is None:
                return out
            if self._qacct(record):
                out["qacct"] = self._qacct(record)
            tier = record.tier_manual or record.tier_detected   # see usage_trend.plan_timeline
            if tier:
                out["qtier"] = tier
            quota = record.quota if isinstance(record.quota, dict) else {}
            for window, field in (("session", "q5h"), ("weekly", "q7d")):
                values = quota.get(window) or {}
                for key, suffix in (("used_percent", ""), ("reset_at", "_r")):
                    value = _finite_number(values.get(key))
                    if value is not None:
                        out[field + suffix] = value
            credits = record.credits if isinstance(record.credits, dict) else {}
            if _finite_number(credits.get("balance")) is not None:
                out["cbal"] = round(float(credits["balance"]), 4)
            if credits.get("limit"):
                out["clim"] = credits["limit"]
        return out

    def _update_quota(self, record: AccountRecord, update: dict, source: str) -> None:
        record.quota = _merge_quota(record.quota, update)
        record.quota_source = source
        record.quota_at = self.now()
        # For the pinned account (the owner's explicit target) and in drain
        # mode, the authoritative WHAM probe lifts an unattributable backoff
        # too: idling that account on one refusal nobody could explain is the
        # "my pin was ignored" the owner reported (2026-09-05); the worst case
        # is one refused request per probe cycle before the backoff re-arms.
        drain_probe_clear = (
            (self._drain or self._pinned_key(record.quota_at) == record.key)
            and source == "wham"
            and record.cooldown_reason == "backoff"
            and record.cooldown_until > record.quota_at
        )
        if (source
                and (_cooldown_clearable(record.cooldown_reason, record.cooldown_until,
                                         record.quota_at, quota_cooldown_s())
                     or drain_probe_clear)
                and not _blocking_quota_resets(record.quota, record.quota_at)):
            record.cooldown_until = 0.0
            record.cooldown_reason = ""
            if self.log_fn is not None:
                try:
                    self.log_fn(
                        f"codex pool cooldown cleared acct=#{record.ordinal} "
                        f"reason={'drain_probe' if drain_probe_clear else 'quota_fresh'}"
                    )
                except Exception:
                    pass
        self._quota_history.record(record.key, record.quota, record.quota_at)
        self._persist(immediate=False)

    def note_headers(self, handle, headers) -> None:
        try:
            parsed = parse_quota_headers(headers)
            credits = parse_credit_headers(headers)
            if not parsed and not credits:
                return
            with self._lock:
                record = self._record_for_handle(handle)
                if record is not None:
                    if credits:
                        record.credits = dict(record.credits, **credits)
                    if parsed:
                        self._update_quota(record, parsed, "headers")
        except Exception:
            return

    def on_hard_quota(self, handle, headers=None) -> None:
        try:
            with self._lock:
                record = self._record_for_handle(handle)
                if record is None:
                    return
                parsed = parse_quota_headers(headers) if headers is not None else None
                if parsed:
                    self._update_quota(record, parsed, "headers")
                now = self.now()
                blocking = _blocking_quota_resets(record.quota, now)
                grace = reset_grace_s()
                if blocking:
                    record.cooldown_until = max(blocking)
                    record.cooldown_reason = "attributed"
                elif _boundary_reset(record.quota, now, grace) is not None:
                    # The refusal landed on a spent window that rolled over just
                    # now: wait out the boundary, not the five-hour fallback.
                    record.cooldown_until = now + grace
                    record.cooldown_reason = "attributed"
                else:
                    record.cooldown_until = now + quota_cooldown_s()
                    record.cooldown_reason = "backoff"
                record.consecutive_failures += 1
                self._persist(immediate=True)
        except Exception:
            return

    def on_auth_failure(self, handle) -> None:
        try:
            with self._lock:
                record = self._record_for_handle(handle)
                if record is not None:
                    record.needs_reauth = True
                    record.consecutive_failures += 1
                    self._persist(immediate=True)
        except Exception:
            return

    def on_success(self, handle) -> None:
        try:
            with self._lock:
                record = self._record_for_handle(handle)
                if record is not None and record.consecutive_failures:
                    record.consecutive_failures = 0
                    self._persist(immediate=False)
        except Exception:
            return

    def _state_data(self) -> dict:
        # Preserve fields this version does not own while rebuilding all known
        # mutable fields. Affinity is the sole feature-gated state: off removes it.
        data = copy.deepcopy(self._preserved_state)
        if not isinstance(data, dict):
            data = {}
        accounts = {}
        preserved_accounts = data.get("accounts")
        if not isinstance(preserved_accounts, dict):
            preserved_accounts = {}
        for key, record in self._records.items():
            cached = preserved_accounts.get(key)
            accounts[key] = copy.deepcopy(cached) if isinstance(cached, dict) else {}
            accounts[key].update({
                "email": record.email,
                "plan": record.plan,
                "priority": record.priority,
                "added_at": record.added_at,
                "quota": _normalise_quota(record.quota),
                "quota_source": record.quota_source,
                "quota_at": record.quota_at,
                "cooldown_until": record.cooldown_until,
                "needs_reauth": record.needs_reauth,
                "consecutive_failures": record.consecutive_failures,
                "tier_manual": record.tier_manual,
                "tier_detected": record.tier_detected,
                "model_blocks": dict(record.model_blocks),
                "model_block_plans": dict(record.model_block_plans),
                "model_block_rev": MODEL_BLOCK_REV,
            })
        data.update({
            "type": STATE_TYPE, "active_account_id": self._active_key,
            "accounts": accounts,
            "pin": dict(self._pin) if self._pin is not None else None,
            "drain": self._drain,
        })
        if tier_scheduler_enabled():
            data["affinity"] = {key: dict(value) for key, value in self._affinity.items()}
        else:
            data.pop("affinity", None)
        return data

    def _persist(self, immediate: bool) -> None:
        if getattr(self, '_retiring', False):
            return  # never overwrite a newer listener's account bindings
        # A newly constructed single-auth pool must be completely side-effect free.
        # An existing state file may still be rewritten after removing the last
        # additional account so stale account metadata is deleted immediately.
        if len(self._records) <= 1 and not state_path().is_file():
            return
        now = self.now()
        if not immediate and now - self._last_passive_write < 30:
            return
        target = state_path()
        parent = target.parent
        parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(parent, 0o700)
        except OSError:
            pass
        atomic_write_json(target, self._state_data(), prefix=".codex-pool.",
                          newline=None, create_parent=False)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        if not immediate:
            self._last_passive_write = now

    def _wham_enabled(self) -> bool:
        return _env_bool("CODEX_BRIDGE_WHAM", True)

    def _probe(self, record: AccountRecord) -> Optional[dict]:
        # Keep the probed credential epoch even if auth I/O or the request
        # overlaps a reload. Ordinal-only changes still resolve this handle.
        handle = AccountHandle(self, record)
        try:
            access, account_id = record.get(force_refresh=False)
            client = self.http or httpx
            response = client.get(
                os.environ.get("CODEX_BRIDGE_WHAM_URL", WHAM_URL),
                headers={"Authorization": f"Bearer {access}", "ChatGPT-Account-Id": account_id},
                timeout=8.0,
            )
            if response.status_code == 401:
                self.on_auth_failure(handle)
                return None
            if response.status_code != 200:
                return None
            try:
                body = response.json()
            except ValueError:
                body = None
            parsed = parse_wham_payload(body)
            server_plan = _wham_plan(body)
            if (server_plan and token_plan(access)
                    and server_plan != token_plan(access)
                    and self.claim_plan_refresh(handle)):
                self._refresh_stale_plan(handle, access, server_plan)
            with self._lock:
                current = self._record_for_handle(handle)
                if current is None:
                    return None
                # Only a JSON object counts as the server answering: a
                # 200 HTML page from something on the path proves nothing.
                if isinstance(body, dict):
                    self._note_live_account(current, _probe_plan(access, body))
                    credits = parse_wham_credits(body)
                    if credits:
                        current.credits = dict(current.credits, **credits)
                if parsed:
                    self._update_quota(current, parsed, "wham")
            return parsed or None
        except Exception:
            return None

    def _note_live_account(self, record: AccountRecord, plan: str) -> None:
        """A 200 from WHAM proves the stored login still works (lock held).

        A lapsed and renewed subscription keeps the same login, so the plan the
        server reports now replaces the one read at sign-in, and a reauth mark
        left by an earlier 401 is lifted -- no re-login needed (owner
        2026-09-28). A dead login never gets here: its token either fails to
        load or answers 401."""
        changed = self._set_plan(record, plan)
        changed = self._drop_blocks_from_other_plans(record) or changed
        if record.needs_reauth:
            record.needs_reauth = False
            record.consecutive_failures = 0
            changed = True
            self._log(f"codex pool reauth cleared acct=#{record.ordinal} reason=probe_ok")
        if changed:
            self._persist(immediate=True)

    def _set_plan(self, record: AccountRecord, plan: str) -> bool:
        """Adopt a new plan (lock held). Model blocks were learned under the
        old plan's entitlements, so they go with it: otherwise an account that
        was free for a while stays shut out of the paid models for the rest of
        the block TTL after the subscription is renewed."""
        if not plan or plan == record.plan:
            return False
        previous = record.plan
        record.plan = plan
        if tier_scheduler_enabled():
            record.tier_detected = self._detected_tier(plan)
        self._log(f"codex pool plan changed acct=#{record.ordinal} "
                  f"plan={_safe_plan(plan)} (was {_safe_plan(previous) or '-'})")
        if record.model_blocks:
            self._log(f"codex pool model blocks cleared acct=#{record.ordinal} "
                      f"families={len(record.model_blocks)} reason=plan_changed")
            record.model_blocks = {}
        record.model_block_plans = {}
        return True

    def _drop_blocks_from_other_plans(self, record: AccountRecord) -> bool:
        """Drop blocks learned under a plan other than the live one (lock held).

        A block from before plans were recorded is kept only while the account
        is free: on a paid plan it is most likely the free-era refusal, and a
        wrong guess costs one refusal that re-learns it with its plan."""
        plan = record.plan
        if not plan:
            return False
        stale = [family for family in record.model_blocks
                 if record.model_block_plans.get(family, "") != plan
                 and (family in record.model_block_plans or plan != "free")]
        if not stale:
            return False
        for family in stale:
            record.model_blocks.pop(family, None)
            record.model_block_plans.pop(family, None)
        self._log(f"codex pool model blocks cleared acct=#{record.ordinal} "
                  f"families={len(stale)} reason=learned_under_other_plan "
                  f"plan={_safe_plan(plan)}")
        return True

    def recheck_model_blocks(self, model) -> bool:
        """Every account is blocked for ``model``: ask the server again now.

        A renewed subscription would otherwise wait for the 30-min probe (or the
        block TTL) while every request is refused locally without ever reaching
        the server. Each blocked account is rechecked at most once a minute.
        Returns whether any of them is now unblocked."""
        family = pool_policy.model_family(model)
        with self._lock:
            if not family or not self.pool_active() or not self._wham_enabled():
                return False
            now = self.now()
            records = [record for record in self._records.values()
                       if pool_policy.is_blocked(record.model_blocks, family, now)
                       and now - record.block_recheck_at >= BLOCK_RECHECK_MIN_S]
            for record in records:
                record.block_recheck_at = now
        for record in records:
            self._probe(record)
        with self._lock:
            now = self.now()
            return any(not pool_policy.is_blocked(record.model_blocks, family, now)
                       for record in records)

    def claim_plan_refresh(self, handle) -> bool:
        """Reserve this account's next stale-plan token re-issue, if one is due."""
        with self._lock:
            record = self._record_for_handle(handle)
            if record is None:
                return False
            now = self.now()
            if now - record.plan_refresh_at < PLAN_REFRESH_MIN_S:
                return False
            record.plan_refresh_at = now
            return True

    def note_plan_refreshed(self, handle, before: str, after: str) -> None:
        """A forced re-issue moved the token's plan claim from before to after."""
        if not after or after == before:
            return
        with self._lock:
            record = self._record_for_handle(handle)
            if record is None:
                return
            cleared = bool(record.model_blocks)
            if not self._set_plan(record, after) and cleared:
                # record.plan already held the live plan (from WHAM) while the
                # token lagged: the blocks came from the stale token.
                self._log(f"codex pool model blocks cleared acct=#{record.ordinal} "
                          f"families={len(record.model_blocks)} reason=token_plan_refreshed")
                record.model_blocks = {}
            record.model_block_plans = {}
            self._persist(immediate=True)

    def _refresh_stale_plan(self, handle, access: Any, server_plan: str) -> None:
        """Re-issue a token whose plan claim lags the live plan (no lock held)."""
        before = token_plan(access)
        try:
            fresh, _ = handle.get(force_refresh=True)
        except Exception as exc:
            self._log(f"codex pool plan refresh failed acct=#{handle.ordinal} "
                      f"error={type(exc).__name__}")
            return
        after = token_plan(fresh)
        self._log(f"codex pool plan refresh acct=#{handle.ordinal} "
                  f"token_plan={_safe_plan(before)}->{_safe_plan(after) or '-'} "
                  f"server_plan={_safe_plan(server_plan)}")
        self.note_plan_refreshed(handle, before, after)

    def _log(self, message: str) -> None:
        if self.log_fn is not None:
            try:
                self.log_fn(message)
            except Exception:
                pass

    def refresh_quota(self, account_id=None) -> dict:
        if not self._wham_enabled():
            return {}
        with self._lock:
            if not self.pool_active():
                return {}
            key = account_id
            if key and key not in self._records:
                for candidate_key, record in self._records.items():
                    if record.account_id == key:
                        key = candidate_key
                        break
            records = [self._records[key]] if key in self._records else (
                [] if account_id is not None else list(self._records.values())
            )
        result = {}
        ok = 0
        for record in records:
            parsed = self._probe(record)
            if parsed is not None:
                result[record.key] = parsed
                ok += 1
        if records and self.log_fn is not None:
            try:
                self.log_fn(
                    f"codex pool quota-refresh accounts={len(records)} "
                    f"ok={ok} fail={len(records) - ok}"
                )
            except Exception:
                pass
        return result

    def add_account(self, token_payload) -> str:
        if not isinstance(token_payload, dict):
            raise ValueError("token payload must be an object")
        if isinstance(token_payload.get("tokens"), dict):
            tokens = dict(token_payload["tokens"])
            last_refresh = token_payload.get("last_refresh")
        else:
            tokens = {
                name: token_payload.get(name)
                for name in ("id_token", "access_token", "refresh_token", "account_id")
            }
            last_refresh = token_payload.get("last_refresh")
        jwt_id, _email, _plan = _identity_from_tokens(tokens)
        account_id = str(tokens.get("account_id") or jwt_id or "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", account_id):
            raise ValueError("invalid account_id")
        if jwt_id != account_id:
            raise ValueError("token payload account identity mismatch")
        # An OAuth token response carries the account id only inside the JWT
        # claims; reload() requires it as an explicit tokens.account_id, so
        # stamp the resolved id rather than persisting the null we derived it
        # from.  Null-valued token slots are dropped for the same reason.
        tokens = {name: value for name, value in tokens.items() if value is not None}
        tokens["account_id"] = account_id
        with self._lock:
            primary = self._records.get("primary")
            if primary and primary.account_id == account_id:
                raise ValueError(
                    "this is the primary account (~/.codex/auth.json), not a pool "
                    "account; re-login it with `codex login` in a terminal"
                )
            target = accounts_dir() / f"{account_id}.json"
            data = {
                "bridge_store": STORE_TYPE,
                "OPENAI_API_KEY": None,
                "tokens": tokens,
                "last_refresh": last_refresh or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            }
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(target.parent, 0o700)
            except OSError:
                pass
            atomic_write_json(target, data, prefix=".codex-account.",
                              newline=None, create_parent=False)
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
            self.reload()
            record = self._records.get(account_id)
            if record is None:
                # Do not leave an unusable file behind to be re-warned about on
                # every subsequent reload.
                try:
                    target.unlink()
                except OSError:
                    pass
                self.reload()
                raise ValueError("saved account failed validation")
            # The new login replaces credential-specific failures, not the
            # account's quota cooldowns or locally configured policy.
            record.needs_reauth = False
            record.consecutive_failures = 0
            record.added_at = self.now()
            self._persist(immediate=True)
            return account_id

    def remove_account(self, account_id) -> bool:
        with self._lock:
            key = str(account_id)
            if key == "primary" or key not in self._records:
                return False
            record = self._records[key]
            if record.path is None:
                return False
            try:
                record.path.unlink()
            except FileNotFoundError:
                pass
            if self._active_key == key:
                self._active_key = "primary"
            # Persist removal while another account still makes persistence useful.
            old_active = self._active_key
            self.reload()
            self._active_key = old_active if old_active in self._records else "primary"
            if tier_scheduler_enabled():
                now = self.now()
                for binding in self._affinity.values():
                    if binding.get("account_id") == key:
                        binding.update(self._binding_data(self._active_key, now))
                if self._pin is not None and self._pin.get("account_id") == key:
                    self._pin = None
            self._persist(immediate=True)
            return True

    def _resolve_key(self, account_id: Any) -> Optional[str]:
        key = str(account_id)
        if key in self._records:
            return key
        for candidate, record in self._records.items():
            if record.account_id == key:
                return candidate
        return None

    def set_active(self, account_id) -> bool:
        with self._lock:
            key = self._resolve_key(account_id)
            if key is None:
                return False
            if not tier_scheduler_enabled():
                self._make_active(key)
                return True
            now = self.now()
            _session, binding, _created = self._session_binding("default", now)
            changed = binding.get("account_id") != key
            if changed:
                generation = int(binding.get("generation", 0))
                binding.update(self._binding_data(key, now))
                binding["generation"] = generation + 1
            self._active_key = key
            if changed:
                self._persist(immediate=True)
            return True

    def set_priority(self, account_key, priority) -> bool:
        """Set this machine's ordering preference for an account (see ClaudePool)."""
        try:
            value = int(priority or 0)
        except (TypeError, ValueError):
            return False
        with self._lock:
            key = self._resolve_key(account_key)
            if key is None:
                return False
            self._records[key].priority = value
            self._persist(immediate=True)
            return True

    def set_tier(self, account_key, tier) -> bool:
        with self._lock:
            key = self._resolve_key(account_key)
            if key is None:
                return False
            value = str(tier or "").strip().lower()
            self._records[key].tier_manual = value
            self._persist(immediate=True)
            return True

    def set_pin(self, account_id_or_None, ttl=None) -> bool:
        with self._lock:
            if account_id_or_None is None:
                self._pin = None
                self._persist(immediate=True)
                return True
            key = self._resolve_key(account_id_or_None)
            if key is None:
                return False
            now = self.now()
            duration = _finite_number(ttl)
            self._pin = {
                "account_id": key,
                "until": now + max(0.0, duration) if duration is not None else None,
                "set_at": now,
            }
            self._persist(immediate=True)
            return True

    def set_drain(self, enabled) -> bool:
        """Toggle drain mode ("한도 다털기") for this pool -- see pool_policy."""
        with self._lock:
            value = bool(enabled)
            if self._drain == value:
                return False
            self._drain = value
            self._persist(immediate=True)
            return True

    def drain_enabled(self) -> bool:
        with self._lock:
            return self._drain

    def pin_status(self) -> Optional[dict]:
        with self._lock:
            if not tier_scheduler_enabled():
                return None
            return self._live_pin(self.now())

    def on_model_blocked(self, handle, family, ttl=None, *, plan_refusal=False) -> bool:
        with self._lock:
            record = self._record_for_handle(handle)
            name = pool_policy.model_family(family)
            if record is None or not name:
                return False
            duration = _finite_number(ttl)
            if duration is None:
                duration = float(_env_number(
                    "POOL_MODEL_BLOCK_TTL_S", DEFAULT_MODEL_BLOCK_TTL_S))
                if plan_refusal and self._paid_plan(record.plan):
                    duration = min(duration, PAID_PLAN_REFUSAL_TTL_S)
            record.model_blocks[name] = self.now() + max(0.0, duration)
            record.model_block_plans[name] = record.plan
            self._persist(immediate=True)
            return True

    def clear_model_block(self, handle, family) -> bool:
        with self._lock:
            record = self._record_for_handle(handle)
            name = pool_policy.model_family(family)
            if record is None or name not in record.model_blocks:
                return False
            del record.model_blocks[name]
            record.model_block_plans.pop(name, None)
            self._persist(immediate=True)
            return True

    def start_priming(self) -> Optional[threading.Thread]:
        with self._lock:
            if not self.pool_active():
                return None
            if self._prime_thread is not None and self._prime_thread.is_alive():
                return self._prime_thread

            def run() -> None:
                while True:
                    self.refresh_quota()
                    time.sleep(30 * 60)

            self._prime_thread = threading.Thread(target=run, name="codex-pool-primer", daemon=True)
            self._prime_thread.start()
            return self._prime_thread

    def health_status(self) -> dict:
        """Liveness only, without the lock held by reload/OAuth and fsync.

        reload() replaces the records dict whole. Keep one published generation
        while counting; the dashboard's detailed status remains unchanged.
        """
        records = self._records
        primary = records.get("primary")
        hidden = bool(primary is not None and not primary.readable
                      and primary.email.strip() and any(
                          key != "primary" and record.email.strip().lower()
                          == primary.email.strip().lower()
                          for key, record in records.items()))
        enabled = pool_enabled()
        return {"enabled": enabled, "active": enabled and len(records) > 1,
                "account_count": len(records) - int(hidden)}

    def status(self) -> dict:
        try:
            with self._selection_inputs(status=True) as (readable, files):
                now = self.now()
                if files:
                    self._cleanup_affinity(now)
                    default = self._affinity.get("default") or self._binding_data(self._active_key, now)
                    active_key = str(default.get("account_id") or "primary")
                    self._active_key = active_key
                else:
                    active_key = self._active_key
                order = {}
                if files:
                    tier_table = files["tier_table"]
                    order = pool_policy.selection_order(
                        self._policy_candidates(now, readable), now, tier_table,
                        pin=self._live_pin(now), drain=self._drain, hard=self._hard_threshold())
                accounts = []
                hide_primary = self._primary_superseded()
                for record in sorted(self._records.values(), key=lambda item: item.ordinal):
                    if hide_primary and record.key == "primary":
                        continue
                    visible = _expired_windows_dropped(record.quota, now)
                    item = {
                        "ordinal": record.ordinal,
                        # Dashboard actions join rows to pin/affinity by pool key,
                        # not the upstream account id (different for primary).
                        "account_id": record.key,
                        "email": record.email,
                        "plan": record.plan,
                        "active": record.key == active_key,
                        "quota": visible,
                        "quota_eta": {
                            name: eta for name in _WINDOWS
                            if (eta := self._quota_history.eta(
                                record.key, name,
                                (visible.get(name) or {}).get("reset_at"))) is not None
                        },
                        "cooldown_until": record.cooldown_until,
                        "priority": record.priority,
                        "needs_reauth": record.needs_reauth,
                        "quota_source": record.quota_source,
                        "quota_age": max(0.0, now - record.quota_at) if record.quota_at else None,
                    }
                    if files:
                        item.update({
                            "tier_manual": record.tier_manual,
                            "tier_detected": record.tier_detected,
                            "tier": pool_policy.resolve_tier(
                                record.tier_manual, record.tier_detected),
                            "tier_rank": pool_policy.tier_rank(
                                record.tier_manual or record.tier_detected, tier_table),
                            "model_blocks": dict(record.model_blocks),
                            "select_rank": order.get(record.key),
                        })
                    accounts.append(item)
                result = {
                    "enabled": pool_enabled(),
                    "active": self.pool_active(),
                    "active_account_id": active_key,
                    "accounts": accounts,
                }
                if files:
                    result["affinity"] = {key: dict(value) for key, value in self._affinity.items()}
                    result["pin"] = self._live_pin(now)
                    result["drain"] = self._drain
                return result
        except Exception:
            return {"enabled": pool_enabled(), "active": False, "active_account_id": "primary", "accounts": []}


__all__ = [
    "AccountHandle", "AccountRecord", "CodexPool", "accounts_dir",
    "classify_window", "classify_window_minutes", "parse_quota_headers",
    "parse_wham_payload", "pool_enabled", "pool_home", "quota_cooldown_s",
    "score", "state_path", "swap_threshold", "reset_grace_s",
]
