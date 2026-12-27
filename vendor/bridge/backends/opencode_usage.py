"""Per-account OpenCode Go usage gauges, straight from the official endpoint.

MEASURED 2026-09-14, and the reason this module exists: ``GET
{OPENCODE_BASE_URL}/usage`` answers 200 under an account's own API key with

    {"usage": {"rolling": {"status": "ok", "percent": 0,
                           "resetsAt": "2026-09-14T12:04:37.733Z"},
               "weekly":  {"status": "ok", "percent": 0, "resetsAt": ...},
               "monthly": {"status": "ok", "percent": 40, "resetsAt": ...}}}

The spend ledger's opening claim -- every candidate quota path answered 404,
so the only remaining-quota number available was one this bridge computed
itself -- was true when it was measured (2026-08-07) and is not true any more.
What exists now is still narrow, and this module is deliberately shaped to what
the endpoint really returns rather than to what the dashboard would like:

  * ACCOUNT-LEVEL, one window each: a ``percent`` (0-100) plus a ``resetsAt``
    for rolling / weekly / monthly.  No dollars, no per-model split, no request
    counts, no absolute limit.
  * That percent is the plan's own accounting, so it is a fact rather than an
    estimate -- the one number a remaining-ratio gauge may be drawn from.
    ``backends/opencode_ledger.py`` remains the only dollar/per-model ESTIMATE
    and the only recorder of observed 429 facts; the two are different kinds of
    thing and the UI keeps rendering them as such.

READ-ONLY OBSERVATIONS: this module never touches ``OpenCodePool``, writes a
cooldown, or retires a key. The pool may read a successful parsed observation
no older than twice the poll interval, bound to the credential generation and
full-key SHA-256 fingerprint used for that fetch. The fingerprint remains internal;
it is not the display-only last-four handle. Missing, stale, failed or wrong-credential readings provide no
scheduling input. A background 401 still has zero authority to retire a key
(repo precedent commit 0287f58). Failed fetches keep display gauges and their
age, but invalidate the scheduling observation until another successful poll.

The API key is a transient argument and nothing else: it is never cached, never
logged, never placed in an error string, and never returned by any function
here.

The cache is in memory only (nothing is written to disk) and is refetched on a
schedule -- one pass walks every account in the credential store half a second
apart, repeating every ``OPENCODE_USAGE_POLL_INTERVAL_S`` seconds (default 600,
0 or negative disables the thread).  A failed fetch KEEPS the last good numbers
and adds the error: a stale gauge carrying its age beats a blank one, because a
blank one reads as "no limit", the one thing this panel must never imply.
"""

import hashlib
import math
import os
import threading
import time
from datetime import datetime, timezone

import httpx

from . import opencode
from . import opencode_auth


USAGE_PATH = "/usage"

# A ten-minute cadence: the endpoint meters rolling / weekly / monthly windows,
# so a fresher reading than this buys the operator nothing and costs an upstream
# call per account.  Read per call so tests and the operator can steer it.
DEFAULT_POLL_INTERVAL_S = 600.0
POLL_INTERVAL_ENV = "OPENCODE_USAGE_POLL_INTERVAL_S"

# The codex leg's own budget for the same kind of small GET.
FETCH_TIMEOUT_S = 8.0
# Between two accounts' fetches, never after the last one: the pause exists to
# keep a many-account pass from arriving upstream as a burst.
INTER_ACCOUNT_SLEEP_S = 0.5

# The dashboard renders "session" where the endpoint says "rolling"; the other
# two names already agree.  Fixed here, in one place, so the two vocabularies
# cannot drift apart with one of them silently missing a window.
_WINDOW_NAMES = (("rolling", "session"), ("weekly", "weekly"),
                 ("monthly", "monthly"))

# account_id -> {"quota": {...}, "fetched_at": float, "observed_at": float,
#                "credential_generation": int, "error": str, "error_at": float}.
# Guarded by _LOCK; every read hands out a
# copy, so nothing outside this module can hold a reference into it.
_CACHE = {}
# Latest in-flight refresh per account; identity tokens cannot be reused when
# an older fetch finishes after its successor has already left this map.
_REFRESHES = {}
_LOCK = threading.Lock()

_POLL_LOCK = threading.Lock()
_POLL_THREAD = None


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def _percent(value):
    """The window's percent as a float in 0..100, or None when it is absent or
    not a number at all.  ``bool`` is rejected before any conversion: ``True``
    would otherwise arrive as 1.0 and be drawn as a real reading."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number):
        return None
    return max(0.0, min(100.0, number))


def _reset_at(value):
    """The ISO-8601 stamp as epoch seconds, or None when it cannot be read.

    The endpoint's shape is ``2026-09-14T12:04:37.733Z``; a stamp with no zone
    is read as UTC, which is what the wire format means -- reading it as local
    time would silently shift the reset instant by the machine's offset.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(text)
    except (ValueError, TypeError):
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    try:
        return float(stamp.timestamp())
    except (OverflowError, OSError, ValueError):
        return None


def parse_usage_payload(raw):
    """The endpoint's body as the dashboard's window shape, or ``{}``.

    One window emits ``{"used_percent": float, "reset_at": float}`` and nothing
    else -- the same two keys ``backends/codex_pool.py`` emits, so the existing
    ``_quota`` allowlist and the existing gauge code consume it unchanged.  A
    window with no readable percent is dropped whole (a bar with no number is
    not a reading); a window whose ``resetsAt`` cannot be parsed keeps its
    percent and simply carries no reset instant.
    """
    if not isinstance(raw, dict):
        return {}
    usage = raw.get("usage")
    if not isinstance(usage, dict):
        return {}
    result = {}
    for upstream_name, name in _WINDOW_NAMES:
        window = usage.get(upstream_name)
        if not isinstance(window, dict):
            continue
        percent = _percent(window.get("percent"))
        if percent is None:
            continue
        entry = {"used_percent": percent}
        reset_at = _reset_at(window.get("resetsAt"))
        if reset_at is not None:
            entry["reset_at"] = reset_at
        result[name] = entry
    return result


# ---------------------------------------------------------------------------
# The fetch
# ---------------------------------------------------------------------------

def fetch_usage(api_key, *, http=None):
    """One account's usage, as ``{"ok": True, "quota": {...}}`` or
    ``{"ok": False, "error": "<short>"}``.

    The base URL, the user agent and the auth header all come from the modules
    that own them, so this request cannot drift from the gateway requests: the
    explicit non-default UA is mandatory (the gateway 403s the httpx default
    under Cloudflare), and the auth header is the one chokepoint every other
    OpenCode call goes through.  ``Accept`` is overridden to JSON because the
    shared header set is tuned for streaming.

    Error strings are short and key-free by construction: an HTTP status, an
    exception type name, or a fixed phrase.  ``api_key`` never enters one.
    """
    url = opencode.OPENCODE_BASE_URL.rstrip("/") + USAGE_PATH
    headers = dict(opencode.BASE_HEADERS)
    headers["Accept"] = "application/json"
    headers.update(opencode_auth.auth_headers(api_key))
    # Same seam as the codex pool's probe (backends/codex_pool.py:1123): the
    # injected object needs only ``get(url, headers=..., timeout=...)``.
    client = http or httpx
    try:
        response = client.get(url, headers=headers, timeout=FETCH_TIMEOUT_S)
    except httpx.HTTPError as exc:
        # The type name only.  An exception's message can carry the request it
        # was made with, and this one was made with the key.
        return {"ok": False, "error": type(exc).__name__}
    if not 200 <= response.status_code < 300:
        return {"ok": False, "error": "http %d" % response.status_code}
    try:
        body = response.json()
    except Exception:
        return {"ok": False, "error": "unreadable payload"}
    quota = parse_usage_payload(body)
    if not quota:
        # A readable JSON body is not necessarily a usage reading. Keep the
        # last good cache entry unless at least one window has a percent.
        return {"ok": False, "error": "unrecognized usage payload"}
    return {"ok": True, "quota": quota}


# ---------------------------------------------------------------------------
# The cache
# ---------------------------------------------------------------------------

def credential_fingerprint(api_key):
    """Full-key identity, unlike the display-only last-four-character handle."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def _stamp_success(account_id, quota, now, refresh=None, *,
                   credential_generation=None, observed_at=None, key_fingerprint=None):
    with _LOCK:
        if refresh is not None and _REFRESHES.get(account_id) is not refresh:
            return
        _CACHE[account_id] = {"quota": quota, "fetched_at": now,
                              "observed_at": now if observed_at is None else observed_at,
                              "credential_generation": credential_generation,
                              "key_fingerprint": key_fingerprint,
                              "error": "", "error_at": 0.0}


def _stamp_error(account_id, error, now, refresh=None):
    """Record the failure and KEEP whatever the last success left behind."""
    with _LOCK:
        if refresh is not None and _REFRESHES.get(account_id) is not refresh:
            return
        entry = _CACHE.get(account_id)
        if entry is None:
            entry = {"quota": {}, "fetched_at": 0.0, "error": "",
                     "error_at": 0.0}
            _CACHE[account_id] = entry
        entry["error"] = error
        entry["error_at"] = now


def _refresh_one(account_id, api_key, http, now=None, *, credential_generation=None):
    """Fetch one account; only its latest refresh may update the cache."""
    observed_at = time.time() if now is None else now
    refresh = object()
    with _LOCK:
        _REFRESHES[account_id] = refresh
    try:
        try:
            result = fetch_usage(api_key, http=http)
        except Exception:
            # Keep unexpected failures inside the same ordering guard too.
            result = {"ok": False, "error": "fetch failed"}
        stamp = time.time() if now is None else now
        if result.get("ok"):
            _stamp_success(account_id, result.get("quota") or {}, stamp, refresh,
                           credential_generation=credential_generation,
                           observed_at=observed_at,
                           key_fingerprint=credential_fingerprint(api_key))
            return True
        _stamp_error(account_id, str(result.get("error") or "fetch failed"), stamp, refresh)
        return False
    finally:
        with _LOCK:
            if _REFRESHES.get(account_id) is refresh:
                _REFRESHES.pop(account_id, None)


def snapshot(now=None):
    """The cache as a plain copy: ``{account_id: {"quota", "age", "error"}}``.

    The shape the dashboard consumes is deliberately not the cache entry: the
    timestamp it wants is an AGE, the copy holds no reference the caller could
    write through, and a failed fetch is visible as an error string that never
    explains itself in terms of a key.
    """
    stamp = time.time() if now is None else now
    with _LOCK:
        entries = [(account_id, dict(entry))
                   for account_id, entry in _CACHE.items()]
    result = {}
    for account_id, entry in entries:
        quota = entry.get("quota")
        quota = quota if isinstance(quota, dict) else {}
        fetched_at = entry.get("fetched_at") or 0.0
        try:
            age = max(0.0, stamp - float(fetched_at))
        except (TypeError, ValueError):
            age = None
        result[account_id] = {
            "quota": {name: dict(window)
                      for name, window in quota.items()
                      if isinstance(window, dict)},
            # No successful fetch yet is "never", not 1970.
            "age": age if fetched_at else None,
            "error": str(entry.get("error") or ""),
        }
    return result


def quota_observation(account_id, credential_generation, key_fingerprint, *, now=None):
    """A detached, fresh successful observation for this credential, or None.

    This accessor performs no I/O. A failed latest poll invalidates scheduling
    use even though ``snapshot`` retains the last good display numbers. Age is
    measured from fetch START, so a slow response cannot become fresh evidence
    against a request failure that happened while it was in flight.
    """
    stamp = time.time() if now is None else now
    interval = poll_interval_s()
    if interval <= 0:
        return None
    with _LOCK:
        entry = _CACHE.get(account_id)
        if (not entry or entry.get("error")
                or type(credential_generation) is not int
                or type(entry.get("credential_generation")) is not int
                or entry["credential_generation"] != credential_generation
                or not key_fingerprint
                or entry.get("key_fingerprint") != key_fingerprint):
            return None
        observed_at = entry.get("observed_at")
        if (not isinstance(observed_at, (int, float))
                or not math.isfinite(observed_at)
                or not 0 <= stamp - observed_at <= interval * 2):
            return None
        quota = entry.get("quota")
        if not isinstance(quota, dict) or not quota:
            return None
        return {"observed_at": observed_at,
                "quota": {name: dict(window) for name, window in quota.items()
                          if isinstance(window, dict)}}


# ---------------------------------------------------------------------------
# The passes
# ---------------------------------------------------------------------------

def _store_key(store, account_id):
    """The account's (key, generation), or None when no stable read is possible.

    The two-step idiom is the pool's own (tools/probe_muse_spark.py:52-60):
    enumerate the store's non-secret rows, then ask for one key.  A row whose
    key was removed or emptied under us is SKIPPED, never fatal -- one account
    leaving the store must not stop the pass.
    """
    try:
        generation = store.credential_generation(account_id)
        key = store.get(account_id)["api_key"]
        # The store exposes key and generation separately. Bracket the key
        # read: a rotation between either read must not bind an old key to a
        # new generation. A rotation during HTTP is rejected by the pool's
        # comparison against the CURRENT generation instead.
        if store.credential_generation(account_id) != generation:
            return None
        return key, generation
    except Exception:
        return None


def refresh_once(store=None, http=None, sleep=time.sleep):
    """One pass over every account in the store.  Returns the count actually
    fetched.

    Each account is independent: a fetch that fails, a store that raises, and a
    row with no key all leave the rest of the pass running.  ``sleep`` is
    charged between accounts (never after the last one), and is injected so a
    test can watch the pacing without paying it.
    """
    store = opencode_auth.OpenCodeAccountStore() if store is None else store
    try:
        rows = store.list_accounts()
        if not isinstance(rows, list):
            raise TypeError("invalid account list")
    except Exception:
        # The store could not be READ -- that says nothing about which
        # accounts still exist, so the cache is left alone too.
        return 0
    attempted = 0
    listed = set()
    for row in rows:
        account_id = row.get("account_id") if isinstance(row, dict) else None
        if not isinstance(account_id, str) or not account_id:
            continue
        listed.add(account_id)
        credential = _store_key(store, account_id)
        if not credential or not credential[0]:
            continue  # removed or emptied under us: this account is not one
        api_key, generation = credential
        if attempted:
            try:
                sleep(INTER_ACCOUNT_SLEEP_S)
            except Exception:
                pass
        attempted += 1
        try:
            _refresh_one(account_id, api_key, http,
                         credential_generation=generation)
        except Exception:
            # Whatever it was, it is this account's alone, and the cache keeps
            # the last good numbers rather than being blanked by it.
            try:
                _stamp_error(account_id, "fetch failed", time.time())
            except Exception:
                pass
    # A successful listing is also the truth about which accounts are GONE:
    # entries for removed accounts would otherwise linger in the cache forever
    # (invisible on the page, still occupying memory).
    with _LOCK:
        for cached_id in list(_CACHE):
            if cached_id not in listed:
                _CACHE.pop(cached_id, None)
    return attempted


def refresh_account(account_id, store=None, http=None):
    """One named account's fetch, for the dashboard's per-row button.  True
    when the upstream answered with a quota.

    Only an account the store actually lists may enter the cache: the route
    validates shape, not existence, so an arbitrary posted id would otherwise
    seed a permanent "no key stored" entry (the cache is pruned against the
    store's listing, but only on the next full pass)."""
    store = opencode_auth.OpenCodeAccountStore() if store is None else store
    try:
        rows = store.list_accounts()
        known = any(isinstance(row, dict) and row.get("account_id") == account_id
                    for row in rows)
    except Exception:
        known = False
    if not known:
        return False
    credential = _store_key(store, account_id)
    if not credential or not credential[0]:
        _stamp_error(account_id, "no key stored", time.time())
        return False
    api_key, generation = credential
    try:
        return bool(_refresh_one(account_id, api_key, http,
                                 credential_generation=generation))
    except Exception:
        _stamp_error(account_id, "fetch failed", time.time())
        return False


# ---------------------------------------------------------------------------
# The schedule
# ---------------------------------------------------------------------------

def poll_interval_s():
    """Seconds between passes; 0 disables the thread entirely.  Read per call so
    tests (and the operator) can steer it through the env."""
    raw = os.environ.get(POLL_INTERVAL_ENV, "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_POLL_INTERVAL_S
    # inf reaches time.sleep as OverflowError and ends the thread OUTSIDE the
    # loop's guard -- the gauges would then freeze while looking healthy.  A
    # value the sleep cannot take is a broken knob, and a broken knob means
    # the default, not a dead poller.
    if not math.isfinite(value):
        return DEFAULT_POLL_INTERVAL_S
    return max(0.0, value)


def _poll_loop():
    while True:
        try:
            refresh_once()
        except Exception:
            pass
        try:
            time.sleep(poll_interval_s() or DEFAULT_POLL_INTERVAL_S)
        except Exception:
            # Whatever the sleep could not take, the thread must survive it:
            # a silently dead poller shows healthy-looking frozen gauges
            # forever, the exact failure the interval guard above exists for.
            time.sleep(DEFAULT_POLL_INTERVAL_S)


def start_poll_thread():
    """Start the daemon that keeps the gauges fresh, or return None when the
    interval knob disables it.  Importing this module never starts it: the proxy
    opts in at startup, the way it does for the gate refresh and the Claude
    usage poll.  A second call is a no-op while the thread is alive."""
    global _POLL_THREAD
    if poll_interval_s() <= 0:
        return None
    with _POLL_LOCK:
        if _POLL_THREAD is not None and _POLL_THREAD.is_alive():
            return _POLL_THREAD
        thread = threading.Thread(target=_poll_loop,
                                  name="opencode-usage-poller", daemon=True)
        _POLL_THREAD = thread
        thread.start()
        return thread
