#!/usr/bin/env python3
"""codex-bridge backend: OpenCode account pool STATE (mutable scheduling).

This module owns everything mutable about scheduling N OpenCode console
accounts. The credential store (``opencode_auth.OpenCodeAccountStore``) owns
identity and key material and nothing else. The split is the whole point --
see the interface contract ``notes/oc-pool-contract.md`` §9.1:

  credential store  ``opencode-accounts/<id>.json``
      key material · ``account_id`` · ``ordinal`` · ``label`` ·
      ``credential_generation``
  pool state        ``opencode-pool.json`` (this module)
      ``priority`` · pin · cooldown (expiry · reason · streak) ·
      ``needs_replacement`` · ``failure_generation`` · affinity

A live value that exists on both sides means the truth is two values, and the
dashboard shows whichever one it happened to read. So the account record's
``priority`` is demoted to an add-time seed (``list_accounts()`` therefore
reports it as ``priority_seed``): the pool picks it up the first time an account
appears here, and after that this file is the only truth.

Validation lives at ONE boundary
-------------------------------
The state file is parsed, validated and normalised in ``_read_state`` and
nowhere else; every read and every mutator enters through it, and downstream
code may assume the values it gets back are already sane. A file that cannot be
used is moved aside (``opencode-pool.json.corrupt-<timestamp>``), never deleted
and never overwritten in place.

The credential store next door keeps the opposite style -- per-field defensive
coercion, no quarantine -- and that is deliberate. The split is
**recoverability**, not taste: pool state is reconstructible (cooldowns, a pin,
priorities: no key material, no quota), so setting it aside and starting clean
costs a few cooldowns and every account stays eligible. Key material is not
reconstructible, and throwing it away is terminal. Anyone tempted to unify the
two modules for consistency is unifying across that line.

Quota observations and scheduling
--------------------------------
The existing usage poll exposes read-only, in-memory observations from /usage.
Only successful parsed readings, no older than twice its poll interval and
bound to the current ``credential_generation`` and full-key fingerprint, inform
eligibility. Known exhaustion waits until all exhausted windows' observed resets
(without the 300/3600-second fallback bounds, but within 32 days of observation).
A newer non-exhausted reading releases only an observation-owned cooldown to a
single recovery probe, not a request-path cooldown. A passed reset permits one exclusive recovery
request, never ordinary traffic until that request succeeds. Missing resets,
stale/failed readings and generation mismatches leave request-path state alone;
only request-path auth evidence can retire an account. No new HTTP calls.

What is deliberately NOT here
-----------------------------
* No ``quota`` key in pool state. Measurements stay in the usage cache, not on
  disk; the pool persists only scheduling state and recovery acknowledgement.
* No ``drain`` key (contract §5.2). Draining an account to the floor is an
  API-only mode; the pool has pin plus priority and that is the whole surface.
* None of ``pool_policy.decide()``'s quota machinery -- arm/deadline, the soft
  threshold, salvage. Usage observations only gate exhausted windows and their
  reset recovery; they do not add a soft-threshold or drain policy.
* No second guard on the recovery attempt. An expired cooldown is offered
  ahead of the pin and the affinity shortcut, guarded by the single recovery
  reservation and by nothing else -- see ``_reserve_recovery``. Rank and
  preference have each been tried as a second device, and each time the two
  multiplied into an attempt that never happened.
"""
import enum
import json
import math
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from bridge_settings import settings_lock

from .opencode_auth import (OpenCodeAccountStore, OpencodeAuthError,
                            _atomic_write_json, _harden_path, auth_headers)
# The bridge's one boolean-env reader, taken from where the siblings take it
# (``claude_pool`` imports the same name from here) rather than re-spelled. The
# convention is the set of OFF words, not the call: a local copy answers "no" as
# ON the day someone extends that set, and the switch below is a rollback route
# that has to read the same as the switch next to it.
from .codex_pool import _env_bool

# Type tag: refuse to consume a state file written by anything else, the same
# barrier the credential stores use.
STATE_TYPE = "opencode-pool-state-v1"
STATE_VERSION = 1

# -- selector constants (contract §5.3; TA-owned, no rev needed to retune) ----
#
# ``retry_after_s`` arrives already refined at the HTTP boundary (contract §3)
# and DELIBERATELY unclamped: the account cooldown and the caller's transient
# sleep are two different axes over the same number, and a single shared ceiling
# would tie a 40-minute account cooldown to how long one retry is allowed to
# block. The two ceilings below are what keeps them apart.
ACCOUNT_COOLDOWN_DEFAULT_S = 300     # when the upstream gave no usable hint
ACCOUNT_COOLDOWN_MAX_S = 3600        # ceiling for the cooldown axis
MAX_OBSERVED_RESET_S = 32 * 24 * 60 * 60  # bounded monthly reset horizon
TRANSIENT_SLEEP_MAX_S = 30           # ceiling for the retry-the-same-account axis
# A 401 within this many seconds of a key swap is a key the provider has not
# propagated yet, not a revoked one: measured 2026-11-05 21:13, a freshly issued
# Hive key answered 401 1.4 s after the swap and 200 minutes later, and the
# permanent retirement took the whole one-key DeepSeek lane down. Inside the
# window the account cools briefly instead of being retired.
KEY_SWAP_AUTH_GRACE_S = 120
KEY_SWAP_AUTH_COOLDOWN_S = 60
# How long one request may hold the single recovery attempt before the pool
# assumes that request is gone (contract §5.2). It bounds the damage of a
# session that dies holding the right -- not how long a probe may take.
RECOVERY_LEASE_S = 120

# -- priority bounds ---------------------------------------------------------
#
# The write path's half of the read path's totality. ``json.dump`` refuses an
# integer literal past ``sys.set_int_max_str_digits``' 4300-digit default, so a
# priority large enough raised a ``ValueError`` out of the serializer -- a layer
# the caller never called -- and lost the mutation on the way. Validating the
# read path could not reach it: the value never came from a file.
#
# The range is orders of magnitude wider than any real ordering (the pool is a
# handful of accounts) and every value inside it renders, which is the whole
# requirement. Clamping rather than refusing is deliberate: an absurd number is
# still an *order* -- "put this one last" -- and the clamped value is what the
# mutator reports back, so the caller never holds a number the file does not.
PRIORITY_MIN = -10 ** 6
PRIORITY_MAX = 10 ** 6

# -- session affinity bounds -------------------------------------------------
#
# Affinity is per SESSION, so the map gains an entry per conversation and would
# otherwise grow without end in a file every request reads. The sibling pools
# (``claude_pool``, ``codex_pool``) bound theirs with the same three numbers and
# these match: a TTL on last use, a hard cap on entries, and eviction of the
# least recently seen. A lost entry costs one fallback to (priority, ordinal) --
# never an error -- which is why the cap is enforced rather than merely advised.
AFFINITY_TTL_S = 6 * 60 * 60         # an entry unused this long is not a preference
AFFINITY_CAP = 64                    # hard ceiling on remembered sessions
AFFINITY_REFRESH_S = 600             # don't rewrite an unchanged entry sooner


class UnknownAccount(Exception):
    """An account id the credential store does not know.

    Deliberately NOT an ``OpencodeAuthError``: a caller that conflates the two
    reads a scheduling miss (a stale id from a dashboard row, a race with
    ``remove_account``) as an authentication failure, and the auth path's answer
    to that is to mark the account replaced and stop using it.
    """


class ForeignStateFile(Exception):
    """The file at the state path declares that it belongs to another store.

    Reads tolerate it (they answer from defaults); writes must not, because
    ``_atomic_write_json``'s ``os.replace`` destroys whatever is underneath
    without a word. ``OPENCODE_POOL_STATE_FILE`` wins over
    ``CODEX_BRIDGE_HOME``, so a typo is enough to point this module at another
    store's file -- and the tag is versioned, so a later schema bump makes
    today's files foreign to tomorrow's reader.

    A lenient read needs a guarded write: this is the pair of that rule, and the
    same hole the credential store closed in ``add_account``.
    """


class _BrokenStateFile(Exception):
    """Internal: the file at the state path is ours, and the parser could not
    finish it.

    Never reaches a caller -- the one handler in ``_read_state`` sets the file
    aside and starts from empty state. It exists so the parse can report *why*
    in one string without the load path having to re-derive it.
    """

    def __init__(self, reason, source):
        super().__init__(reason)
        self.source = source


class FailureKind(str, enum.Enum):
    """The shared failure vocabulary (contract §2). Classification *logic* is
    the request path's; this *vocabulary* is shared, so it lives here.

    Both halves are required. Mixing in ``str`` fixes ``json.dumps``, ``==`` and
    set membership; it leaves ``str()`` and f-strings yielding
    ``"FailureKind.ACCOUNT_USAGE_LIMIT"``, which is how a usage-limit event
    disappears from the ledger while looking fine. The ``__str__`` override
    closes that. ``enum.StrEnum`` would do both in one line and is 3.11+ only --
    this repo keeps Linux-server parity, so it is not used.
    """
    ACCOUNT_USAGE_LIMIT = "account_usage_limit"
    RATE_LIMITED        = "rate_limited"
    ACCOUNT_AUTH        = "account_auth"
    # This ACCOUNT cannot serve this MODEL; other accounts may. The measured
    # case (2026-09-16) is the region opt-in gate: it is a per-WORKSPACE
    # console toggle, so one key answered 403 RegionError while another key
    # served the same model in the same second. Neither pure account axis
    # (the key is healthy for every other model) nor pure tenant axis (a
    # sibling account may hold the opt-in) — the walk decides which.
    ACCOUNT_MODEL_UNAVAILABLE = "account_model_unavailable"
    TENANT_UNAVAILABLE  = "tenant_unavailable"
    POOL_EXHAUSTED      = "pool_exhausted"

    def __str__(self):
        return self.value


class RequestAction(enum.Enum):
    """What the request path does next (contract §4.1). The *mapping* from a
    failure to one of these belongs to this module -- see
    ``RequestPoolSession.report_failure``."""
    SWITCH_ACCOUNT = "switch_account"
    RETRY_SAME     = "retry_same"
    RETREAT_TENANT = "retreat_tenant"
    FAIL           = "fail"


@dataclass(frozen=True)
class FailureOutcome:
    """``report_failure``'s answer. ``sleep_s`` means something only for
    ``RETRY_SAME`` and is already clamped to ``TRANSIENT_SLEEP_MAX_S``;
    ``retry_at_ts`` means something only for ``FAIL``."""
    action: RequestAction
    sleep_s: float = 0.0
    retry_at_ts: float | None = None


@dataclass(frozen=True)
class PoolAttribution:
    """One event this request produced, attributed to the account that produced
    it (contract §6). A transport shape, not a ledger schema: what gets
    persisted is the consumer's decision, and ``ordinal``/``label`` are mutable
    display attributes that an append-only ledger should join on ``account_id``
    rather than store."""
    account_id: str
    ordinal: int
    label: str
    event: str
    kind: FailureKind | None
    status: int | None
    retry_after_s: float | None
    occurred_at: float
    request_started_at: float
    model: str
    session_id: str


class StaleCredential(Exception):
    """The key this handle was issued against is gone or has been rotated.

    Not an upstream failure and not this account's fault: the caller's answer is
    to call ``acquire()`` again, with no failure recorded anywhere (contract
    §1.2). Counting it as a failure would retire an account for the crime of
    having its key rotated mid-request.
    """


class StoreUnavailable(Exception):
    """The credential store could not be read -- which is NOT the same fact as
    "there are no accounts".

    ``OpenCodeAccountStore.list_accounts()`` swallows an ``OSError`` from the
    directory read and answers ``[]``, so a permission problem or a device error
    is indistinguishable from an empty store at that call. Letting it arrive as
    ``PoolExhausted(reason="no_accounts")`` would tell the operator to go add
    accounts that are already there, and would mark the pool empty for as long
    as the transient lasts. Deliberately NOT a ``PoolExhausted`` subclass: a
    caller that catches exhaustion must not absorb this one as the same event.
    """


class PoolExhausted(Exception):
    """No account can serve this request (contract §5.1).

    ``acquire()`` raises rather than returning ``None`` or "some account": a
    caller that gets a falsy answer writes ``if not handle`` and a caller that
    gets an arbitrary account keeps pushing at a dead key. The failure is
    explicit, and it carries the two facts a user-facing error needs.

    ``retry_at_ts`` is the earliest cooldown expiry, or None when nothing is
    merely cooling (every account retired, or none configured).
    """
    kind = FailureKind.POOL_EXHAUSTED

    def __init__(self, reason, retry_at_ts=None):
        self.reason = str(reason)
        self.retry_at_ts = retry_at_ts
        super().__init__(
            "no OpenCode account is available for this request (%s)" % self.reason)


@dataclass(frozen=True)
class AccountHandle:
    """One account, issued to one request (contract §1). Carries no key
    material: ``fingerprint`` is a display string and ``get()`` is the only way
    to reach the key.

    ``credential_generation`` and ``failure_generation`` are easy to confuse and
    guard different things. The first is the generation of the *key material*,
    and ``get()`` uses it to notice a rotation. The second is the generation of
    the account's *failure history*, and ``report_success`` uses it to refuse to
    let a slow old success erase a newer failure.
    """
    account_id: str
    ordinal: int
    label: str
    fingerprint: str
    credential_generation: int
    failure_generation: int
    request_started_at: float
    recovery_probe: bool
    # The store this handle reads through. Private, and out of both repr and
    # equality: handles compare by the contract's fields, and no debug print of
    # one should drag a credential store into the log line.
    _store: object = field(default=None, repr=False, compare=False)
    # Only the owner of this exact reservation may give it back on retreat.
    _recovery_lease_until: float | None = field(default=None, repr=False, compare=False)

    def get(self):
        """The auth headers for ONE upstream attempt.

        Call it immediately before each attempt and do not cache the result: the
        re-read is what catches a key rotated between attempts, and a cached
        header would keep sending the revoked key until the request ended.

        The read order matters. The key is read first and the generation
        second, so a rotation that lands between the two reads shows up as a
        generation mismatch and raises. Reading them the other way round would
        return the *new* key while believing it is the old one -- the one
        ordering that can hand out a credential the caller never validated.
        """
        store = self._store
        if store is None:
            raise StaleCredential(
                "this OpenCode account handle has no credential store")
        try:
            credentials = store.get(self.account_id)
            generation = store.credential_generation(self.account_id)
        except OpencodeAuthError as exc:
            # Removed, emptied, or otherwise no longer usable. The message is
            # this module's own; the store's is not quoted, because the store's
            # messages are the ones the proxy ships into an error body.
            raise StaleCredential(
                "the credentials for this OpenCode account are gone") from exc
        if generation != self.credential_generation:
            raise StaleCredential(
                "this OpenCode account's key was replaced mid-request")
        return auth_headers(credentials["api_key"])


def _default_log(message):
    """The bridge's own line shape (``proxy.log``), reproduced rather than
    imported: ``proxy`` imports the backends, so importing it back would be a
    cycle. A caller with a real logger passes ``log_fn``."""
    print("[codex-bridge %s] %s" % (time.strftime("%H:%M:%S"), message),
          flush=True)


def state_path():
    """Where the pool state lives. Same resolution shape as
    ``opencode_auth.default_auth_file``: explicit override, then the bridge
    home, then the real home."""
    override = os.environ.get("OPENCODE_POOL_STATE_FILE")
    if override:
        return Path(override)
    home = os.environ.get("CODEX_BRIDGE_HOME")
    base = Path(home) if home else Path.home() / ".codex-bridge"
    return base / "opencode-pool.json"


# -- the switch (contract §7) ------------------------------------------------
#
# The rollback route, and the only thing standing between "the pool is
# installed" and "the pool is the only way to reach the gateway". Contract §7:
# with the pool off, the old single-key path must run exactly as it did --
# ``OpencodeAuth`` still holds its key, ``absorb_legacy_key`` deliberately left
# the legacy file on disk, and the caller's branch is what decides which of the
# two serves. A missing switch is read as "on" by any caller that asks with
# ``getattr``, so the absence of this pair was the pool being unswitchable.
#
# Two conditions, not one. The env var is the operator's decision; the second
# half is the fact on disk, and it is what makes the cutover's first step
# possible -- bring the pool up with zero accounts and the legacy key keeps
# serving, because there is nothing for the pool to select. Without it the
# freshly installed pool would answer "on" and every request would meet
# ``PoolExhausted``.
#
# "Valid" is the credential store's word, not this module's: the store is asked,
# and a file it skips (foreign tag, unreadable, a record whose id disagrees with
# its filename) is not an account. Re-deriving the test here would make two
# definitions of a valid account file, and the one the pool schedules by is the
# store's.

def pool_enabled():
    """Whether the OpenCode pool serves this request, or the legacy key does.

    Default ON, like ``CLAUDE_POOL`` and ``CODEX_BRIDGE_POOL``: the pool is the
    normal path once accounts exist, and the env var is how it is switched back
    off. Reads the DEFAULT store -- the process-wide answer, for a caller that
    has no pool object in hand.
    """
    if not _env_bool("OPENCODE_POOL", True):
        return False
    return bool(OpenCodeAccountStore().configured())


def pool_active():
    """Kept as its own name for the same reason the siblings keep it: callers
    ask "is the pool the live path for this request" and that question deserves
    a stable name even while the answer is the same as ``pool_enabled``'s."""
    return pool_enabled()


@dataclass(frozen=True)
class AccountView:
    """One account's scheduling state (contract §9.3). Never key material, so
    every field here is safe for the dashboard and the ledger."""
    account_id: str
    priority: int
    pinned: bool
    pin_until: float | None
    cooldown_until: float | None
    cooldown_reason: str
    failure_streak: int
    needs_replacement: bool
    failure_generation: int
    last_failure_at: float | None
    recovery_lease_until: float | None
    blocked_models: tuple


# -- the validator's field rules --------------------------------------------
#
# These are applied ONCE, by the load path below, on the way in. Nothing
# downstream repeats them: after ``_read_state`` returns, every value is already
# the type and the range it claims to be.
#
# Every value below arrives from a JSON file another process may have written
# (or an operator may have hand-edited), so nothing is trusted to be the type it
# should be. A bad value falls back to the default instead of raising: a corrupt
# field must not be able to take the whole pool offline.
#
# Non-finite numbers are the case that proves the point, and they are not
# hypothetical: ``json.load`` accepts ``Infinity`` and ``1e999`` without
# complaint, so ``_read_state``'s except clause never sees them. ``int(inf)``
# raises OverflowError -- which is neither TypeError nor ValueError -- so a
# single ``"failure_streak": Infinity`` in one row used to take down every read
# AND every mutator, with nothing in the file the pool could do about it. Both
# helpers below now swallow that, and nothing here can write a non-finite number
# back (see ``_as_ts`` and ``set_pin``).

def _as_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _as_priority(value, default=0):
    """A priority, clamped to a renderable range -- or ``default`` when the
    value cannot be read as a number at all.

    Two answers for two different facts, and the split is the point. A number
    that is merely absurd still expresses an ORDER, so it is clamped and the
    caller is told what was stored. A value that cannot be interpreted expresses
    no order at all, and the honest answer to that is the one already there:
    lower means more preferred, so falling back to 0 is the single reading that
    promotes the account to the FRONT of the queue on a value nobody could read.
    Ambiguity resolves toward less authority, and for this field that means
    never toward 0.

    Applied on both sides of the file for the same reason ``_read_state`` is one
    boundary: a row this process did not write must order by the same number the
    dashboard shows for it.
    """
    number = _as_int(value, None)
    if number is None:
        return default
    return max(PRIORITY_MIN, min(PRIORITY_MAX, number))


def _as_ts(value):
    """A timestamp, or None. ``False``/``""``/junk all read as None.

    A non-finite value reads as None too, which is the safe direction for every
    field that uses it: no cooldown, no lease, no pin expiry -- rather than an
    ``inf`` that never elapses or a ``nan`` whose every comparison is False.
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _as_bool(value):
    """Strictly ``True`` or ``False``. Only a real ``True`` is true.

    ``bool("false")`` is True, and this cast feeds ``needs_replacement`` -- which
    contract §5.2 says only an owner key swap can clear. A hand-edited
    ``"false"`` would therefore retire a healthy account permanently, so the
    tolerant cast is the wrong one here: junk falls back to False like every
    other field's default.
    """
    return value is True


def _as_str(value):
    return value if isinstance(value, str) else ""


def _as_seconds(value):
    """A positive, finite number of seconds, or None for "no information".

    ``retry_after_s`` is refined at the HTTP boundary (contract §3), but it
    crosses a process-owned seam to get here, so it is re-checked rather than
    trusted. Zero, negative, non-finite and non-numeric all read as None, which
    is what the contract already says a ``Retry-After: 0`` means: not "retry
    immediately", but "the upstream told us nothing".
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _as_model_tuple(value):
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(item for item in value if isinstance(item, str))


class OpenCodePool:
    """Mutable scheduling state for the OpenCode account pool.

    Every mutation re-reads and writes under one cross-process transaction.
    Lock order is always instance lock -> sidecar file lock. Read-only paths
    take the instance lock and only acquire the file lock for corrupt-state
    recovery, re-reading before quarantine. No network I/O runs under either
    lock; credential reads are atomic snapshots and acquire no store lock.
    Writes happen immediately -- there is no deferred or passive flush, because
    a pin or a priority the operator just set has to survive the next crash.
    """

    def __init__(self, store=None, path=None, log_fn=None):
        self.store = store if store is not None else OpenCodeAccountStore()
        self.path = Path(path) if path else state_path()
        self.log_fn = log_fn if log_fn is not None else _default_log
        self.lock = threading.Lock()
        self._state_written = False

    @contextmanager
    def _transaction(self):
        # The stable sidecar survives os.replace of the state file. Never nest
        # transactions: _read_state(for_write=True) already has this file lock.
        # ACL subprocesses run outside the shared lock (Windows waits only a
        # bounded time for it); unchanged reads do not re-harden the file.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _harden_path(self.path.parent, directory=True)
        written = False
        try:
            with self.lock:
                self._state_written = False
                try:
                    with settings_lock(self.path.with_name(self.path.name + ".lock")):
                        yield
                finally:
                    written = self._state_written
        finally:
            if written:
                _harden_path(self.path)

    def _log(self, message):
        """Never raises: a logging failure must not be able to take the pool
        offline, and the one caller below is already handling a bad day."""
        try:
            self.log_fn(message)
        except Exception:
            pass

    # -- storage ------------------------------------------------------------

    def _empty(self):
        return {"type": STATE_TYPE, "version": STATE_VERSION,
                "accounts": {}, "pin": None, "affinity": {}}

    # -- the one load path --------------------------------------------------
    #
    # Parse, validate and normalise happen here and nowhere else, and every read
    # and every mutator enters through ``_read_state``. Downstream code may
    # therefore assume its values are already sane -- there is no re-coercion at
    # use sites.
    #
    # That is the whole point of the shape. Three review rounds each found a
    # real defect one edge narrower than the last -- non-finite numbers, then
    # *signed* non-finite numbers, then ``json.load``'s own limits -- because
    # validation used to live at every read site: the fix surface was
    # (fields x read sites), so adversarial input kept finding an undefended
    # pair. One site collapses that to one.
    #
    # Where a value can be read two ways, the reading that grants LESS is the
    # one taken: fewer permanent pins, fewer retired accounts, shorter
    # cooldowns, and no promotion up the queue. A misreading that grants more
    # authority is the one that keeps pushing requests at a dead key.

    def _read_state(self, for_write=False, rows=None, *, _locked=False):
        """The state file, parsed, validated and normalised -- or empty state.

        ``rows`` is ``_store_rows()``, which every caller but ``clear_pin``
        already has in hand; the validator needs it because "this priority
        cannot be read" has to fall back to the store's seed rather than to a
        number (see ``_validate``).

        Three outcomes for a file that is not usable as it stands:

        * **Refused.** It declares another owner. Reads answer from defaults
          (``for_write=False``); a mutation raises ``ForeignStateFile`` rather
          than letting ``os.replace`` delete somebody else's rows. It is never
          moved aside either: taking another store's file is taking it whether
          the verb is "overwrite" or "quarantine".
        * **Quarantined.** It is ours (or nobody's) and unusable -- unparseable,
          or parsed into something that is not a state document. It is moved
          aside with its bytes intact and the pool starts from empty state.
        * **Absent.** Nothing to salvage and nothing wrong; empty state.

        Starting from empty state is an acceptable answer *here* and would not
        be in ``opencode_auth``: everything this file holds is reconstructible
        (contract §9.1 -- no key material, no quota), so the cost is a few
        cooldowns and a pin, and every account stays eligible.
        """
        try:
            data, source = self._parse()
        except FileNotFoundError:
            return self._empty()
        except _BrokenStateFile as broken:
            return self._recover_state(str(broken), broken.source,
                                       for_write, rows, _locked)
        except OSError:
            # The bytes exist but cannot be read at all: a permission, a
            # directory in the path, a device error. Not a corrupt document, and
            # a quarantine would be the same failing syscall -- so leave the
            # file alone and serve from defaults, silently, because a dashboard
            # poll must not turn a chmod into a log flood.
            return self._empty()

        declared = data.get("type") if isinstance(data, dict) else None
        if isinstance(declared, str) and declared and declared != STATE_TYPE:
            if for_write:
                # The path is named so the operator can see what to fix; the
                # file's own contents are not quoted.
                raise ForeignStateFile(
                    "refusing to overwrite %s: that file belongs to another "
                    "store (its own type tag says so)" % self.path)
            return self._empty()
        if declared != STATE_TYPE:
            # Ours or nobody's, and not a state document: a ``null``/list/string
            # document, an empty or half-written file, a tag of the wrong type,
            # no tag at all. Set it aside rather than write over it -- it may be
            # the only record of what the operator pinned.
            return self._recover_state("not a %s document" % STATE_TYPE,
                                       source, for_write, rows, _locked)
        return self._validate(
            data, self._store_rows() if rows is None else rows)

    def _recover_state(self, reason, source, for_write, rows, locked):
        # A read-only snapshot may have lost the race to a repair. Acquire the
        # writer's lock and re-read rather than acting on the stale diagnosis.
        # Mutators already hold the file lock across their entire RMW.
        if for_write or locked:
            self._quarantine(reason, source)
            return self._empty()
        try:
            with settings_lock(self.path.with_name(self.path.name + ".lock")):
                return self._read_state(rows=rows, _locked=True)
        except OSError:
            return self._empty()

    def _parse(self):
        """The file's JSON document, or an exception saying why there is none.

        The except clause is what this method exists for. ``json.load`` raises
        more than ``JSONDecodeError``:

        * a **bare ``ValueError``** for an integer literal over 4300 digits
          (``sys.set_int_max_str_digits``' default). ``JSONDecodeError`` is a
          *subclass* of ``ValueError``, which is exactly why the narrower name
          looked sufficient -- and it let this one escape every read and every
          mutator the module has.
        * ``RecursionError`` for a document nested past the interpreter's
          recursion limit. That one is a ``RuntimeError``, so no amount of
          widening within the ``ValueError`` family would have caught it.
        * ``UnicodeDecodeError`` from the decoding read. It *is* a ``ValueError``
          subclass and so is already covered; it stays named because the reason
          it happens has nothing to do with the reason the bare one does.

        ``FileNotFoundError`` and the rest of the ``OSError`` family are left to
        propagate: those are facts about the file, not about its contents, and
        the caller parts them differently.
        """
        source = self.path.read_bytes()
        try:
            return json.loads(source.decode("utf-8")), source
        except (ValueError, UnicodeDecodeError, RecursionError) as exc:
            raise _BrokenStateFile("%s: %s" % (type(exc).__name__, exc),
                                   source) from exc

    def _validate(self, data, rows):
        """A state document, normalised into the shape the rest of this module
        is allowed to assume: known keys only, every value already coerced.

        Field-level junk is *tolerated*, not fatal: one unreadable number in one
        row falls back to its default and the rest of that row survives. Only a
        document that cannot be read as state at all is quarantined -- a pool
        that discarded every row over a single bad field would hand an operator's
        typo the power to clear the whole schedule.

        ``priority`` is the field where that default cannot be a constant.
        Lower means *more* preferred, so falling to ``0`` is the single reading
        that promotes the damaged account to the **front of the queue** -- ahead
        of where the same account sits with no row at all. An unreadable
        priority carries no information, and the honest value for no information
        is the one a missing row already gets: the store's ``priority_seed``.
        The write path reasons this way already (``set_priority`` keeps the
        previous value rather than promoting), and this is the read agreeing
        with it.
        """
        state = self._empty()
        accounts = data.get("accounts")
        if isinstance(accounts, dict):
            for account_id, raw in accounts.items():
                if isinstance(account_id, str) and isinstance(raw, dict):
                    row = rows.get(account_id)
                    state["accounts"][account_id] = self._entry(
                        raw, self._seed(row) if row is not None else 0)
        state["pin"] = self._pin_record(data.get("pin"))
        affinity = data.get("affinity")
        if isinstance(affinity, dict):
            for session_key, raw in affinity.items():
                if not (isinstance(session_key, str) and isinstance(raw, dict)):
                    continue
                state["affinity"][session_key] = {
                    "account_id": _as_str(raw.get("account_id")),
                    "last_seen": _as_ts(raw.get("last_seen")) or 0.0,
                }
        return state

    def _quarantine(self, reason, source):
        """Move the parsed corrupt bytes aside under the caller's file lock.

        Never ``unlink``, never overwrite in place. The file is the only record
        of the pins and priorities an operator set, and why it broke is usually
        visible only in its bytes -- so the pool's recovery is to stop using it,
        not to destroy it.

        Best effort by design: if the name cannot be claimed or the move itself
        fails, the pool still has to serve, so this logs loudly and returns
        rather than raising. Those are the only paths on which a later write can
        still land on top of the broken file, which is why they are WARN and not
        debug -- and why the success line is only emitted after the move this
        call performed actually returned.
        """
        # Check the SOURCE too, not just the exclusive destination. A delayed
        # reader must never rename a newly repaired file based on old bytes.
        try:
            if self.path.read_bytes() != source:
                return None
        except OSError:
            return None
        target = self._quarantine_path()
        if target is None:
            self._log("WARN opencode pool state %s is unusable (%s) and no "
                      "quarantine name could be claimed beside it"
                      % (self.path, reason))
            return None
        try:
            os.replace(self.path, target)
        except OSError as exc:
            try:
                os.unlink(target)        # the empty name we claimed, nobody else's
            except OSError:
                pass
            self._log("WARN opencode pool state %s is unusable (%s) and could "
                      "not be set aside: %s" % (self.path, reason, exc))
            return None
        self._log("WARN opencode pool state %s is unusable (%s); moved it to "
                  "%s and started from empty pool state"
                  % (self.path, reason, target))
        return target

    def _quarantine_path(self, now=None):
        """**Claim** ``<state file>.corrupt-<timestamp>`` beside the state file
        and return it, or None if no name could be claimed.

        Claim, not choose. ``os.replace`` overwrites by definition, so probing
        with ``exists()`` and then replacing does not make a name exclusive --
        it only narrows a window it cannot close. Two processes quarantining
        within the same clock second (the dashboard polls while the proxy
        writes) both win that probe, and the second ``os.replace`` puts the
        **live state file** on top of the first one's quarantined bytes: the
        original is gone, the live file is gone, a committed ``set_priority`` is
        invisible, and both processes logged "moved it to <path>" with the
        second line false. ``open(path, "x")`` is the exclusive primitive --
        exactly one caller creates the name, every other gets
        ``FileExistsError`` and takes the next one. The empty file it leaves is
        the claim; ``os.replace`` onto it is then ours alone to make.

        Beside the state file on purpose: same directory, same filesystem, so
        the move is atomic and the bytes never travel.
        """
        stamp = time.strftime(
            "%Y%m%dT%H%M%S",
            time.localtime(time.time() if now is None else now))
        for name in self._quarantine_names(stamp):
            candidate = self.path.with_name(name)
            try:
                open(candidate, "x").close()
            except FileExistsError:
                continue                 # somebody else holds it; take the next
            except OSError:
                return None              # the directory itself is unwritable
            return candidate
        return None

    def _quarantine_names(self, stamp):
        """The names to try, in order: the stamp, then a counter, then a random
        token so that a pathological second cannot make the claim loop spin."""
        base = "%s.corrupt-%s" % (self.path.name, stamp)
        yield base
        for suffix in range(1, 1000):
            yield "%s-%d" % (base, suffix)
        yield "%s-%s" % (base, os.urandom(4).hex())

    @staticmethod
    def _entry(raw=None, priority=0):
        """One account's state row: exactly the contract's keys, no others."""
        raw = raw if isinstance(raw, dict) else {}
        return {
            "priority": _as_priority(raw.get("priority"), priority),
            "cooldown_until": _as_ts(raw.get("cooldown_until")),
            "cooldown_reason": _as_str(raw.get("cooldown_reason")),
            "failure_streak": _as_int(raw.get("failure_streak")),
            "failure_generation": _as_int(raw.get("failure_generation")),
            "needs_replacement": _as_bool(raw.get("needs_replacement")),
            "last_failure_at": _as_ts(raw.get("last_failure_at")),
            "recovery_lease_until": _as_ts(raw.get("recovery_lease_until")),
            "recovery_verified_at": _as_ts(raw.get("recovery_verified_at")),
            "usage_reset_observed_at": _as_ts(raw.get("usage_reset_observed_at")),
            # The request-path expiry an observation took over; a later 0% poll
            # may end the observed part early, never this part.
            "request_cooldown_until": _as_ts(raw.get("request_cooldown_until")),
            "blocked_models": list(_as_model_tuple(raw.get("blocked_models"))),
        }

    @staticmethod
    def _pin_record(raw):
        """The stored pin, or None.

        An expiry stamp that cannot be read falls to "expired", never to "never
        expires": the pin is dropped and the pool reads as unpinned. Falling the
        other way manufactures a permanent pool-wide pin out of one unreadable
        number, and the next mutation would persist it as ``"until": null``,
        making the misreading durable. Where a reading is ambiguous, take the one
        that grants less authority.

        The two cases are therefore split by *presence*, not by value: an absent
        or explicitly ``null`` ``until`` is a legitimate pin with no expiry,
        while a present-but-unreadable one (``-inf``, ``nan``, ``true``,
        ``"soon"``) drops the pin.
        """
        if not isinstance(raw, dict):
            return None
        account_id = _as_str(raw.get("account_id"))
        if not account_id:
            return None
        until = None
        if raw.get("until") is not None:
            until = _as_ts(raw.get("until"))
            if until is None:
                return None  # present but unreadable: expired, so no pin
        return {"account_id": account_id, "until": until,
                "set_at": _as_ts(raw.get("set_at")) or 0.0}

    @staticmethod
    def _active_pin(state, now=None):
        """The pin, or None when there is none or it has expired. An expired pin
        is left on disk rather than pruned -- it reads as absent either way, and
        rewriting the file on a read would turn every dashboard poll into a
        write."""
        pin = state.get("pin")
        if not pin:
            return None
        until = pin.get("until")
        if until is not None and until <= (now if now is not None else time.time()):
            return None
        return pin

    def _write_state(self, state):
        _atomic_write_json(self.path, state, prefix=".opencode-pool.", harden=False)
        self._state_written = True

    # -- store facts --------------------------------------------------------

    def _store_rows(self):
        """``{account_id: row}`` for every account the credential store knows.
        The pool's set of accounts is the store's, always: an id that is only in
        the state file is not an account."""
        rows = {}
        for row in self.store.list_accounts():
            account_id = str(row.get("account_id") or "")
            if account_id:
                rows[account_id] = row
        return rows

    @staticmethod
    def _seed(row):
        """The add-time ``priority`` seed. ``priority_seed`` is the current key
        name; the older ``priority`` is accepted so a store that has not been
        updated yet still seeds correctly rather than silently seeding 0.

        Clamped like every other reading of the field: the seed is the default
        every row starts from and the fallback an unreadable one lands on, so a
        seed outside the range would carry an unrenderable number into the state
        file by the back door."""
        if "priority_seed" in row:
            return _as_priority(row.get("priority_seed"))
        return _as_priority(row.get("priority"))

    def _require(self, rows, account_id):
        if not isinstance(account_id, str) or account_id not in rows:
            # The id is never quoted: a caller that slips a column
            # (``set_priority(row["api_key"], 1)``) would otherwise put key
            # material into a message the proxy ships into its error body.
            raise UnknownAccount(
                "unknown OpenCode account (not in the credential store)")
        return rows[account_id]

    def _ensure(self, state, account_id, row):
        """This account's state row, created from the store's seed on first
        appearance."""
        entry = state["accounts"].get(account_id)
        if entry is None:
            entry = self._entry(priority=self._seed(row))
            state["accounts"][account_id] = entry
        # Credential facts outrank persisted pool state, including a pin or a
        # stale handle's affinity. Keep the row visible for owner replacement.
        if row.get("needs_replacement"):
            entry["needs_replacement"] = True
        return entry

    def _view(self, account_id, entry, pin):
        """One dashboard row.

        Every ``entry`` reaching here came out of ``_entry`` -- the validator's
        per-row rule -- whether it was loaded from the file or seeded for an
        account with no row yet, so its values are already the types they claim
        to be. Re-coercing them here was half of the (fields x read sites)
        surface this layer used to carry; the rules now live in one place and
        this reads straight through. Indexing rather than ``.get`` keeps it that
        way: an entry that did not come from the validator fails loudly here
        instead of quietly reading as a default.
        """
        pinned = bool(pin) and pin.get("account_id") == account_id
        return AccountView(
            account_id=account_id,
            priority=entry["priority"],
            pinned=pinned,
            pin_until=pin.get("until") if pinned else None,
            cooldown_until=entry["cooldown_until"],
            cooldown_reason=entry["cooldown_reason"],
            failure_streak=entry["failure_streak"],
            needs_replacement=entry["needs_replacement"],
            failure_generation=entry["failure_generation"],
            last_failure_at=entry["last_failure_at"],
            recovery_lease_until=entry["recovery_lease_until"],
            # The file keeps a list (JSON has no tuple) and the frozen view hands
            # out a tuple: a conversion, not a coercion.
            blocked_models=tuple(entry["blocked_models"]),
        )

    # -- write path (contract §9.2) -----------------------------------------

    def set_priority(self, account_id, priority):
        """Reorder one account. Lower means preferred.

        A value ``int()`` cannot take (``inf``, ``nan``, a string) leaves the
        priority where it was instead of raising out of the mutator: unchanged
        ordering is a safer answer than promoting the account to the front, which
        is where a 0 default would put it.

        A value ``int()`` *can* take but ``json.dump`` cannot render is clamped
        to ``PRIORITY_MIN..PRIORITY_MAX`` rather than refused, and the clamped
        number is what the returned view reports -- so the caller reads back what
        was actually stored. Before the clamp, ``set_priority(id, 10**4301)``
        raised a ``ValueError`` from inside the serializer, a layer this caller
        never called, and the mutation was lost with it.
        """
        with self._transaction():
            rows = self._store_rows()
            row = self._require(rows, account_id)
            # Inside the lock, on purpose; for_write, so a file belonging to
            # another store is refused rather than replaced.
            state = self._read_state(for_write=True, rows=rows)
            entry = self._ensure(state, account_id, row)
            entry["priority"] = _as_priority(priority, entry["priority"])
            self._write_state(state)
            return self._view(account_id, entry, self._active_pin(state))

    def note_key_replaced(self, account_id):
        """Clear the retirement after an owner swaps an account's key.

        Contract §5.2 says ``needs_replacement`` is cleared by an owner key
        swap and by nothing else -- no TTL, no pin, no success on a *different*
        account. This is that one entrance, and until it existed the flag was
        write-only: ``_record_account_failure`` set it and nothing anywhere
        cleared it, so a single 401 retired a key forever and a one-key pool
        answered ``all_need_replacement`` to every later turn. That is not a
        hypothetical -- it took the live DeepSeek lane down on 2026-09-14.

        The swap makes the old failures meaningless, so the cooldown and the
        streak go with the flag: they were recorded against a credential that
        is no longer there. ``failure_generation`` is *bumped*, not reset --
        an in-flight turn holding a handle from before the swap must not be
        able to report a success that clears state belonging to the new key.
        """
        with self._transaction():
            rows = self._store_rows()
            row = self._require(rows, account_id)
            state = self._read_state(for_write=True, rows=rows)
            entry = self._ensure(state, account_id, row)
            entry["needs_replacement"] = False
            entry["failure_streak"] = 0
            entry["cooldown_until"] = None
            entry["cooldown_reason"] = ""
            entry["recovery_lease_until"] = None
            entry["recovery_verified_at"] = None
            entry["usage_reset_observed_at"] = None
            entry["request_cooldown_until"] = None
            entry["failure_generation"] = int(entry.get("failure_generation") or 0) + 1
            self._write_state(state)
            self._log("opencode: account %s has a new key; retirement cleared"
                      % account_id)
            return self._view(account_id, entry, self._active_pin(state))

    @staticmethod
    def _pin_until(now, ttl_s):
        """The ``until`` stamp for a ttl, or None for "no expiry"."""
        if ttl_s is None:
            return None
        try:
            ttl = float(ttl_s)
        except (TypeError, ValueError, OverflowError):
            raise ValueError(
                "ttl_s must be a number of seconds, or None for no expiry")
        if math.isnan(ttl) or ttl == float("-inf"):
            raise ValueError(
                "ttl_s must be a real number of seconds: nan and -inf are not "
                "an expiry the pool can express (use None for no expiry, or a "
                "negative number for one that has already passed)")
        if math.isinf(ttl):
            return None                     # +inf: no expiry, unambiguously
        # A ttl so large that the addition itself overflows is the same request.
        return _as_ts(now + ttl)

    def set_pin(self, account_id, *, ttl_s=None):
        """Pin one account. There is one pin pool-wide, so a new pin replaces
        the old one; ``ttl_s=None`` means no expiry.

        A pin never creates eligibility (contract §9.2): this records the
        operator's preference and touches nothing else -- not the cooldown, not
        ``needs_replacement``, not a single failure field. A pin that cleared a
        cooldown would be a supported way to keep hammering a dead key.

        ``ttl_s`` by case, and the sign matters:

        * ``None`` or ``+inf`` -- no expiry (``until=None``). Neither is
          ambiguous about intent.
        * a finite number -- ``until = now + ttl``. A negative one lands in the
          past and reads as already expired, which is the only way to make an
          expired pin without mocking the clock.
        * ``nan``, ``-inf``, or anything that is not a number -- ``ValueError``.
          That is a caller mistake, not a corrupt file, and reinterpreting it
          quietly is how ``-inf`` ("expired long ago") would turn into a
          permanent pool-wide pin.

        The number itself is never written: ``json.dump`` emits ``Infinity``
        happily, ``json.load`` reads it back happily, and ``int(inf)`` then
        raises out of every read this module has.
        """
        now = time.time()
        until = self._pin_until(now, ttl_s)     # raises before the lock
        with self._transaction():
            rows = self._store_rows()
            row = self._require(rows, account_id)
            state = self._read_state(for_write=True, rows=rows)
            entry = self._ensure(state, account_id, row)
            state["pin"] = {"account_id": account_id, "until": until,
                            "set_at": now}
            self._write_state(state)
            return self._view(account_id, entry, self._active_pin(state, now))

    def clear_pin(self):
        """Forget the pin. Clearing one that is not there is a no-op.

        Still a ``for_write`` read: a mutator aimed at another store's file has
        to say so even when this particular call would have written nothing --
        otherwise the misconfiguration stays invisible until the call that does.
        """
        with self._transaction():
            state = self._read_state(for_write=True)
            if state.get("pin") is None:
                return None
            state["pin"] = None
            self._write_state(state)
        return None

    # -- read path (contract §9.3) ------------------------------------------

    def account_view(self, account_id):
        with self.lock:
            rows = self._store_rows()
            row = self._require(rows, account_id)
            state = self._read_state(rows=rows)
            entry = self._ensure(state, account_id, row)
            return self._view(account_id, entry, self._active_pin(state))

    def account_views(self):
        """Every account the store knows, in ``(priority, ordinal,
        account_id)`` order.

        An account that has no state row yet still appears, with defaults: an
        account that has simply had nothing happen to it must never vanish from
        the dashboard. Reading does not write, so its row is created on the
        first mutation, not here.
        """
        with self.lock:
            rows = self._store_rows()
            state = self._read_state(rows=rows)
            pin = self._active_pin(state)
            views = []
            for account_id, row in rows.items():
                entry = self._ensure(state, account_id, row)
                views.append((_as_int(row.get("ordinal")),
                              self._view(account_id, entry, pin)))
        views.sort(key=lambda pair: (pair[1].priority, pair[0],
                                     pair[1].account_id))
        return [view for _, view in views]

    # -- selection (contract §4 and §5) -------------------------------------

    def pool_enabled(self):
        """The module-level switch, answered against THIS pool's store.

        The same pair as methods, the way ``ClaudePool`` carries it, so one
        decision point can call either shape and get the same answer -- the
        module function for a caller holding nothing, this for a caller holding
        a pool (a dashboard process, a test, anything whose store is not the
        default directory, where the module function would read some other
        directory and answer about accounts this pool cannot select).

        One account is enough, where the Claude sibling insists on more than
        one. Not a different rule read differently: there, account #1 *is* the
        legacy credential, so a pool of one is the single-key path wearing a
        pool's clothes. Here the accounts live in their own directory and the
        legacy key is a separate file that the pool never reads, so one account
        is already a thing the pool alone can serve -- and requiring two would
        route a one-account operator back to a legacy key they may have
        replaced.
        """
        if not _env_bool("OPENCODE_POOL", True):
            return False
        return bool(self._store_rows())

    def pool_active(self):
        return self.pool_enabled()

    def begin_request(self, session_id, model):
        """Open one upstream request's pool session.

        Everything mutable about that request -- the current handle, the
        excluded set, the account-switch budget, the tenant-retreat flag,
        ``substantive_output_started`` -- lives on the returned object and
        nowhere else. The account axis and the tenant axis both read and write
        it, and a caller that keeps a second copy of any of it in its own locals
        is how the two axes start disagreeing about what already happened.
        """
        return RequestPoolSession(self, session_id, model)

    def _store_is_empty(self):
        """Whether "no accounts" is a fact about the pool or about the reader.

        Only ever asked when the store answered ``[]``, because that answer has
        two very different causes and the store cannot tell them apart for us.
        It swallows an ``OSError`` from the directory read, AND, per account
        file, a ``FileNotFoundError``/``JSONDecodeError``/``OSError``/
        ``UnicodeDecodeError`` from the parse (``opencode_auth._read_path``),
        skipping that file. The per-file tolerance is right for the store -- one
        bad file must not take the other accounts offline -- and it is precisely
        what hides the fault from here, which is why proving the *directory*
        opens is not enough.

        So the question is not "does the directory open" but "did it hold
        account files that never became rows". A directory that is absent, or
        that holds no ``*.json`` at all, is the one genuine empty store: an
        account has never been added. Files that are there and did not survive
        the store's read are a fault -- a permission, a file owned by someone
        else, a device errno, a directory sitting at a file's path, a truncated
        write -- and answering "no accounts" to those sends the operator looking
        for accounts that are already on disk.

        ``os.scandir`` rather than ``glob``: ``pathlib``'s globbing swallows
        exactly the errors this method exists to see, so the check would be a
        branch that can never be true.
        """
        directory = getattr(self.store, "directory", None)
        if directory is None:
            return True
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    # The name only. ``entry.is_file()`` stats, and a stat that
                    # raises on the very entry being asked about would put this
                    # method back in the business of swallowing the error it
                    # exists to report.
                    if entry.name.lower().endswith(".json"):
                        return False
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return True

    def _snapshot(self, now):
        """``(rows, entries, pin, affinity)`` -- the store's accounts, each
        one's state row (defaults included), the live pin and the session
        affinity map, taken under the lock in one go."""
        with self.lock:
            rows = self._store_rows()
            state = self._read_state(rows=rows)
            pin = self._active_pin(state, now)
            entries = {}
            for account_id, row in rows.items():
                entries[account_id] = self._ensure(state, account_id, row)
            changed = any(
                not entries[account_id]["needs_replacement"]
                and self._effective_cooldown(account_id, row, entries[account_id], now)
                    != entries[account_id]["cooldown_until"]
                for account_id, row in rows.items())
        if changed:
            # Only a fresh successful observation can write a reset decision.
            # Persist that decision so a subsequent stale/failed poll changes
            # NOTHING, rather than silently reverting to the fallback timer.
            # Recheck under the same cross-process lock as request outcomes.
            try:
                with self._transaction():
                    rows = self._store_rows()
                    state = self._read_state(for_write=True, rows=rows)
                    entries = {}
                    dirty = False
                    for account_id, row in rows.items():
                        entry = self._ensure(state, account_id, row)
                        entries[account_id] = entry
                        if entry["needs_replacement"]:
                            continue
                        observation = self._quota_observation(account_id, row, now)
                        if observation is None:
                            continue
                        cooldown = self._effective_cooldown(
                            account_id, row, entry, now, observation=observation)
                        if cooldown != entry["cooldown_until"]:
                            previous = entry["cooldown_until"]
                            entry["cooldown_until"] = cooldown
                            entry["cooldown_reason"] = str(FailureKind.ACCOUNT_USAGE_LIMIT)
                            failure_at = entry["last_failure_at"]
                            if failure_at is None or observation["observed_at"] >= failure_at:
                                if entry["usage_reset_observed_at"] is None and previous is not None:
                                    entry["request_cooldown_until"] = max(
                                        previous, entry["request_cooldown_until"] or previous)
                                entry["usage_reset_observed_at"] = observation["observed_at"]
                            dirty = True
                    if dirty:
                        self._write_state(state)
                    pin = self._active_pin(state, now)
            except (ForeignStateFile, OSError, ValueError) as exc:
                self._log("WARN could not record an OpenCode quota reset: %s" % exc)
        return rows, entries, pin, state["affinity"]

    def _quota_observation(self, account_id, row, now):
        from .opencode_usage import credential_fingerprint, quota_observation

        generation = _as_int(row.get("credential_generation"), 1)
        try:
            # Generation can repeat on remove/re-add; the display-only last
            # four characters are not a unique credential identity either.
            if self.store.credential_generation(account_id) != generation:
                return None
            fingerprint = credential_fingerprint(self.store.get(account_id)["api_key"])
            if self.store.credential_generation(account_id) != generation:
                return None
        except (OpencodeAuthError, OSError, KeyError):
            return None
        return quota_observation(account_id, generation, fingerprint, now=now)

    def _effective_cooldown(self, account_id, row, entry, now, *, observation=None):
        """Read-only overlay; invalid observations leave persisted state alone.

        All exhausted windows must have resets; the last of them gates recovery.
        Older observations cannot shorten a newer request failure, and a real
        successful recovery acknowledges the observation so it cannot re-arm
        the same probe. No observation can clear retirement or a model block.
        """
        cooldown = entry["cooldown_until"]
        if observation is None:
            observation = self._quota_observation(account_id, row, now)
        if observation is None:
            return cooldown
        observed_at = observation["observed_at"]
        verified_at = entry["recovery_verified_at"]
        if verified_at is not None and observed_at <= verified_at:
            return cooldown
        resets = []
        for window in observation["quota"].values():
            percent = window.get("used_percent")
            if (isinstance(percent, bool) or not isinstance(percent, (int, float))
                    or not math.isfinite(percent) or percent < 100):
                continue
            reset = _as_ts(window.get("reset_at"))
            if reset is None or reset - observed_at > MAX_OBSERVED_RESET_S:
                return cooldown       # missing/implausible reset is not a fact
            resets.append(reset)
        if not resets:
            source_at = entry["usage_reset_observed_at"]
            if (cooldown is not None and source_at is not None
                    and observed_at > source_at):
                # A newer successful reading can report an early reset/upgrade.
                # It releases only an observation-owned cooldown, and only to
                # the same exclusive recovery path as a timed reset.
                released = min(cooldown, observed_at)
                floor = entry["request_cooldown_until"]
                return released if floor is None else max(released, floor)
            return cooldown
        reset = max(resets)
        failure_at = entry["last_failure_at"]
        if failure_at is not None:
            if reset <= failure_at:
                return cooldown       # the request failed AFTER this reset
            if observed_at < failure_at:
                return max(cooldown or reset, reset)
        return reset

    def _select(self, model, excluded, sticky_id, started_at, session_key=None,
                now=None, required_label=None):
        """Pick an account, or raise. THE one selection path.

        First selection and re-selection are the same call on purpose: the
        defect this design is written against came from a first-selection
        shortcut that skipped the eligibility recheck the re-selection did, so
        the very first request of a cooldown could still be handed a cooling
        account. There is no second path to drift from this one.

        Order (contract §6.8):

        1. **filter** -- the credential exists, the account is not
           ``needs_replacement``, it is not cooling, no other request is
           already inside its recovery attempt, the model is not blocked for
           it, and this request has not already used it.
        2. the **recovery ticket**, if an account whose cooldown has expired
           will hand this request its reservation -- ahead of both preferences
           below, because it is one request and nobody else's.
        3. otherwise an eligible **pin** wins.
        4. otherwise this session's **current** account (sticky) -- the handle
           this request already holds, or, for its first selection, the account
           the session's affinity entry remembers.
        5. otherwise ``(priority, ordinal)`` ascending.
        6. otherwise raise.

        Step 3 comes after step 1 and never before it: **a pin never creates
        eligibility.** A pinned account that is cooling or retired is not a
        candidate at all; the pin is a preference among *usable* accounts. The
        other reading turns the pin into a supported way to keep hammering a
        dead key, and it is the one that keeps getting written, because "the
        operator pinned it" reads like an instruction rather than a preference.

        Step 4 is the same rule wearing a different name, and it has to be
        enforced the same way: **affinity never creates eligibility either.** A
        session whose remembered account is cooling, retired, excluded by this
        request or gone from the store falls straight through to step 5. Both
        preferences are matched against the *filtered* candidates and can reach
        nothing else, so neither can reproduce the other's defect.

        An elapsed cooldown is not plain eligibility either: it is a licence
        for ONE request to go and find out, enforced by the reservation
        (``_reserve_recovery``) and by nothing else. That licence is offered
        **before** the pin and before the affinity shortcut, which is step 2's
        whole point.

        Twice now the licence has been guarded by a second device as well, and
        both times the two multiplied into an attempt that never happens.
        First by rank: with the recovered account also ranked behind every
        healthy one, eight concurrent sessions and one healthy account produced
        **zero** attempts -- a two-account pool at half capacity with nothing
        failing to say so. Then by preference: steps 3 and 4 *return*, so a
        probe further down the walk was unreachable whenever a pin or a live
        binding matched -- and with affinity that is most sessions, which
        leaves the attempt to whichever request happens to have no history.
        A right that cannot be exercised is not a safeguard; it is an outage
        nobody is paged for.

        Preempting the preferences is safe because it is one request: every
        other session in that moment finds the lease taken and follows its own
        pin or binding exactly as before. And the request that takes the ticket
        does **not** rewrite its affinity (``RequestPoolSession.acquire``) --
        it is an errand, not a change of address; rewriting it would walk the
        sessions onto the recovering account one at a time, which is the
        stampede wearing a different hat.

        What the expiry does not restore is the preferences themselves: steps 3
        and 4 are matched against plain candidates only, so a pin or a binding
        aimed at an unproven account buys that single verified attempt and
        never a stream of traffic (contract §5.2 -- ordinary eligibility and
        pin consideration come back when the probe *succeeds*).
        """
        now = time.time() if now is None else now
        excluded = frozenset(excluded or ())
        rows, entries, pin, affinity = self._snapshot(now)
        if not rows and not self._store_is_empty():
            raise StoreUnavailable(
                "the OpenCode account store could not be read; this is not the "
                "same as having no accounts, so the pool is not reporting one "
                "as the other")

        if required_label is not None:
            # Apply before pins, affinity and recovery tickets, on every acquire.
            rows = {aid: row for aid, row in rows.items() if row.get('label') == required_label}
        ranked, plain_ids, cooling = [], set(), []
        retired = blocked = 0
        for account_id, row in rows.items():
            entry = entries[account_id]
            if entry["needs_replacement"]:
                retired += 1
                continue
            cooldown = self._effective_cooldown(account_id, row, entry, now)
            if cooldown is not None and cooldown > now:
                cooling.append(cooldown)
                continue
            lease = entry["recovery_lease_until"]
            if cooldown is not None and lease is not None and lease > now:
                # Another request is inside this account's one recovery
                # attempt. Every session but that one treats the account as
                # still unavailable and keeps its alternative -- which is the
                # whole mechanism: eight sessions restoring at the same instant
                # is what a bare expiry produced. Reported as cooling, because
                # the lease is when the account is next worth asking about.
                cooling.append(lease)
                continue
            if model and model in entry["blocked_models"]:
                blocked += 1
                continue
            # The excluded set is applied to EVERY step, not only to step 4.
            # The kinds that switch accounts also mark the account (a cooldown,
            # or needs_replacement), so this is usually redundant -- but that
            # marking is a disk write and disk writes fail, and on the day one
            # does, the excluded set is the only thing standing between a
            # request and the account that just refused it.
            if account_id in excluded:
                continue
            ranked.append(((entry["priority"], _as_int(row.get("ordinal")),
                            account_id), account_id, cooldown is not None))
            if cooldown is None:
                plain_ids.add(account_id)

        ranked.sort()
        chosen = None
        probe = False
        # The ticket first -- ahead of the pin and ahead of the affinity
        # shortcut, not merely ahead of the ranked walk. Both preferences
        # RETURN, so a probe that lives further down the walk is unreachable
        # whenever either one matches, and with affinity that is the common
        # case rather than the rare one: every session with a binding would
        # short-circuit, leaving the attempt to whichever session happens to
        # have no history at all.
        #
        # Putting it in front is safe for exactly the reason the reservation
        # exists: it is ONE request. Every other session in this moment finds
        # the lease taken and follows its own pin or binding as before.
        for _key, account_id, is_probe in ranked:
            if not is_probe:
                continue
            # Claimed under the lock, so of the sessions that arrive at this
            # line together exactly one walks away with it.
            blocked_until = self._reserve_recovery(account_id, now)
            if blocked_until is None:
                chosen, probe = account_id, True
                break
            cooling.append(blocked_until)
        if chosen is None:
            pinned_id = pin.get("account_id") if pin else None
            sticky_id = sticky_id or self._affinity_account(affinity,
                                                            session_key, now)
            # Preferences reach plain candidates only. An account still owing a
            # probe is reachable through the ticket above and through nothing
            # else -- so a pin or a binding pointing at one buys a single
            # verified attempt, never a stream of traffic.
            if pinned_id in plain_ids:
                chosen = pinned_id
            elif sticky_id in plain_ids:
                chosen = sticky_id
            else:
                for _key, account_id, is_probe in ranked:
                    if is_probe:
                        continue     # offered above; the ticket was not ours
                    chosen = account_id
                    break
        if chosen is None:
            raise PoolExhausted(
                self._exhaustion_reason(rows, retired, blocked, cooling),
                min(cooling) if cooling else None)
        return (self._handle(chosen, rows[chosen], entries[chosen], probe,
                             started_at, lease_until=now + RECOVERY_LEASE_S if probe else None),
                len(rows))

    def has_alternative(self, model, excluded, now=None, required_label=None,
                        required_account_id=None):
        """Read-only: could a NEXT selection still hand out an account for
        ``model``, with ``excluded`` already ruled out?

        ``report_failure`` asks this for ``account_model_unavailable`` to
        choose between the two axes: while any other account might answer
        differently, the account axis walks on; once nothing is left, the
        refusal is the tenant's verdict — the same rule the background probe
        walk applies to auth refusals ("it becomes the tenant's verdict only
        if no account is left to answer differently").

        Deliberately NOT ``_select``: no recovery reservation is claimed, no
        affinity is written, and the answer is allowed to be optimistic about
        a recovery lease another request holds — the cost of that optimism is
        one ``acquire()`` that raises ``PoolExhausted``, which is exactly
        where the walk was headed anyway.
        """
        now = time.time() if now is None else now
        excluded = frozenset(excluded or ())
        try:
            rows, entries, _pin, _affinity = self._snapshot(now)
        except (ForeignStateFile, OSError):
            return False
        for account_id in rows:
            if account_id in excluded:
                continue
            if required_label is not None and rows[account_id].get('label') != required_label:
                continue
            if required_account_id is not None and account_id != required_account_id:
                continue
            entry = entries[account_id]
            # A dashboard check must not spend a request's recovery lease.
            if required_account_id is not None and (entry['recovery_lease_until'] or 0) > now:
                continue
            if entry["needs_replacement"]:
                continue
            cooldown = self._effective_cooldown(account_id, rows[account_id], entry, now)
            if cooldown is not None and cooldown > now:
                continue
            if model and model in entry["blocked_models"]:
                continue
            return True
        return False

    # -- the single recovery reservation (contract §5.2) --------------------

    def _reserve_recovery(self, account_id, now):
        """Claim THE recovery attempt on this account.

        Answers ``None`` when the claim is ours -- and only then may the caller
        issue a ``recovery_probe`` handle. Otherwise it answers the timestamp
        the account is next worth asking about, which the caller folds into the
        exhaustion answer so a user-facing error still carries a time.

        A cooldown expiring is not recovery; it is the right to verify
        recovery, and the right is worth having only if it is **exclusive**.
        The measurement this exists for: at the instant one cooldown elapsed,
        eight sessions all restored onto that account at once. A doubling TTL
        does not fix that -- it delays the next stampede and makes it no
        smaller.

        The re-read inside the lock is the claim itself, and it is why the
        snapshot the selector took cannot be trusted here: between that
        snapshot and this line another request may have taken the attempt, the
        account may have been re-armed by a failure, or a success may have
        cleared it outright. All three answer "not yours" -- for the cleared
        case, the loss is one selection that falls through to another account,
        which the next request corrects.

        A write that does not land answers "not yours" as well. The lease only
        means anything once it is on disk where the other processes read it,
        so a failed write must not be reported as a successful claim: better a
        request that goes elsewhere than two requests each believing they are
        the only one.
        """
        try:
            with self._transaction():
                rows = self._store_rows()
                row = rows.get(account_id)
                # Removed, retired or already recovered between the snapshot
                # and this line: not ours to take, and not on a timer either.
                # ``now`` says "no wait to report" -- the next selection's
                # filter sees the real reason and names it.
                if row is None:
                    return now
                state = self._read_state(for_write=True, rows=rows)
                entry = self._ensure(state, account_id, row)
                if entry["needs_replacement"]:
                    return now
                cooldown = self._effective_cooldown(account_id, row, entry, now)
                if cooldown is None:
                    return now
                if cooldown > now:
                    return cooldown          # re-armed under us
                # Materialize only the recovery ticket, not quota readings.
                # If the observation expires during the request, other callers
                # still see the lease, even for a previously healthy account.
                entry["cooldown_until"] = cooldown
                entry["cooldown_reason"] = str(FailureKind.ACCOUNT_USAGE_LIMIT)
                lease = entry["recovery_lease_until"]
                if lease is not None and lease > now:
                    return lease             # somebody else holds the right
                entry["recovery_lease_until"] = now + RECOVERY_LEASE_S
                self._write_state(state)
        except (ForeignStateFile, OSError) as exc:
            self._log("WARN could not reserve the OpenCode recovery "
                      "attempt, so it was not taken: %s" % exc)
            return now + RECOVERY_LEASE_S
        return None

    def _release_recovery(self, handle):
        """A model change is neither proof of recovery nor an account fault."""
        if handle._recovery_lease_until is None:
            return
        try:
            with self._transaction():
                rows = self._store_rows()
                row = rows.get(handle.account_id)
                if row is None or _as_int(row.get('credential_generation'), 1) != handle.credential_generation:
                    return
                state = self._read_state(for_write=True, rows=rows)
                entry = state['accounts'].get(handle.account_id)
                if (entry is not None and entry['failure_generation'] == handle.failure_generation
                        and entry['recovery_lease_until'] == handle._recovery_lease_until):
                    entry['recovery_lease_until'] = None
                    self._write_state(state)
        except (ForeignStateFile, OSError) as exc:
            self._log('WARN could not release the OpenCode recovery attempt: %s' % exc)

    # -- session affinity ---------------------------------------------------

    @staticmethod
    def _affinity_account(affinity, session_key, now):
        """The account this session used last, or None.

        None for an unknown session, for an entry past the TTL, and -- the case
        that matters -- for an empty session key. Every request that arrives
        without a conversation id would otherwise share one entry and pull each
        other onto a single account, which is the opposite of what affinity is
        for.

        The TTL is checked on the way OUT as well as enforced on the way in: an
        entry only gets evicted when something writes, so a map that has gone
        quiet still holds stale rows, and honouring one would bind a session to
        an account it last used days ago.
        """
        if not session_key:
            return None
        binding = affinity.get(session_key)
        if not binding:
            return None
        account_id = binding.get("account_id") or ""
        if not account_id:
            return None
        if now - (binding.get("last_seen") or 0.0) >= AFFINITY_TTL_S:
            return None
        return account_id

    @staticmethod
    def _prune_affinity(affinity, now):
        """TTL first, then a hard least-recently-seen cap.

        Runs on the write that grows the map and nowhere else -- the sibling
        pools' shape, and the reason a dashboard poll cannot turn into a file
        rewrite. Growth only happens on that write, so that is the only place
        that has to collect.

        The cap is hard: entries are evicted until the map is at the ceiling,
        with no grace window for freshly-added ones. The entry this write just
        touched carries ``last_seen = now``, so it is the newest and never its
        own victim.
        """
        for key, binding in list(affinity.items()):
            if now - (binding.get("last_seen") or 0.0) >= AFFINITY_TTL_S:
                del affinity[key]
        excess = len(affinity) - AFFINITY_CAP
        if excess > 0:
            victims = sorted(
                affinity.items(),
                key=lambda item: (item[1].get("last_seen") or 0.0, item[0])
            )[:excess]
            for key, _binding in victims:
                del affinity[key]

    def _remember_affinity(self, session_key, account_id, now=None):
        """Bind this session to the account it was just issued.

        Called after a selection succeeds and never after a failure: the point
        is to remember where a conversation is running, and a request that
        switches accounts ends up remembered on the account it ended on.

        Three things keep this off the hot path's back. An unchanged, recently
        refreshed entry writes nothing (the steady state of every conversation
        after its first turn); the map is pruned in the same write; and a write
        that cannot land is dropped silently rather than logged. Silently on
        purpose: affinity is a preference, not a fact, losing it costs one
        fallback to the priority order, and the conditions that stop the write
        (another store's file at the path, an unwritable directory) are already
        loud from the failure recorder -- logging them again, per request, is
        the log flood ``_read_state`` refuses to start for the same reason.
        """
        if not session_key:
            return False
        now = time.time() if now is None else now
        try:
            with self._transaction():
                state = self._read_state(for_write=True)
                binding = state["affinity"].get(session_key)
                if (binding
                        and binding.get("account_id") == account_id
                        and now - (binding.get("last_seen") or 0.0)
                        < AFFINITY_REFRESH_S):
                    return False
                state["affinity"][session_key] = {"account_id": account_id,
                                                  "last_seen": now}
                self._prune_affinity(state["affinity"], now)
                self._write_state(state)
        except (ForeignStateFile, OSError):
            return False
        return True

    @staticmethod
    def _exhaustion_reason(rows, retired, blocked, cooling):
        """Why nothing could be selected, in the order that answers the
        operator's next question first.

        A cooldown outranks a block and a block outranks the excluded set
        because that is the order in which the reasons are actionable: a
        cooldown comes with a time to wait, a block names the model to change,
        and "this request already tried them all" leaves nothing to do but read
        the attributions.

        That last case reports ``switch_budget``, the contract's name for "this
        request has no account left to switch to". It is reachable without the
        budget actually running out -- an account that failed but whose cooldown
        could not be written to disk is excluded for this request and eligible
        for the next one -- and of the five published reasons it is the only one
        that does not claim something untrue about the pool's state.
        """
        if not rows:
            return "no_accounts"
        if retired == len(rows):
            return "all_need_replacement"
        if cooling:
            return "all_cooldown"
        if blocked:
            return "model_blocked"
        return "switch_budget"

    def _handle(self, account_id, row, entry, probe, started_at, *, lease_until=None):
        """Issue one handle. ``request_started_at`` is the REQUEST's start, not
        this issue time -- that is what makes it comparable with an account's
        ``last_failure_at`` in ``report_success``."""
        label = str(row.get("label") or "")
        return AccountHandle(
            account_id=account_id,
            ordinal=_as_int(row.get("ordinal")),
            label=label or account_id,
            fingerprint=str(row.get("key_fingerprint") or ""),
            credential_generation=_as_int(row.get("credential_generation"), 1),
            failure_generation=entry["failure_generation"],
            request_started_at=started_at,
            recovery_probe=probe,
            _store=self.store,
            _recovery_lease_until=lease_until,
        )

    @staticmethod
    def _cooldown_seconds(retry_after_s):
        """How long this account sits out. The upstream's hint, capped; its
        absence means the default, never zero."""
        seconds = _as_seconds(retry_after_s)
        if seconds is None:
            return float(ACCOUNT_COOLDOWN_DEFAULT_S)
        return min(seconds, float(ACCOUNT_COOLDOWN_MAX_S))

    @staticmethod
    def _transient_sleep(retry_after_s):
        """How long to wait before retrying the SAME account. A separate axis
        from the cooldown with a separate, much lower ceiling.

        No hint means ``0.0``, not a default: this value is a floor the upstream
        asked for, and the request path's own transient ladder owns the backoff
        shape. Inventing a wait here would silently double the caller's.
        """
        seconds = _as_seconds(retry_after_s)
        if seconds is None:
            return 0.0
        return min(seconds, float(TRANSIENT_SLEEP_MAX_S))

    def _earliest_cooldown(self, now=None):
        """The earliest live cooldown expiry across the pool, or None."""
        now = time.time() if now is None else now
        rows, entries, _pin, _affinity = self._snapshot(now)
        cooling = []
        for account_id, row in rows.items():
            entry = entries[account_id]
            if entry["needs_replacement"]:
                continue
            cooldown = self._effective_cooldown(account_id, row, entry, now)
            if cooldown is not None and cooldown > now:
                cooling.append(cooldown)
        return min(cooling) if cooling else None

    # -- background credential consumers (contract §6.1) --------------------

    def background_credentials(self, purpose):
        """Eligible accounts for a BACKGROUND consumer, best first.

        ``probe_model_gate``, ``refresh_discovery`` and the gate-refresh thread
        are a second consumer of the same credentials, and they are not
        requests: nobody is waiting on them, they carry no model position, and
        their failure is not a user-visible error. So they get their own
        entrance rather than a ``RequestPoolSession``, and it deliberately
        spends none of a request's budget -- there is no switch budget here to
        spend, no affinity written, and no state file touched by the read.

        The measured defect this closes: one stale rollback key answered 401 to
        the gate refresh and the refresh concluded **the tenant** was
        unavailable and demoted its gate -- while healthy keys sat in the pool
        untried. The rule that follows is a division of labour, and both halves
        have to be honoured by the caller:

        * a 401 is a fact about **that account**. Report it
          (``report_background_auth_failure``) and take the next account from
          this iterator.
        * only when **every** account has answered that way may the caller
          conclude anything about the tenant.

        Consume it lazily and stop at the first success -- each step re-reads
        the pool state, so an account this loop just retired, or one another
        thread just put on a cooldown, is gone by the next step.

        What it will NOT offer:

        * a retired account, and a cooling one -- ordinary eligibility, same
          filter the request path uses;
        * an account whose cooldown has merely **expired**. That account has a
          single recovery attempt waiting for it (§5.2) and a background probe
          is not the request that proves recovery: taking that attempt would
          spend the one licence on a call whose success proves nothing about
          serving traffic, and whose failure would re-arm the cooldown for
          everyone. The recovery reservation is never consumed from here.

        An empty iterator therefore means "nothing to test the tenant with",
        which is NOT the same fact as "every account failed" -- and nothing
        here raises, because a background consumer's answer to either is to
        leave the gate where it is and try again later.
        """
        purpose = str(purpose or "background")
        offered = set()
        while True:
            now = time.time()
            rows, entries, _pin, _affinity = self._snapshot(now)
            best = None
            for account_id, row in rows.items():
                if account_id in offered:
                    continue
                entry = entries[account_id]
                if entry["needs_replacement"]:
                    continue
                # Not ``> now``: an expired cooldown is not eligibility either
                # (see the docstring), so any cooldown at all takes the account
                # out of this iterator.
                if self._effective_cooldown(account_id, row, entry, now) is not None:
                    continue
                key = (entry["priority"], _as_int(row.get("ordinal")),
                       account_id)
                if best is None or key < best[0]:
                    best = (key, account_id)
            if best is None:
                if not offered:
                    self._log("WARN no eligible OpenCode account for %s; the "
                              "background consumer was given nothing to try, "
                              "which is not evidence about the tenant" % purpose)
                return
            account_id = best[1]
            offered.add(account_id)
            yield self._handle(account_id, rows[account_id],
                               entries[account_id], False, now)

    def report_background_auth_failure(self, handle, purpose=""):
        """A background consumer's 401, recorded against the ACCOUNT.

        The companion to ``background_credentials``: the iterator cannot see
        what happened to the handle it yielded, so this is how a background 401
        reaches the account's state. It marks the key for replacement exactly
        as the request path does -- same recorder, so the two paths cannot
        drift on what a 401 means -- and it changes nothing else. In
        particular it says nothing about the tenant: the caller's next move is
        the next account from the iterator, not a gate demotion.

        ``needs_replacement`` is only ever cleared by an owner key swap
        (contract §5.2), which is why this is a 401-only entrance and not a
        general background failure recorder: a background cap or 5xx tells us
        about load or about the tenant, and neither should retire a key that a
        real request could still use.
        """
        purpose = str(purpose or "a background probe")
        # A background 401 does NOT retire the key (2026-09-14, twice in one
        # day): the live account answered real requests with 200 and was
        # retired by the model gate probe at 10:56 - a probe against a model
        # the plan does not carry refuses with the same status a dead key does,
        # and every 5-minute probe then took the whole DeepSeek lane down.
        # The walk still counts this account as having answered (tenant
        # evidence); only a real request's 401 retires, via the request path.
        self._log("WARN an OpenCode account's key was refused during %s; "
                  "not retired (a background refusal is not proof - the next "
                  "real request decides), the background consumer moved on"
                  % purpose)
        return False

    # -- failure and success recording --------------------------------------
    #
    # Both are best effort against the FILE and exact in memory. A state write
    # can fail for reasons that have nothing to do with this request (another
    # store's file at the path, a full disk), and the answer to that is a loud
    # log plus a request that still completes -- not an exception thrown from
    # the failure handler of a request that is already failing. The excluded set
    # on the session still keeps this request off the account either way.

    def _record_account_failure(self, handle, kind, retry_after_s, now):
        """Arm this account's cooldown, or retire it. Returns whether the state
        file took it.

        ``ValueError`` is caught alongside the file's own failures because this
        is the one writer that makes a number bigger. ``json.load``'s integer
        ceiling is 4300 digits, so a counter sitting exactly on it parses --
        and the ``+= 1`` below carries it to 4301, where ``json.dump`` raises.
        That is a write that did not land, which this method already knows how
        to answer: a loud log and a request that still completes.

        The counter is deliberately NOT clamped to keep it under the ceiling.
        ``priority`` expresses an order and may be clamped; ``failure_generation``
        expresses identity, and a generation that stops advancing is a success
        from before a failure that now compares equal to one from after it --
        it would disarm the entitlement guard (contract §5.4) rather than
        protect anything.
        """
        try:
            with self._transaction():
                rows = self._store_rows()
                row = rows.get(handle.account_id)
                if row is None:
                    self._log("WARN an OpenCode account failed but is no longer "
                              "in the credential store; nothing was recorded")
                    return False
                # A late failure belongs to the key that served the attempt,
                # not its replacement. Compare credential generations, not
                # failure generations: concurrent faults on the current key
                # must all count. Request attribution and exclusion live in
                # report_failure and still apply when this write is skipped.
                if (_as_int(row.get("credential_generation"), 1)
                        != handle.credential_generation):
                    return False
                state = self._read_state(for_write=True, rows=rows)
                entry = self._ensure(state, handle.account_id, row)
                entry["failure_streak"] += 1
                # Every recorded account fault advances the generation: it is
                # what a success issued before this moment is checked against.
                entry["failure_generation"] += 1
                entry["last_failure_at"] = now
                # A probe that failed hands the right back rather than sitting
                # on it for the rest of its lease: the cooldown below is what
                # holds the account now, and when THAT expires the right has to
                # be free for exactly one later caller (contract §5.2).
                entry["recovery_lease_until"] = None
                entry["usage_reset_observed_at"] = None  # request evidence owns it now
                entry["request_cooldown_until"] = None
                swapped_at = _as_seconds(row.get("updated_at"))
                if (kind is FailureKind.ACCOUNT_AUTH and swapped_at
                        and handle.credential_generation > 1
                        and 0 <= now - swapped_at < KEY_SWAP_AUTH_GRACE_S):
                    # A key only just swapped in: cool it, do not retire it.
                    entry["cooldown_until"] = max(
                        entry["cooldown_until"] or now,
                        now + KEY_SWAP_AUTH_COOLDOWN_S)
                    entry["cooldown_reason"] = "auth_after_key_swap"
                    self._log("WARN an OpenCode account's key was refused "
                              "%.0f s after it was swapped in; cooling it %d s "
                              "instead of retiring it"
                              % (now - swapped_at, KEY_SWAP_AUTH_COOLDOWN_S))
                elif kind is FailureKind.ACCOUNT_AUTH:
                    # No cooldown: a revoked key does not come back on a timer,
                    # and contract §5.2 says only an owner key swap clears this.
                    entry["needs_replacement"] = True
                else:
                    # Concurrent attempts can return caps in either order;
                    # a shorter later hint cannot revoke a live longer cap.
                    entry["cooldown_until"] = max(
                        entry["cooldown_until"] or now,
                        now + self._cooldown_seconds(retry_after_s))
                    entry["cooldown_reason"] = str(kind)
                self._write_state(state)
        except (ForeignStateFile, OSError, ValueError) as exc:
            self._log("WARN could not record an OpenCode account failure: "
                      "%s" % exc)
            return False
        return True

    def _record_account_success(self, handle, now):
        """Clear this account's failure streak -- but only if this success is
        still entitled to (contract §5.4).

        Both gates guard the same race from two sides. A request that started
        before the failure, or one issued against an older failure generation,
        is a *slow old* success: it proves the account worked some time ago, not
        that it works now, and letting it clear a cap that was recorded since
        would put the whole pool back on the account that just refused it. Such
        a success is still recorded as an attribution; it simply changes no
        state.
        """
        try:
            with self._transaction():
                rows = self._store_rows()
                if handle.account_id not in rows:
                    return False
                if (_as_int(rows[handle.account_id].get("credential_generation"), 1)
                        != handle.credential_generation):
                    return False
                state = self._read_state(for_write=True, rows=rows)
                entry = state["accounts"].get(handle.account_id)
                if entry is None:
                    return False            # nothing was ever recorded
                if entry["failure_generation"] != handle.failure_generation:
                    return False            # a newer failure owns this account
                last_failure_at = entry["last_failure_at"]
                if (last_failure_at is not None
                        and handle.request_started_at < last_failure_at):
                    return False
                if (entry["failure_streak"] == 0
                        and entry["cooldown_until"] is None
                        and not entry["cooldown_reason"]
                        and entry["recovery_lease_until"] is None):
                    # Nothing to clear. Reading must not turn into writing on
                    # the path every healthy request takes.
                    return False
                entry["failure_streak"] = 0
                if handle.recovery_probe:
                    entry["recovery_verified_at"] = now
                # An elapsed cooldown that a probe just proved out is cleared
                # here and only here: the expiry was the licence to try, this is
                # the recovery. ``needs_replacement`` is untouched -- no request
                # outcome clears it, neither a TTL nor a pin nor this success
                # (contract §5.2); only an owner key swap does.
                entry["cooldown_until"] = None
                entry["cooldown_reason"] = ""
                entry["usage_reset_observed_at"] = None
                entry["request_cooldown_until"] = None
                # The reservation ends with the attempt it was taken for. It is
                # released by the success rather than left to time out, so the
                # account is back in ordinary rotation at once instead of at the
                # end of a lease it no longer needs.
                entry["recovery_lease_until"] = None
                self._write_state(state)
        except (ForeignStateFile, OSError) as exc:
            self._log("WARN could not record an OpenCode account success: "
                      "%s" % exc)
            return False
        return True


class RequestPoolSession:
    """One upstream request's whole life against the pool.

    A request has two axes that can both decide to do something about a
    failure: the **account** axis (switch to another key) and the **tenant**
    axis (retreat to another model position). They share this object because
    they have to share state -- and because the mapping from a failure to an
    axis lives in exactly one place, ``report_failure`` below.

    That mapping is the reason this class exists at all. When the caller keeps
    its own copy of the table, a 429 that means "this account is capped" gets
    consumed by the outer tenant retreat instead: the retreat then records a
    canonical affinity for the position it landed on, and every later turn of
    that conversation runs on a different model than the user asked for. One
    duplicated table, and the symptom shows up three layers away.
    """

    def __init__(self, pool, session_id, model, started_at=None):
        self.pool = pool
        self.session_id = "" if session_id is None else str(session_id)
        self.model = "" if model is None else str(model)
        self.request_started_at = (time.time() if started_at is None
                                   else float(started_at))
        # Raised by the caller at the first substantive upstream event (a ping
        # is not substantive). Both axes read it to decide whether a retry can
        # still be replayed, which is precisely why it is not a caller local.
        self.substantive_output_started = False
        # Records that the tenant axis has already retreated once. It does not
        # gate the next retreat: the position ladder belongs to the request
        # path, and duplicating its budget here would silently shorten it.
        self.tenant_retreated = False
        self.current = None
        self.excluded = set()
        self.required_label = None
        # MAX_ACCOUNT_SWITCHES = the account count (contract §4): worst case,
        # every account once. Set on the first acquire, when the pool has just
        # counted them anyway.
        self.switches_left = None
        self._events = []

    # -- selection ----------------------------------------------------------

    def acquire(self):
        """The account for the next attempt. Never returns None.

        The same call for the first selection and for every re-selection. It
        raises ``PoolExhausted`` when there is nothing left -- including on the
        very first attempt, in which case the request never reaches the
        upstream at all, which is the point: a request that cannot be served
        should fail saying so, not by quietly becoming a different request.

        Every re-selection spends a unit of the switch budget, including one
        that lands on the same account. The budget is the bound on this loop,
        and the loop that runs away is not the one that walks N accounts and
        stops -- the excluded set already stops that. It is the one that
        re-acquires the *same* account forever, which is exactly what a key
        being rotated under a live request produces (``StaleCredential`` is
        answered by acquiring again, and deliberately counts no failure). A
        budget that only counted changes of account would let that spin
        without end.
        """
        previous = self.current
        if previous is not None:
            if not self.switches_left:
                raise PoolExhausted("switch_budget",
                                    self.pool._earliest_cooldown())
            self.switches_left -= 1
        handle, account_count = self.pool._select(
            model=self.model,
            excluded=self.excluded,
            sticky_id=previous.account_id if previous is not None else None,
            started_at=self.request_started_at,
            session_key=self.session_id,
            required_label=self.required_label,
        )
        if self.switches_left is None:
            self.switches_left = account_count
        self.current = handle
        # Remembered only once the selection has succeeded, so a session is
        # never bound to an account it was refused -- and never at all when the
        # account was handed over as the recovery attempt. That attempt is an
        # errand, not a change of address: binding to it would move sessions
        # onto the recovering account one at a time, which is the stampede the
        # reservation exists to stop, arriving slowly instead of all at once.
        if not handle.recovery_probe:
            self.pool._remember_affinity(self.session_id, handle.account_id)
        return handle

    def retreat_to_model(self, model):
        """Recheck eligibility without charging a tenant change as an account switch."""
        if self.current is not None and self.current.recovery_probe:
            self.pool._release_recovery(self.current)
        # An account that refused this model can still serve another. Quota and
        # auth exclusions, the remaining switch budget and all attributions stay.
        self.excluded.difference_update(
            event.account_id for event in self._events
            if event.model == self.model and event.kind is FailureKind.ACCOUNT_MODEL_UNAVAILABLE)
        self.model = model
        self.current = None
        self.tenant_retreated = True

    # -- outcomes -----------------------------------------------------------

    def report_failure(self, handle, kind, *, retry_after_s=None, status=None):
        """Record one failure and say what to do about it.

        THE kind -> action table (contract §2, §4.1):

        ============================ =========================================
        ``account_usage_limit``      SWITCH_ACCOUNT, arm this account's cooldown
        ``account_auth``             SWITCH_ACCOUNT, mark needs_replacement
        ``rate_limited``             RETRY_SAME, same account, clamped sleep
        ``account_model_unavailable`` SWITCH_ACCOUNT while another account may
                                     answer differently; RETREAT_TENANT once
                                     none is left (no cooldown, no retirement)
        ``tenant_unavailable``       RETREAT_TENANT, recheck model eligibility
        anything else                FAIL
        ============================ =========================================

        None of the account-axis kinds may ever produce a retreat, and
        ``pool_exhausted`` may not either: retreating on an account fault is
        what changes the user's model because a key ran out of quota.
        """
        now = time.time()
        try:
            kind = FailureKind(kind)
        except ValueError:
            # An unrecognised kind grants nothing: no switch, no retreat, no
            # state change. Loud, because it is a classification bug upstream
            # of here and every request hitting it will fail.
            self._record(handle, "failure", None, status, retry_after_s, now)
            self.pool._log("WARN unrecognised OpenCode failure kind; the "
                           "request was failed rather than retried")
            return FailureOutcome(RequestAction.FAIL, 0.0,
                                  self.pool._earliest_cooldown(now))
        self._record(handle, "failure", kind, status, retry_after_s, now)

        if kind is FailureKind.ACCOUNT_USAGE_LIMIT:
            self.pool._record_account_failure(handle, kind, retry_after_s, now)
            self.excluded.add(handle.account_id)
            return FailureOutcome(RequestAction.SWITCH_ACCOUNT)
        if kind is FailureKind.ACCOUNT_AUTH:
            self.pool._record_account_failure(handle, kind, retry_after_s, now)
            self.excluded.add(handle.account_id)
            return FailureOutcome(RequestAction.SWITCH_ACCOUNT)
        if kind is FailureKind.RATE_LIMITED:
            # An unattributed 429 is a transient on THIS account, so nothing
            # about the account's scheduling state changes -- no cooldown, no
            # streak, no generation bump. Bumping the generation here would be
            # worse than useless: the retry that follows succeeds on the same
            # handle, and that success would then be refused as "stale" by its
            # own generation guard.
            return FailureOutcome(RequestAction.RETRY_SAME,
                                  self.pool._transient_sleep(retry_after_s))
        if kind is FailureKind.ACCOUNT_MODEL_UNAVAILABLE:
            # A workspace-scoped model gate (measured: the region opt-in).
            # The key is healthy, so neither a cooldown nor needs_replacement
            # -- the state that cures this account lives in the provider
            # console, and a persistent mark here would outlive the console
            # click that fixes it. Session-local exclusion only: the next
            # request may try this account again (one cheap upstream round
            # trip) and self-heals the moment the operator opts in.
            self.excluded.add(handle.account_id)
            if self.pool.has_alternative(self.model, self.excluded, now=now,
                                         required_label=self.required_label):
                if handle.recovery_probe:
                    self.pool._release_recovery(handle)
                return FailureOutcome(RequestAction.SWITCH_ACCOUNT)
            # Every account answered the same way, or nothing else is
            # eligible: now the refusal is the tenant's verdict (the probe
            # walk's rule), and the tenant axis takes over.
            self.tenant_retreated = True
            return FailureOutcome(RequestAction.RETREAT_TENANT)
        if kind is FailureKind.TENANT_UNAVAILABLE:
            # The tenant is unwell, not the account. Do not exclude it:
            # retreat_to_model will recheck eligibility for the new model.
            self.tenant_retreated = True
            return FailureOutcome(RequestAction.RETREAT_TENANT)
        # POOL_EXHAUSTED arrives only if a caller hands back what acquire()
        # raised. It is terminal, and explicitly not a retreat.
        return FailureOutcome(RequestAction.FAIL, 0.0,
                              self.pool._earliest_cooldown(now))

    def report_success(self, handle):
        """Record a success, and clear the account's failure streak if this
        success is still entitled to (contract §5.4)."""
        now = time.time()
        self._record(handle, "success", None, None, None, now)
        self.pool._record_account_success(handle, now)
        return None

    # -- attribution --------------------------------------------------------

    def attributions(self):
        """Every event this request produced, in order: the final success AND
        every intermediate failure.

        Each is keyed on the handle that produced it, never on a "current
        account" read at the end -- under concurrency that global reads back as
        somebody else's account, and the 429 that this request absorbed
        internally would land on an account that never saw it.
        """
        return list(self._events)

    def _record(self, handle, event, kind, status, retry_after_s, now):
        self._events.append(PoolAttribution(
            account_id=handle.account_id,
            ordinal=handle.ordinal,
            label=handle.label,
            event=event,
            kind=kind,
            status=_as_int(status, None),
            retry_after_s=_as_seconds(retry_after_s),
            occurred_at=now,
            request_started_at=handle.request_started_at,
            model=self.model,
            session_id=self.session_id,
        ))
