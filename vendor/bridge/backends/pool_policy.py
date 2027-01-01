"""Pure account-pool ranking and swap policy.

The module deliberately owns no clock, persistence, logging, or pool objects.  Callers
construct immutable snapshots and pass the current epoch explicitly.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import math
import re
from typing import Any, Iterable, Mapping, Optional


UNKNOWN_TIER_RANK = 99
URGENT_S = 2700.0


@dataclass(frozen=True)
class WindowView:
    blocking_used: Optional[float]
    salvage_slack: Optional[float]
    live_windows: tuple[tuple[str, Optional[float], Optional[float], Any], ...]


@dataclass(frozen=True)
class Candidate:
    account_id: str
    quota: Mapping[str, Any]
    ordinal: int = 0
    tier: str = ""
    tier_manual: str = ""
    tier_detected: str = ""
    eligible: bool = True
    model_blocks: Any = None
    model_quota: Any = None
    ineligible_reason: str = "reauth"
    # Per-machine preference; lower is chosen first, 0 is unset. Two machines
    # sharing one pool set opposite preferences so each drives its own account.
    priority: int = 0
    # Opt-in by provider. A reserve yields to every usable ordinary account,
    # even across tiers or inside the urgent-reset bucket.
    last_resort: bool = False

    @property
    def effective_tier(self) -> str:
        return resolve_tier(self.tier_manual or self.tier, self.tier_detected)


@dataclass(frozen=True)
class Binding:
    account_id: str = ""
    armed_at: Optional[float] = None
    deadline: Optional[float] = None
    last_swap_at: Optional[float] = None
    armed_reason: str = ""


@dataclass(frozen=True)
class Pin:
    account_id: str
    until: Optional[float] = None
    set_at: Optional[float] = None


@dataclass(frozen=True)
class PolicyConfig:
    soft: float = 80.0
    hard: float = 95.0
    urgent_s: float = URGENT_S
    drain_lead: float = 300.0
    # A voluntary swap (threshold/tier_displace) exists to spend the cheaper
    # account first -- an optimisation, not a requirement, since hard_quota still
    # forces the move at 95%. Its old 20-minute deadline assumed the cheap-prompt
    # escape would open, which never happens on a coding agent's traffic: every
    # prompt after the first turn exceeds cheap_prompt_tokens, so the deadline
    # fired mid-session and rewrote the whole prompt cache (measured: one swap at
    # 144k tokens). Waiting a session's lifetime instead lets distribution happen
    # where it is free -- at the next session's binding. urgent_arm_wait is
    # untouched: that swap is paid for with quota that was going to expire.
    max_arm_wait: float = 21600.0
    urgent_arm_wait: float = 120.0
    cheap_prompt_tokens: int = 4000
    min_dwell: float = 600.0
    tier_table: Any = None
    model_policy: Any = None
    # Drain mode ("한도 다털기", owner 2026-09-05; API-only since 2026-09-06 --
    # the dashboard control for "spend this account first" is the pin): the
    # account a session is on is never left for the requested model until that
    # account is actually drained -- a live window at 100%/exhausted/rejected
    # or the model family's own window spent. No SOFT arming, no HARD 95%
    # pre-emption, no tier or salvage displacement; a session that overflowed
    # onto another account stays there (sticky) until *that* one is drained
    # too, unless a pin pulls it back.
    drain: bool = False


@dataclass(frozen=True)
class Decision:
    action: str
    account_id: Optional[str]
    reason: str
    binding: Binding


class NoEligibleAccountError(LookupError):
    """The pool has accounts, but none may serve the requested model."""


def _number(value: Any) -> Optional[float]:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) else None


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def _binding(value: Any) -> Binding:
    if isinstance(value, Binding):
        return value
    return Binding(
        account_id=str(_field(value, "account_id", "") or ""),
        armed_at=_number(_field(value, "armed_at")),
        deadline=_number(_field(value, "deadline")),
        last_swap_at=_number(_field(value, "last_swap_at")),
        armed_reason=str(_field(value, "armed_reason", "") or ""),
    )


def _config(value: Any) -> PolicyConfig:
    if isinstance(value, PolicyConfig):
        return value
    aliases = {
        "soft": ("soft", "SOFT"),
        "hard": ("hard", "HARD"),
        "urgent_s": ("urgent_s", "URGENT_S"),
        "drain_lead": ("drain_lead", "DRAIN_LEAD"),
        "max_arm_wait": ("max_arm_wait", "MAX_ARM_WAIT"),
        "urgent_arm_wait": ("urgent_arm_wait", "URGENT_ARM_WAIT"),
        "cheap_prompt_tokens": ("cheap_prompt_tokens", "CHEAP_PROMPT_TOKENS"),
        "min_dwell": ("min_dwell", "MIN_DWELL"),
        "tier_table": ("tier_table", "TIER_TABLE", "table"),
        "model_policy": ("model_policy", "MODEL_POLICY"),
        "drain": ("drain", "DRAIN"),
    }
    defaults = PolicyConfig()
    values = {}
    for field_name, names in aliases.items():
        found = getattr(defaults, field_name)
        for name in names:
            marker = object()
            candidate = _field(value, name, marker)
            if candidate is not marker:
                found = candidate
                break
        values[field_name] = found
    return PolicyConfig(**values)


def window_view(quota: Any, now: float) -> WindowView:
    """Return independent blocking and salvage projections of live quota windows.

    A window with no reset timestamp remains live for blocking purposes but cannot
    supply salvage slack, because an unknown expiry cannot be scheduled for
    salvage.  Invalid/missing usage is preserved as ``None`` in ``live_windows``
    and does not contribute to either projection.
    """
    live = []
    blocking = []
    salvage = []
    if isinstance(quota, Mapping):
        for name, raw in quota.items():
            if not isinstance(raw, Mapping):
                continue
            used = _number(raw.get("used_percent"))
            reset = _number(raw.get("reset_at"))
            if reset is not None and reset <= now:
                continue
            status = raw.get("status")
            live.append((str(name), used, reset, status))
            if used is not None:
                blocking.append(used)
                if used < 100.0 and reset is not None:
                    salvage.append(reset - now)
    return WindowView(
        blocking_used=max(blocking) if blocking else None,
        salvage_slack=min(salvage) if salvage else None,
        live_windows=tuple(live),
    )


def _normalise(value: Any) -> str:
    return str(value or "").strip().lower()


def tier_rank(tier: Any, table: Any) -> int:
    """Return a tier's configured rank, or 99 for an absent/unknown tier."""
    name = _normalise(tier)
    if not name or not isinstance(table, Mapping):
        return UNKNOWN_TIER_RANK
    ranks = table.get("tiers") if isinstance(table.get("tiers"), Mapping) else table
    value = ranks.get(name)
    if value is None:
        for key, candidate in ranks.items():
            if _normalise(key) == name:
                value = candidate
                break
    if isinstance(value, Mapping):
        value = value.get("rank")
    try:
        return int(value)
    except (TypeError, ValueError):
        return UNKNOWN_TIER_RANK


def resolve_tier(manual: Any, detected: Any) -> str:
    """Resolve and normalize a tier, with a manual tag taking precedence."""
    return _normalise(manual) or _normalise(detected)


def tier_conflict(manual: Any, detected: Any) -> bool:
    manual_name, detected_name = _normalise(manual), _normalise(detected)
    return bool(manual_name and detected_name and manual_name != detected_name)


def model_family(model_name: Any) -> str:
    """Map an unambiguous vendor model name to its scheduling family."""
    normalized = _normalise(model_name)
    if not normalized:
        return normalized
    tokens = tuple(part for part in re.split(r"[^a-z0-9]+", normalized) if part)
    if tokens and tokens[0] == "claude":
        # Bridge aliases put the actual provider immediately after ``claude``.
        # Do not let later marketing/version tokens (for example Gemini "pro")
        # override that vendor boundary.
        if len(tokens) > 1 and tokens[1] == "antigravity":
            return normalized
        for family in ("opus", "sonnet", "haiku", "fable"):
            if family in tokens[1:]:
                return family
        if len(tokens) > 1 and tokens[1] == "codex":
            if "sol" in tokens[2:]:
                return "sol"
            if "pro" in tokens[2:]:
                return "pro"
        return normalized
    if tokens and (tokens[0] == "gpt" or "codex" in tokens):
        if "sol" in tokens:
            return "sol"
        if "pro" in tokens:
            return "pro"
        return normalized
    # Policy entries may name a family directly.
    if len(tokens) == 1 and tokens[0] in ("opus", "sonnet", "haiku", "fable", "sol", "pro"):
        return tokens[0]
    return normalized


def is_model_denied(tier: Any, family: Any, policy: Any) -> bool:
    """Evaluate a tier policy. Empty/missing tiers and families are ungated."""
    tier_name, family_name = _normalise(tier), model_family(family)
    if not tier_name or not family_name or not isinstance(policy, Mapping):
        return False
    tiers = policy.get("tiers") if isinstance(policy.get("tiers"), Mapping) else policy
    rule = tiers.get(tier_name)
    if rule is None:
        for key, value in tiers.items():
            if _normalise(key) == tier_name:
                rule = value
                break
    if rule is None:
        return False
    if isinstance(rule, (list, tuple, set, frozenset)):
        denied = rule
    elif isinstance(rule, Mapping):
        denied = rule.get("deny", rule.get("denied", rule.get("models", ())))
        allowed = rule.get("allow")
        if allowed is not None:
            return family_name not in {model_family(item) for item in allowed}
    else:
        return False
    return family_name in {model_family(item) for item in denied or ()}


def is_blocked(model_blocks: Any, family: Any, now: float) -> bool:
    """Return whether an account-local family block has an unexpired TTL."""
    if not isinstance(model_blocks, Mapping):
        return False
    family_name = model_family(family)
    raw = model_blocks.get(family_name)
    if raw is None:
        return False
    if isinstance(raw, Mapping):
        until = _number(raw.get("until", raw.get("expires_at")))
    else:
        until = _number(raw)
    return until is None or until > now


def model_quota_spent(model_quota: Any, family: Any, now: float, threshold: float) -> bool:
    """A family window counts as spent at/over threshold or when flagged exhausted.

    A reading whose reset time has passed is stale and never counts as spent.
    """
    family_name = model_family(family)
    if not family_name or not isinstance(model_quota, Mapping):
        return False
    window = model_quota.get(family_name)
    if not isinstance(window, Mapping):
        return False
    reset = _number(window.get("reset_at"))
    if reset is not None and reset <= now:
        return False
    if bool(window.get("exhausted")):
        return True
    used = _number(window.get("used_percent"))
    return used is not None and used >= threshold


def is_drained(candidate: Any, family: Any, now: float) -> bool:
    """Whether an account has nothing left for ``family`` right now.

    Drained means a *known* wall, not a forecast: a live account window (its
    reset still ahead, or unknown) that reads 100%, carries the exhausted flag
    or a ``rejected`` status, or the requested family's own window spent at
    100%. A reading whose reset has passed is stale and never counts -- the
    next response or usage poll replaces it. Below 100% is never drained, no
    matter how close: drain mode exists to spend that last stretch.
    """
    quota = _field(candidate, "quota", {})
    if isinstance(quota, Mapping):
        for raw in quota.values():
            if not isinstance(raw, Mapping):
                continue
            reset = _number(raw.get("reset_at"))
            if reset is not None and reset <= now:
                continue
            used = _number(raw.get("used_percent"))
            if (bool(raw.get("exhausted"))
                    or _normalise(raw.get("status")) == "rejected"
                    or (used is not None and used >= 100.0)):
                return True
    family_name = model_family(family) if family else ""
    if family_name and model_quota_spent(
            _field(candidate, "model_quota"), family_name, now, 100.0):
        return True
    return False


def learnable_refusal(error_type: Any, error_code: Any, learn_codes: Any) -> bool:
    """Only exact allowlist entries are learnable; HTTP status alone never is."""
    if not learn_codes:
        return False
    error_type, error_code = str(error_type or ""), str(error_code or "")
    for item in learn_codes:
        if isinstance(item, Mapping):
            if error_type == str(item.get("type", "")) and error_code == str(item.get("code", "")):
                return True
        elif isinstance(item, (tuple, list)) and len(item) == 2:
            if (error_type, error_code) == (str(item[0]), str(item[1])):
                return True
        elif error_code == str(item):
            return True
    return False


def _candidate_tier(candidate: Any) -> str:
    explicit = _field(candidate, "effective_tier")
    if explicit:
        return _normalise(explicit)
    return resolve_tier(
        _field(candidate, "tier_manual", _field(candidate, "tier", "")),
        _field(candidate, "tier_detected", ""),
    )


def rank_key(cand: Any, now: float, table: Any) -> tuple:
    """Return the tier/drain ordering key.

    Missing slack sorts after every finite slack in its bucket. Missing blocking
    usage also sorts last (known high usage is preferred, concentrating drain).
    Unknown tiers have rank 99.  Urgency uses the table's optional ``urgent_s``
    override, otherwise 45 minutes.
    """
    view = window_view(_field(cand, "quota", {}), now)
    urgent_s = URGENT_S
    if isinstance(table, Mapping):
        urgent_s = _number(table.get("urgent_s", table.get("URGENT_S"))) or URGENT_S
    urgent = view.salvage_slack is not None and view.salvage_slack <= urgent_s
    slack_key = view.salvage_slack if view.salvage_slack is not None else math.inf
    used_key = -view.blocking_used if view.blocking_used is not None else math.inf
    rank = tier_rank(_candidate_tier(cand), table)
    ordinal = int(_field(cand, "ordinal", 0) or 0)
    try:
        priority = int(_field(cand, "priority", 0) or 0)
    except (TypeError, ValueError):
        priority = 0
    if urgent:
        return (0, slack_key, rank, used_key, ordinal)
    # Outside the urgent bucket the order is "whose weekly allowance expires
    # first". The plain salvage slack is the soonest live window, which is the
    # five-hour one on every busy account, so it ranked accounts by session
    # resets and spent a week-away account before one resetting tomorrow
    # (2026-10-19: ssw211112, reset in 4.8 days, burned to 72% while ssw211114
    # sat at 4% left a day from reset).
    weekly_slack = _weekly_slack(_field(cand, "quota", {}), now)
    if weekly_slack is not None:
        slack_key = weekly_slack
    # Preference sits under the tier so it cannot undo "spend the cheap account
    # first", and above salvage so it is not silently lost to a slack difference
    # that same-tier accounts almost always have. Urgent salvage still wins
    # outright: it is a separate bucket on the tuple's first element.
    return (1, rank, priority, slack_key, used_key, ordinal)


def _weekly_slack(quota: Any, now: float) -> Optional[float]:
    """Seconds until a live, not-yet-full weekly window resets, else None."""
    raw = quota.get("weekly") if isinstance(quota, Mapping) else None
    if not isinstance(raw, Mapping):
        return None
    used = _number(raw.get("used_percent"))
    reset = _number(raw.get("reset_at"))
    if used is None or used >= 100.0 or reset is None or reset <= now:
        return None
    return reset - now


def selection_order(candidates: Iterable[Any], now: float, table: Any,
                    *, pin: Any = None, drain: bool = False,
                    hard: float = PolicyConfig.hard) -> dict:
    """Return {account_id: 1-based position} in the order routing would take.

    This is the display counterpart of ``choose``/``decide``: a preference or a
    pin that the ranking silently overrules is otherwise invisible, and the only
    way to tell whether a setting is doing anything is to watch which account
    burns. Model-scoped gates are deliberately not applied -- the caller has no
    request in hand, so this is the order for a model every account can serve,
    and a model gate can still push routing off the first entry.
    """
    eligible = [item for item in candidates if _base_eligible(item)]
    pinned_id = _pin(pin, now)
    regular_live = any(not _field(item, 'last_resort', False) and not is_drained(item, '', now)
                       for item in eligible)

    def display_key(item):
        empty = is_drained(item, "", now)
        if pinned_id:
            # Pin failover uses plain ranking, excluding the pin itself even
            # when every account is empty. A usable pin always comes first.
            pinned = _account_id(item) == pinned_id
            defer = pinned if empty else not pinned
        else:
            # A new binding prefers a target it can stay on; drain mode
            # instead spends any remaining allowance down to the wall.
            defer = not drain and not _has_headroom(item, "", now, hard)
        reserve = _field(item, 'last_resort', False) and _account_id(item) != pinned_id
        # With every account drained we still try the ordinary accounts first.
        return reserve and (regular_live or empty), empty, defer, rank_key(item, now, table)

    eligible.sort(key=display_key)
    return {_account_id(item): index + 1 for index, item in enumerate(eligible)}


def choose(candidates: Iterable[Any], now: float, table: Any) -> Optional[Any]:
    items = tuple(candidates)
    return min(items, key=lambda candidate: rank_key(candidate, now, table)) if items else None


def _account_id(candidate: Any) -> str:
    return str(_field(candidate, "account_id", _field(candidate, "key", "")) or "")


def _base_eligible(candidate: Any) -> bool:
    return bool(_field(candidate, "eligible", True))


def _model_eligible(candidate: Any, model: Any, now: float, cfg: PolicyConfig) -> bool:
    if not model:
        return True
    family = model_family(model)
    return not (
        is_model_denied(_candidate_tier(candidate), family, cfg.model_policy)
        or is_blocked(_field(candidate, "model_blocks"), family, now)
    )


def _eligible(candidate: Any, model: Any, now: float, cfg: PolicyConfig) -> bool:
    return _base_eligible(candidate) and _model_eligible(candidate, model, now, cfg)


def _active(candidates: Iterable[Any], account_id: str) -> Optional[Any]:
    return next((candidate for candidate in candidates if _account_id(candidate) == account_id), None)


def _pin(pin: Any, now: float) -> Optional[str]:
    if pin is None:
        return None
    account_id = str(_field(pin, "account_id", "") or "")
    until = _number(_field(pin, "until"))
    return account_id if account_id and (until is None or until > now) else None


def _has_headroom(candidate: Any, family: str, now: float, hard: float) -> bool:
    """Whether a session moved onto ``candidate`` would stay there.

    The same tests that force a session off its account (hard_quota on the
    worst live window, model_quota on the requested family) applied to a
    target: an account that fails either would move the session on again at
    its next request, rewriting the prompt cache twice for nothing.
    """
    if family and model_quota_spent(_field(candidate, "model_quota"), family, now, hard):
        return False
    used = window_view(_field(candidate, "quota", {}), now).blocking_used
    return used is None or used < hard


def _prefer_holdable(items: tuple, holds) -> tuple:
    """The items that can hold the session, or all of them when none can."""
    return tuple(item for item in items if holds(item)) or items


def _with_allowance(eligible: tuple, family: str, now: float) -> tuple:
    # A known wall loses even to an account past HARD. Only when every
    # eligible account is empty do we let the upstream refusal decide.
    available = tuple(item for item in eligible if not is_drained(item, family, now)) or eligible
    # Apply this before urgent salvage, tier and soft headroom preferences.
    # Removing the reserve from the working set also moves an existing binding
    # off it on the next turn when a regular account becomes available again.
    return tuple(item for item in available if not _field(item, 'last_resort', False)) or available


def _held(binding: Binding, reason: str = "threshold") -> Decision:
    return Decision("hold", binding.account_id or None, reason, binding)


def _swapped(binding: Binding, account_id: str, now: float, reason: str) -> Decision:
    updated = Binding(account_id=account_id, last_swap_at=now)
    return Decision("swap", account_id, reason, updated)


def _failure_reason(active: Any, model: Any, now: float, cfg: PolicyConfig) -> str:
    if active is not None and _base_eligible(active) and not _model_eligible(active, model, now, cfg):
        return "model_gate"
    reason = str(_field(active, "ineligible_reason", "reauth") or "reauth") if active is not None else "reauth"
    return reason if reason in ("hard_quota", "model_gate", "reauth") else "reauth"


def decide(
    binding: Any,
    candidates: Iterable[Any],
    now: float,
    cfg: Any,
    *,
    prompt_tokens: Optional[int] = None,
    model: Any = None,
    pin: Any = None,
    cache_cold: Optional[bool] = None,
) -> Decision:
    """Advance one session binding by one top-level request.

    ``cache_cold`` says whether this request rewrites the session's prompt
    cache whatever account serves it (first request, idle past the cache TTL,
    compaction, a cheap prompt). Moves that exist to spend accounts in the
    owner's order - a pin restore, a tier or threshold move - wait for such a
    moment; moves off a failed account never wait. ``None`` means the caller
    did not measure and keeps the pre-2026-09-13 behaviour (move at once).
    """
    binding, cfg = _binding(binding), _config(cfg)
    candidates = tuple(candidates)
    table = cfg.tier_table if isinstance(cfg.tier_table, Mapping) else {}
    eligible = tuple(candidate for candidate in candidates if _eligible(candidate, model, now, cfg))
    family = model_family(model) if model else ""

    drain = bool(cfg.drain)

    def _spent(item):
        # Drain mode spends the family window to the wall; below it the HARD
        # threshold treats a nearly-spent family as already gone.
        return (not drain) and bool(family) and model_quota_spent(
            _field(item, "model_quota"), family, now, cfg.hard)

    def _holds(item):
        return drain or _has_headroom(item, family, now, cfg.hard)

    # Apply the soft family preference *after* removing known walls, so a
    # nearly-spent family still wins over a completely empty account.
    available = _with_allowance(eligible, family, now)
    fresh = tuple(item for item in available if not _spent(item)) or available
    active = _active(candidates, binding.account_id)
    active_ok = active is not None and active in available
    pinned_id = _pin(pin, now)

    # Pins are preferences among eligible accounts, not an escape from a
    # pool-wide model refusal. Callers rely on this reason to reject the model.
    if (not eligible and model
            and any(_base_eligible(candidate) for candidate in candidates)):
        return _held(binding, "model_gate")

    if pinned_id:
        pinned = _active(candidates, pinned_id)
        # A pin never restores onto an account known to be empty for this
        # family (owner 2026-09-06 -- the pin IS the "drain this account first"
        # control): that only buys a 429 round trip, a swap back, and (measured
        # 2026-09-05) a mis-attributed cooldown when the refusal lands on a
        # window boundary. It comes home the moment the window refills.
        pinned_ok = (pinned is not None and pinned in eligible
                     and not is_drained(pinned, family, now))
        if pinned_ok:
            if binding.account_id != pinned_id:
                # Coming home rewrites this session's prompt cache on the pinned
                # account. Measured 2026-09-13: pin_restore and pin_failover were
                # 346 of 459 swaps in a day and 40% of all Claude cache writes,
                # mostly legion sessions yanked mid-work each time the pinned
                # account flipped between refused and refilled. A warm session
                # on a healthy account stays until a cold moment; its own
                # account failing (active_ok False) still moves it at once.
                # Cache first (owner 2026-10-19): this wait is unbounded, so a
                # session must not be pushed off the pin by a blip in the
                # first place -- see the transient handling in claude_pool.
                if cache_cold is False and active_ok:
                    return _held(replace(binding, armed_at=None, deadline=None, armed_reason=""),
                                 "pin_deferred")
                return _swapped(binding, pinned_id, now, "pin_restore")
            return _held(replace(binding, armed_at=None, deadline=None, armed_reason=""), "pin_restore")
        if binding.account_id == pinned_id or not active_ok:
            target = choose((item for item in fresh if _account_id(item) != pinned_id), now, table)
            if target is None:
                target = choose((item for item in available if _account_id(item) != pinned_id), now, table)
            if target is not None:
                return _swapped(binding, _account_id(target), now, "pin_failover")
            if not binding.account_id and pinned in eligible:
                # Every other account is refused right now: an empty reading can
                # be stale, a refusal is not. This is also what the rank shows.
                return _swapped(binding, pinned_id, now, "pin_failover")
        return _held(replace(binding, armed_at=None, deadline=None, armed_reason=""), "pin_failover")

    if not active_ok:
        # A move off a dead (or absent) binding is forced too: prefer an
        # account the session can stay on over one hard_quota would move it
        # off again on the next request.
        target = choose(_prefer_holdable(fresh, _holds), now, table)
        if active in eligible:  # Only a known wall removed it from available.
            failure_reason = "model_quota" if _spent(active) else "hard_quota"
        else:
            failure_reason = _failure_reason(active, model, now, cfg)
        if target is None:
            return _held(binding, failure_reason)
        return _swapped(binding, _account_id(target), now, failure_reason)

    # Under drain only a known wall with a non-empty alternative forces a
    # move (handled above). A zero SOFT threshold also disables pre-emption.
    if drain or cfg.soft == 0:
        return _held(replace(binding, armed_at=None, deadline=None, armed_reason=""), "threshold")

    active_view = window_view(_field(active, "quota", {}), now)
    alternatives = tuple(item for item in fresh if _account_id(item) != binding.account_id)

    # A spent family window means this request's family is about to be refused
    # upstream even though the account's plain windows look healthy, so the
    # re-cache cost of moving now is cheaper than a guaranteed rejection loop.
    if family and _spent(active):
        best_fresh = choose(
            _prefer_holdable(tuple(item for item in alternatives if not _spent(item)), _holds),
            now, table)
        if best_fresh is not None:
            return _swapped(binding, _account_id(best_fresh), now, "model_quota")

    if active_view.blocking_used is not None and active_view.blocking_used >= cfg.hard:
        # Only an account that can hold the session is worth a full prompt-cache
        # rewrite. With every other account past HARD too, the next request
        # would move it straight back, on every turn (reproduced 2026-12-22:
        # 97%/96% -> b,a,b,a). Spend what is left here; a real wall moves it.
        holdable = choose(tuple(item for item in alternatives if _holds(item)), now, table)
        if holdable is None and is_drained(active, family, now):
            # Everything is empty: the ranking still picks where to be refused.
            holdable = choose(alternatives, now, table) or choose(
                tuple(item for item in available if _account_id(item) != binding.account_id),
                now, table)
        if holdable is not None:
            return _swapped(binding, _account_id(holdable), now, "hard_quota")
        return _held(binding, "hard_quota")

    # A voluntary move (urgent salvage, tier displacement, SOFT) may only land
    # on an account that can hold the session: the same headroom tests as the
    # two forced rules above. An urgent window at 97% looks like the best
    # salvage target, but the next request on it trips hard_quota and sends
    # the session straight back -- two full prompt-cache rewrites for nothing
    # (measured 2026-09-30: 8 deadline moves onto 97-99% targets, each undone
    # by hard_quota within ~2 minutes). With no holdable alternative the
    # session stays put.
    alternatives = tuple(item for item in alternatives if _holds(item))
    target = choose(
        tuple(item for item in fresh
              if _account_id(item) == binding.account_id or _holds(item)),
        now, table)

    # Never move upward merely because the current account crossed SOFT.
    if target is None or _account_id(target) == binding.account_id:
        return _held(replace(binding, armed_at=None, deadline=None, armed_reason=""), "threshold")

    urgent_items = [
        item for item in alternatives
        if (lambda view: view.salvage_slack is not None and view.salvage_slack <= cfg.urgent_s)(
            window_view(_field(item, "quota", {}), now))
    ]
    lower_tier = any(
        tier_rank(_candidate_tier(item), table)
        < tier_rank(_candidate_tier(active), table)
        for item in alternatives
    )
    soft = active_view.blocking_used is not None and active_view.blocking_used >= cfg.soft

    armed_at = binding.armed_at
    deadline = binding.deadline
    arm_reason = binding.armed_reason
    if armed_at is None:
        if urgent_items:
            arm_reason = "urgent_drain"
        elif lower_tier:
            arm_reason = "tier_displace"
        elif soft:
            arm_reason = "threshold"
        else:
            return _held(binding, "threshold")
        armed_at = now
        arm_wait = cfg.urgent_arm_wait if urgent_items else cfg.max_arm_wait
        deadline = armed_at + arm_wait
        if urgent_items:
            urgent_reset = min(
                now + window_view(_field(item, "quota", {}), now).salvage_slack
                for item in urgent_items
            )
            deadline = min(deadline, urgent_reset - cfg.drain_lead)

    if deadline is None:
        deadline = armed_at + cfg.max_arm_wait
    armed = replace(binding, armed_at=armed_at, deadline=deadline, armed_reason=arm_reason)

    if now >= deadline:
        return _swapped(armed, _account_id(target), now, "deadline")

    # A cold moment is the cheap-prompt escape in another form: the re-cache
    # this move would cost is being paid anyway, so the armed move goes now.
    # When the caller measured coldness, that verdict alone decides: a small
    # request is often one thread (a subagent's first turn, a probe) of a
    # session whose main thread is warm, and moving the binding on it rewrites
    # that thread's cache on its next turn (2026-10-03). Unmeasured callers
    # keep the prompt-size escape.
    if cache_cold is None:
        cheap = prompt_tokens is not None and prompt_tokens <= cfg.cheap_prompt_tokens
    else:
        cheap = cache_cold is True
    dwell_ok = binding.last_swap_at is None or now - binding.last_swap_at >= cfg.min_dwell
    if cheap and dwell_ok:
        return _swapped(armed, _account_id(target), now, arm_reason or "threshold")
    return Decision("arm", binding.account_id, arm_reason or "threshold", armed)


def next_candidate(
    binding: Any,
    candidates: Iterable[Any],
    exclude: Iterable[str],
    now: float,
    cfg: Any,
    *,
    model: Any = None,
    pin: Any = None,
) -> Decision:
    """Choose a retry candidate; exclusions outrank pins and restoration is forbidden."""
    binding, cfg = _binding(binding), _config(cfg)
    excluded = {str(item) for item in (exclude or ())}
    candidates = tuple(candidates)
    table = cfg.tier_table if isinstance(cfg.tier_table, Mapping) else {}
    eligible = tuple(
        candidate for candidate in candidates
        if _account_id(candidate) not in excluded and _eligible(candidate, model, now, cfg)
    )
    family = model_family(model) if model else ""

    drain = bool(cfg.drain)

    def _spent(item):
        return (not drain) and bool(family) and model_quota_spent(
            _field(item, "model_quota"), family, now, cfg.hard)

    available = _with_allowance(eligible, family, now)
    fresh = tuple(item for item in available if not _spent(item)) or available
    pinned_id = _pin(pin, now)
    # In the all-empty fallback an empty pin has no special priority.
    # A deliberately pinned reserve still wins while eligible and unspent.
    pinned = _active(eligible, pinned_id) if pinned_id else None
    if pinned is not None and is_drained(pinned, family, now):
        pinned = None
    if not pinned_id and not drain:
        # A retry is a forced move: land where the session can stay if any
        # account can hold it. Pin failover keeps its own ordering.
        fresh = _prefer_holdable(
            fresh, lambda item: _has_headroom(item, family, now, cfg.hard))
    target = pinned or choose(fresh, now, table)
    if target is None:
        return _held(binding, "pin_failover" if pinned_id else "reauth")
    reason = "pin_failover" if pinned_id and _account_id(target) != pinned_id else "reauth"
    # Even when the retry happens to choose the desired pin, this path never emits pin_restore.
    return _swapped(binding, _account_id(target), now, reason)


__all__ = [
    "UNKNOWN_TIER_RANK", "URGENT_S", "WindowView", "Candidate", "Binding", "Pin",
    "PolicyConfig", "Decision", "NoEligibleAccountError", "window_view", "tier_rank", "resolve_tier",
    "tier_conflict", "model_family", "is_model_denied", "is_blocked",
    "model_quota_spent", "is_drained",
    "learnable_refusal", "rank_key", "choose", "selection_order", "decide",
    "next_candidate",
]
