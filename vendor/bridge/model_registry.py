"""Validated, dependency-free model metadata and manual role bindings.

The repository's ``model-registry.json`` is authoritative.  A validated
``model-registry.last-good.json`` under ``CODEX_BRIDGE_HOME`` is only a
recovery cache; it never shadows a valid repository file.  Reads do not write.
"""

from __future__ import annotations

import copy
from functools import lru_cache
import json
import math
import os
import re
import tempfile
import time
import warnings
from pathlib import Path

if os.name == "nt":
    import msvcrt
else:  # pragma: no cover - exercised on Unix CI
    import fcntl


SCHEMA_VERSION = 1
# ``dot``: the hosted Dot model lane (backends/dot_model.py) -- a ChatGPT Dot
# thread drives Claude Code's own tools. Picker rows only; no role binds it and
# model-onboard does not onboard it (its catalog is the Dot account's).
PROVIDERS = frozenset(("claude", "codex", "opencode", "commandcode", "dot"))
ROLE_NAMES = frozenset((
    "claude.opus_pin", "claude.sonnet_pin", "claude.fable_pin",
    "claude.haiku_pin", "claude.direct", "claude.session", "codex.native", "codex.astra",
    "codex.classifier", "opencode.native", "opencode.classifier",
))
#: Which wallet a provider's traffic is billed against.  ``firstparty`` means
#: the vendor's own account; ``aggregator`` means a resale gateway that fronts
#: somebody else's model.  A provider absent from the map is first-party.
PROVIDER_WALLET_KIND = {"claude": "firstparty", "codex": "firstparty", "dot": "firstparty",
                        "antigravity": "firstparty", "opencode": "aggregator",
                        "commandcode": "aggregator"}
DEFAULT_WALLET_KIND = "firstparty"
WALLET_KINDS = frozenset(("firstparty", "aggregator"))
WALLET_CLASSES = frozenset(("free", "credits"))
DEFAULT_WALLET_CLASS = "credits"
BUNDLED_REGISTRY = Path(__file__).with_name("model-registry.json")
REGISTRY_ENV = "CODEX_BRIDGE_MODEL_REGISTRY_FILE"
HOME_ENV = "CODEX_BRIDGE_HOME"
LAST_GOOD_NAME = "model-registry.last-good.json"
MAX_FILE_BYTES = 1_000_000
MAX_MODELS = 512
MAX_STRING = 16_384
MAX_DEPTH = 10
MAX_NODES = 20_000
LOCK_TIMEOUT_S = 10.0
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+/-]{0,127}$")
_ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+/\[\]-]{0,159}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_1M_RE = re.compile(r"\[1m\]", re.IGNORECASE)
_SUPPORTED_PROTOCOLS = {
    "claude": frozenset(("anthropic-messages",)),
    "codex": frozenset(("openai-responses",)),
    "opencode": frozenset(("openai-chat-completions", "openai-responses")),
    # CommandCode publishes all three routes and says per model which of them
    # it answers on, in the ``supported_endpoints`` field of its catalog -- so
    # a row's protocol here is a discovered fact, not a guess about the wire.
    "commandcode": frozenset(("openai-chat-completions", "openai-responses",
                              "anthropic-messages")),
    # The hosted thread service (Prewarm / AddUserMessage / Attach /
    # RespondServerRequest), not a model API: backends/dot_thread.py.
    "dot": frozenset(("dot-hosted-thread",)),
}
#: The only alias spelling a Dot row may carry: it is what proxy.dot_model
#: claims, and no other leg claims it.
DOT_ALIAS_PREFIX = "claude-dot-"
#: Resale providers address a row by a bridge route alias rather than by the
#: gateway's own id, so that naming a resale lane is always explicit.  The
#: second element is only for the error message.
_ROUTE_PREFIX = {
    "opencode": ("claude-opencode-", "OpenCode"),
    "commandcode": ("claude-commandcode-", "CommandCode"),
}
_ROLE_PROVIDER = {
    name: name.split(".", 1)[0] for name in ROLE_NAMES
}
_SECRET_KEYS = frozenset((
    "secret", "token", "password", "credential", "credentials",
    "api_key", "apikey", "access_key", "private_key", "authorization",
))
_RATE_FIELDS = ("input", "output", "cached_read")


class RegistryError(ValueError):
    """All registry validation, loading, and update failures."""


class RegistryFallbackWarning(UserWarning):
    """The authoritative registry failed and last-good was loaded."""


def _registry_path(path=None):
    if path is not None:
        return Path(path)
    override = os.environ.get(REGISTRY_ENV)
    return Path(override) if override else BUNDLED_REGISTRY


def _last_good_path():
    home = os.environ.get(HOME_ENV)
    base = Path(home) if home else Path.home() / ".codex-bridge"
    return base / LAST_GOOD_NAME


def _fail(message):
    raise RegistryError(message)


def _bounded_json(value, where="registry", depth=0, counter=None):
    """Validate JSON shape/size and reject credential-bearing field names."""
    if counter is None:
        counter = [0]
    counter[0] += 1
    if counter[0] > MAX_NODES:
        _fail("%s exceeds %d JSON nodes" % (where, MAX_NODES))
    if depth > MAX_DEPTH:
        _fail("%s exceeds JSON depth %d" % (where, MAX_DEPTH))
    if value is None or isinstance(value, (bool, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            _fail("%s contains a non-finite number" % where)
        return
    if isinstance(value, str):
        if len(value) > MAX_STRING:
            _fail("%s contains a string longer than %d characters" %
                  (where, MAX_STRING))
        return
    if isinstance(value, list):
        if len(value) > MAX_MODELS * 4:
            _fail("%s contains an oversized list" % where)
        for item in value:
            _bounded_json(item, where, depth + 1, counter)
        return
    if isinstance(value, dict):
        if len(value) > 512:
            _fail("%s contains an oversized object" % where)
        for key, item in value.items():
            if not isinstance(key, str) or not key or len(key) > 128:
                _fail("%s contains an invalid field name" % where)
            normalized = key.lower().replace("-", "_")
            if normalized in _SECRET_KEYS or normalized.endswith("_token"):
                _fail("%s contains forbidden secret field %r" % (where, key))
            _bounded_json(item, "%s.%s" % (where, key), depth + 1, counter)
        return
    _fail("%s contains non-JSON value %r" % (where, type(value).__name__))


def _string(value, where, allow_empty=False, limit=256):
    if not isinstance(value, str):
        _fail("%s must be a string" % where)
    if (not allow_empty and not value) or len(value) > limit:
        _fail("%s has invalid length" % where)
    return value


def _date(value, where, allow_empty=True):
    _string(value, where, allow_empty=allow_empty, limit=10)
    if value:
        if not _DATE_RE.fullmatch(value):
            _fail("%s must be YYYY-MM-DD" % where)
        try:
            time.strptime(value, "%Y-%m-%d")
        except ValueError:
            _fail("%s must be a real calendar date" % where)


def _alias(value, where):
    value = _string(value, where, limit=160)
    if not _ALIAS_RE.fullmatch(value) or value.count("[1m]") > 1:
        _fail("%s has invalid alias syntax" % where)
    return value


def _rate_row(row, where):
    if not isinstance(row, dict):
        _fail("%s must be an object" % where)
    for field in _RATE_FIELDS:
        value = row.get(field)
        if (not isinstance(value, (int, float)) or isinstance(value, bool)
                or not math.isfinite(value) or value < 0):
            _fail("%s.%s must be a finite nonnegative number" % (where, field))
    extra = set(row) - set(_RATE_FIELDS)
    if extra:
        _fail("%s has unsupported fields: %s" % (where, ", ".join(sorted(extra))))


def validate_pricing(row):
    """Validate and defensively copy a flat or time-banded price record."""
    if row is None:
        return None
    if not isinstance(row, dict):
        _fail("pricing must be an object or null")
    kind = row.get("kind")
    if kind == "flat":
        _rate_row(row.get("rates"), "pricing.rates")
        allowed = {"kind", "rates", "checked_at", "source"}
    elif kind == "time":
        _rate_row(row.get("peak"), "pricing.peak")
        _rate_row(row.get("off_peak"), "pricing.off_peak")
        hours = row.get("peak_hours_utc")
        if not isinstance(hours, list) or not hours:
            _fail("pricing.peak_hours_utc must be a non-empty list")
        previous = -1
        for index, band in enumerate(hours):
            if (not isinstance(band, list) or len(band) != 2
                    or any(not isinstance(v, int) or isinstance(v, bool) for v in band)):
                _fail("pricing.peak_hours_utc[%d] must be [start,end] integers" % index)
            start, end = band
            if not (0 <= start < end <= 24) or start < previous:
                _fail("pricing peak windows must be ordered UTC ranges")
            previous = end
        if not isinstance(row.get("weekdays_only"), bool):
            _fail("pricing.weekdays_only must be boolean")
        allowed = {"kind", "peak", "off_peak", "peak_hours_utc",
                   "weekdays_only", "checked_at", "source"}
    else:
        _fail("pricing.kind must be 'flat' or 'time'")
    _date(row.get("checked_at", ""), "pricing.checked_at")
    if "source" in row:
        _string(row["source"], "pricing.source", limit=512)
    extra = set(row) - allowed
    if extra:
        _fail("pricing has unsupported fields: %s" % ", ".join(sorted(extra)))
    return copy.deepcopy(row)


def wallet_kind(provider, record=None):
    """Which wallet a row bills against: ``firstparty`` or ``aggregator``.

    A row may override its provider's default with ``wallet_kind``; validation
    rejects any other value, so an override read here is already one of the two.
    """
    if isinstance(record, dict):
        override = record.get("wallet_kind")
        if isinstance(override, str) and override:
            return override
    return PROVIDER_WALLET_KIND.get(provider, DEFAULT_WALLET_KIND)


def _validate_serves(record, where):
    """The logical alias a resale row may serve traffic for.

    ``serves`` is only meaningful on an aggregator row: a first-party model is
    already reachable under its own name, so declaring that it "serves" another
    alias would hide a real identity behind a made-up one.
    """
    serves = record.get("serves")
    if not isinstance(serves, dict):
        _fail("%s.serves must be an object" % where)
    _alias(serves.get("alias"), where + ".serves.alias")
    rank = serves.get("rank")
    if not isinstance(rank, int) or isinstance(rank, bool) or rank < 0:
        _fail("%s.serves.rank must be a nonnegative integer" % where)
    if "allow_class_up" in serves and not isinstance(
            serves["allow_class_up"], bool):
        _fail("%s.serves.allow_class_up must be boolean" % where)
    extra = set(serves) - {"alias", "rank", "allow_class_up"}
    if extra:
        _fail("%s.serves has unsupported fields: %s" %
              (where, ", ".join(sorted(extra))))


#: Fields a ``redirect`` may carry. Closed on purpose: a redirect says "this
#: row's traffic is served over THERE", not "rewrite that row", so the only
#: thing it names is the destination.
_REDIRECT_FIELDS = frozenset(("to",))
#: The only leg a redirect may point at, and the route prefix its target must
#: spell. A bare id would make the destination depend on which leg happens to
#: claim that spelling later -- the very hijack the leg predicates prevent.
REDIRECT_PROVIDER = "commandcode"
_REDIRECT_PREFIX = "claude-commandcode-"


def _validate_redirect(record, provider, where):
    """``redirect``: serve this row's traffic on another leg's registered row.

    Measured 2026-11-09: the OpenCode ``glm-5.2`` row answered HTTP 400 on
    every probe while CommandCode's ``zai-org/GLM-5.2`` answered 200, and a
    caller naming ``claude-opencode-glm-5.2[1m]`` simply got the 400. The
    owner's rule is that GLM is called through CommandCode first.

    Recording that as a registry fact -- rather than re-pointing the alias --
    keeps every existing spawn and picker row working and keeps the dead row
    addressable, which is what a later "is OpenCode's GLM back?" probe needs.
    It also keeps the decision where the other wallet facts live, so a reader
    sees it without running the proxy.

    Shape checks only: whether ``to`` names a row that exists is checked by
    ``validate_registry`` once every row is known.
    """
    redirect = record.get("redirect")
    if not isinstance(redirect, dict):
        _fail("%s.redirect must be an object" % where)
    extra = set(redirect) - _REDIRECT_FIELDS
    if extra:
        _fail("%s.redirect has unsupported fields: %s" %
              (where, ", ".join(sorted(extra))))
    to = redirect.get("to")
    if not isinstance(to, str) or not to.strip():
        _fail("%s.redirect.to must be a non-empty string" % where)
    _alias(to, where + ".redirect.to")
    if provider != "opencode":
        _fail("%s.redirect is only meaningful on an OpenCode row" % where)
    if not to.lower().startswith(_REDIRECT_PREFIX):
        _fail("%s.redirect.to must be a %s route alias" %
              (where, _REDIRECT_PREFIX))


def redirect_target(record):
    """The CommandCode alias this row's traffic is served over, or ``None``.

    A pure read: the registry is the caller's, no file is touched, and a
    malformed value (which validation has already rejected) can only ever
    answer ``None`` here rather than route somewhere unexpected.
    """
    redirect = record.get("redirect") if isinstance(record, dict) else None
    to = redirect.get("to") if isinstance(redirect, dict) else None
    if not isinstance(to, str):
        return None
    to = to.strip()
    return to or None


def _validate_wallet(record, provider, where):
    if "wallet_kind" in record:
        kind = _string(record["wallet_kind"], where + ".wallet_kind", limit=32)
        if kind not in WALLET_KINDS:
            _fail("%s.wallet_kind must be firstparty or aggregator" % where)
    effective = wallet_kind(provider, record)
    if "wallet_class" in record:
        if effective != "aggregator":
            _fail("%s.wallet_class is only meaningful on an aggregator row"
                  % where)
        value = _string(record["wallet_class"], where + ".wallet_class",
                        limit=32)
        if value not in WALLET_CLASSES:
            _fail("%s.wallet_class must be free or credits" % where)
    if "serves" in record:
        if effective != "aggregator":
            _fail("%s.serves is only meaningful on an aggregator row" % where)
        _validate_serves(record, where)


def _validate_model(record, index):
    where = "models[%d]" % index
    if not isinstance(record, dict):
        _fail("%s must be an object" % where)
    provider = _string(record.get("provider"), where + ".provider", limit=32)
    if provider not in PROVIDERS:
        _fail("%s.provider is unsupported" % where)
    model_id = _string(record.get("id"), where + ".id", limit=128)
    if not _ID_RE.fullmatch(model_id):
        _fail("%s.id has invalid characters" % where)
    if provider == "claude" and (not model_id.startswith("claude-") or
            model_id.startswith(("claude-codex-", "claude-opencode-",
                                 "claude-commandcode-", DOT_ALIAS_PREFIX,
                                 "claude-antigravity-", "claude-opusmax-"))):
        _fail("%s is a cross-provider Claude id" % where)
    if provider == "codex" and not model_id.startswith("gpt-"):
        _fail("%s is a cross-provider Codex id" % where)
    if provider == "dot" and not model_id.startswith("gpt-"):
        _fail("%s is a cross-provider Dot id" % where)
    _string(record.get("display_name"), where + ".display_name", limit=256)
    protocol = _string(record.get("protocol"), where + ".protocol", limit=64)
    if protocol not in _SUPPORTED_PROTOCOLS[provider]:
        _fail("%s.protocol is unsupported for %s" % (where, provider))
    if not isinstance(record.get("exposed"), bool):
        _fail("%s.exposed must be boolean" % where)
    aliases = record.get("aliases", [])
    if not isinstance(aliases, list) or len(aliases) > 64:
        _fail("%s.aliases must be a bounded list" % where)
    for alias in aliases:
        _alias(alias, where + ".aliases[]")
        bare = _alias_key(alias)
        if provider == "claude":
            special = (model_id == "claude-opus-4-6"
                       and bare == "claude-opusmax-4-6")
            reserved = bare.startswith(("claude-codex-", "claude-opencode-",
                                        "claude-commandcode-", DOT_ALIAS_PREFIX,
                                        "claude-antigravity-", "claude-opusmax-"))
            if not bare.startswith("claude-") or (reserved and not special):
                _fail("%s has a cross-provider route alias" % where)
        if provider == "codex" and not (
                bare.startswith("claude-codex-") or bare.startswith("gpt-")):
            _fail("%s has a cross-provider route alias" % where)
        if provider == "dot" and not bare.startswith(DOT_ALIAS_PREFIX):
            _fail("%s has a cross-provider route alias" % where)
        if provider in _ROUTE_PREFIX:
            prefix, label = _ROUTE_PREFIX[provider]
            if not bare.startswith(prefix):
                _fail("%s has a cross-provider route alias" % where)
            if bare != prefix + model_id.lower():
                _fail("%s alias must use its canonical %s route" % (where, label))
    capabilities = record.get("capabilities")
    if not isinstance(capabilities, dict) or len(capabilities) > 32:
        _fail("%s.capabilities must be an object" % where)
    for name, value in capabilities.items():
        _string(name, where + ".capabilities key", limit=64)
        if not (type(value) is bool or value is None or value == "unknown"):
            _fail("%s.capabilities.%s must be bool, null, or unknown" % (where, name))
    context = record.get("context")
    if context is not None:
        if not isinstance(context, dict):
            _fail("%s.context must be an object or null" % where)
        tokens = context.get("window")
        if not isinstance(tokens, int) or isinstance(tokens, bool) or tokens <= 0:
            _fail("%s.context.window must be a positive integer" % where)
        _string(context.get("source"), where + ".context.source", limit=512)
        _date(context.get("checked_at", ""), where + ".context.checked_at")
    validate_pricing(record.get("pricing"))
    disclosure = record.get("disclosure")
    if not isinstance(disclosure, dict):
        _fail("%s.disclosure must be an object" % where)
    for field in ("region_hint", "advisory_note", "advisory_note_stale",
                  "checked_at", "review_by"):
        _string(disclosure.get(field, ""), where + ".disclosure." + field,
                allow_empty=True, limit=MAX_STRING if "note" in field else 64)
    _date(disclosure.get("checked_at", ""), where + ".disclosure.checked_at")
    _date(disclosure.get("review_by", ""), where + ".disclosure.review_by")
    for field in ("requires_ack", "volatile_gate"):
        if not isinstance(disclosure.get(field), bool):
            _fail("%s.disclosure.%s must be boolean" % (where, field))
    _validate_wallet(record, provider, where)
    if "opencode_endpoint" in record:
        if provider != "opencode" or record["opencode_endpoint"] not in ("go", "free"):
            _fail("%s.opencode_endpoint must be go or free on OpenCode" % where)
        if record["opencode_endpoint"] == "free" and protocol != "openai-chat-completions":
            _fail("%s free endpoint requires openai-chat-completions" % where)
        # The public relay carries no account key, so its rows are billed free.
        if record["opencode_endpoint"] == "free" and record.get("wallet_class") != "free":
            _fail("%s free endpoint requires wallet_class free" % where)
    if "native_agent" in record:
        if provider != "opencode" or type(record["native_agent"]) is not bool:
            _fail("%s.native_agent must be boolean on OpenCode" % where)
    if "upstream_id" in record:
        # The gateway's own name when it renamed a model under a registered id
        # (Go, 2026-11-01: deepseek-flash -> deepseek-ai/deepseek-v4.1-flash-1017).
        if provider != "opencode":
            _fail("%s.upstream_id is only for OpenCode" % where)
        _string(record["upstream_id"], where + ".upstream_id", limit=128)
    if "redirect" in record:
        _validate_redirect(record, provider, where)


def _alias_key(alias):
    return _1M_RE.sub("", alias).strip().lower()


def validate_registry(data):
    """Validate a complete registry and return a defensive deep copy."""
    _bounded_json(data)
    if not isinstance(data, dict):
        _fail("registry must be an object")
    if data.get("schema") != SCHEMA_VERSION:
        _fail("registry.schema must be %d" % SCHEMA_VERSION)
    records = data.get("models")
    roles = data.get("roles")
    if not isinstance(records, list) or len(records) > MAX_MODELS:
        _fail("registry.models must be a bounded list")
    if not isinstance(roles, dict):
        _fail("registry.roles must be an object")
    seen = set()
    aliases = {}
    for index, record in enumerate(records):
        _validate_model(record, index)
        identity = (record["provider"], record["id"])
        if identity in seen:
            _fail("duplicate model identity %s/%s" % identity)
        seen.add(identity)
        # Bare Claude/Codex ids are already routable; aliases cannot rebind them.
        # OpenCode wire ids require a provider prefix and may overlap other legs.
        if record["provider"] in ("claude", "codex"):
            aliases[_alias_key(record["id"])] = identity
    for record in records:
        identity = (record["provider"], record["id"])
        for alias in record.get("aliases", []):
            key = _alias_key(alias)
            if key in aliases and aliases[key] != identity:
                _fail("alias collision for %r" % alias)
            aliases[key] = identity
    if set(roles) != ROLE_NAMES:
        missing = sorted(ROLE_NAMES - set(roles))
        extra = sorted(set(roles) - ROLE_NAMES)
        _fail("registry.roles mismatch (missing=%s extra=%s)" % (missing, extra))
    for name, binding in roles.items():
        if not isinstance(binding, dict):
            _fail("roles.%s must be an object" % name)
        provider = binding.get("provider")
        model_id = binding.get("model")
        if provider != _ROLE_PROVIDER[name]:
            _fail("roles.%s must bind provider %s" %
                  (name, _ROLE_PROVIDER[name]))
        if provider not in PROVIDERS or (provider, model_id) not in seen:
            _fail("roles.%s references an unknown or cross-provider model" % name)
        if "alias" not in binding:
            _fail("roles.%s requires an alias" % name)
        alias = _alias(binding["alias"], "roles.%s.alias" % name)
        key = _alias_key(alias)
        identity = (provider, model_id)
        if key in aliases and aliases[key] != identity:
            _fail("alias collision for role %s" % name)
        if key not in aliases:
            # Role-only aliases still must spell the bound wire id. Effort
            # suffixes are allowed only when the binding declares that tier.
            expected = model_id.lower()
            if provider == "opencode" and key.startswith("claude-opencode-"):
                resolved = key[len("claude-opencode-"):]
            elif provider == "codex" and key.startswith("claude-codex-"):
                resolved = "gpt-" + key[len("claude-codex-"):]
            else:
                resolved = key
            effort = binding.get("effort")
            if effort and resolved.endswith("-" + str(effort).lower()):
                resolved = resolved[:-(len(str(effort)) + 1)]
            if resolved != expected:
                _fail("roles.%s alias does not resolve to its model" % name)
        aliases[key] = identity
        if "effort" in binding and binding["effort"] is not None:
            effort = _string(binding["effort"], "roles.%s.effort" % name,
                             limit=16)
            if effort not in ("minimal", "low", "medium", "high", "xhigh", "max"):
                _fail("roles.%s.effort is unsupported" % name)
        extra = set(binding) - {"provider", "model", "alias", "effort"}
        if extra:
            _fail("roles.%s has unsupported fields: %s" %
                  (name, ", ".join(sorted(extra))))
    # A redirect's destination has to be a row this same registry carries.
    # Checked here, not in ``_validate_redirect``, because that runs one row at
    # a time and a typo must fail the registry LOAD rather than one live turn.
    #
    # Matched on the LOWERCASED id: a resale route alias is spelled
    # ``prefix + id.lower()`` (enforced above), while the CommandCode catalog's
    # own ids carry capitals (``zai-org/GLM-5.2``). Comparing the two spellings
    # raw would reject every correctly-spelled redirect.
    redirect_ids = {record["id"].lower() for record in records
                    if record["provider"] == REDIRECT_PROVIDER}
    for record in records:
        to = redirect_target(record)
        if to is None:
            continue
        target_id = to[len(_REDIRECT_PREFIX):] if to.lower().startswith(
            _REDIRECT_PREFIX) else None
        if target_id is None or target_id not in redirect_ids:
            _fail("models[%r].redirect.to names an unregistered %s row: %r"
                  % (record.get("id"), REDIRECT_PROVIDER, to))
    # Logical aliases may share rows, but may not shadow explicit model or
    # role aliases. Check only after role-only aliases have joined the map.
    logical_spellings = {}
    for record in records:
        serves = record.get("serves")
        if isinstance(serves, dict) and isinstance(serves.get("alias"), str):
            alias = serves["alias"]
            key = _alias_key(alias)
            if key in aliases:
                _fail("serves alias collides with a model or role alias: %r" % alias)
            if key in logical_spellings and logical_spellings[key] != alias:
                _fail("logical alias collision for %r and %r" %
                      (logical_spellings[key], alias))
            logical_spellings[key] = alias
    for family in ("opus", "sonnet", "fable", "haiku"):
        binding = roles["claude.%s_pin" % family]
        if (not binding["model"].startswith("claude-%s-" % family)
                or "[1m]" not in binding.get("alias", "").lower()):
            _fail("claude.%s_pin must bind its family with [1m]" % family)
    if roles["claude.session"] != roles["claude.fable_pin"]:
        _fail("claude.session must equal claude.fable_pin")
    return copy.deepcopy(data)


@lru_cache(maxsize=4)
def _validated_text(path, mtime_ns, size, ctime_ns):
    # Parsing the cached text gives each caller an independent editable tree.
    raw = path.read_text(encoding="utf-8-sig")
    validate_registry(json.loads(raw))
    return raw


def _read_validated(path):
    path = Path(path).absolute()
    try:
        stat = path.stat()
        if stat.st_size > MAX_FILE_BYTES:
            _fail("registry file exceeds %d bytes: %s" % (MAX_FILE_BYTES, path))
        return json.loads(_validated_text(path, stat.st_mtime_ns, stat.st_size, stat.st_ctime_ns))
    except RegistryError:
        raise
    except (OSError, ValueError) as exc:
        _fail("cannot read registry %s: %s" % (path, exc))


def load_registry(path=None):
    """Load authority, falling back to last-good with an observable warning."""
    authority = _registry_path(path)
    try:
        return _read_validated(authority)
    except RegistryError as authority_error:
        fallback = _last_good_path()
        try:
            data = _read_validated(fallback)
            origin = data.pop("_cache_authority", None)
            if origin != os.path.normcase(str(authority.resolve())):
                _fail("last-good belongs to a different authority")
        except RegistryError as fallback_error:
            _fail("authoritative registry failed (%s); last-good failed (%s)" %
                  (authority_error, fallback_error))
        warnings.warn(
            "authoritative registry %s failed; using last-good %s: %s" %
            (authority, fallback, authority_error),
            RegistryFallbackWarning, stacklevel=2)
        return data


def model(provider, id):
    for record in load_registry()["models"]:
        if record["provider"] == provider and record["id"] == id:
            return copy.deepcopy(record)
    return None


def models(provider):
    if provider not in PROVIDERS:
        _fail("unsupported provider %r" % provider)
    return [copy.deepcopy(record) for record in load_registry()["models"]
            if record["provider"] == provider]


def logical_aliases(registry=None):
    """{serves.alias: [record, ...]} of the rows that may serve each alias.

    Candidates are ordered by ``serves.rank`` and then by declaration order in
    ``registry["models"]`` — never by a balance, a price, or anything else that
    moves, so the same registry always produces the same candidate order.
    """
    data = load_registry() if registry is None else registry
    records = data.get("models") if isinstance(data, dict) else None
    if not isinstance(records, list):
        _fail("registry.models must be a bounded list")
    grouped = {}
    for order, record in enumerate(records):
        if not isinstance(record, dict):
            continue
        serves = record.get("serves")
        if not isinstance(serves, dict):
            continue
        alias = serves.get("alias")
        if not isinstance(alias, str) or not alias:
            continue
        rank = serves.get("rank")
        rank = rank if isinstance(rank, int) and not isinstance(rank, bool) else 0
        grouped.setdefault(alias, []).append((rank, order, record))
    result = {}
    for alias, rows in grouped.items():
        rows.sort(key=lambda item: (item[0], item[1]))
        result[alias] = [copy.deepcopy(record) for _, _, record in rows]
    return result


def role(name):
    if name not in ROLE_NAMES:
        _fail("unknown role %r" % name)
    return copy.deepcopy(load_registry()["roles"][name])


def _canonical_bytes(data):
    return (json.dumps(data, ensure_ascii=False, sort_keys=True,
                       indent=2, separators=(",", ": ")) + "\n").encode("utf-8")


def _atomic_bytes(path, payload):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                                     dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


class _FileLock:
    def __init__(self, path):
        self.path = Path(str(path) + ".lock")
        self.handle = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, "a+b")
        if self.handle.tell() == 0:
            self.handle.write(b"0")
            self.handle.flush()
        deadline = time.monotonic() + LOCK_TIMEOUT_S
        while True:
            try:
                self.handle.seek(0)
                if os.name == "nt":
                    msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:  # pragma: no cover - exercised on Unix CI
                    fcntl.flock(self.handle.fileno(),
                                fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except (OSError, BlockingIOError):
                if time.monotonic() >= deadline:
                    self.handle.close()
                    self.handle = None
                    _fail("timed out waiting for registry lock %s" % self.path)
                time.sleep(0.05)

    def __exit__(self, exc_type, exc, tb):
        if self.handle is None:
            return
        try:
            self.handle.seek(0)
            if os.name == "nt":
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:  # pragma: no cover - exercised on Unix CI
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.handle.close()
            self.handle = None


def _commit(data, path):
    validated = validate_registry(data)
    payload = _canonical_bytes(validated)
    authority = _registry_path(path)
    last_good = _last_good_path()
    old_authority = authority.read_bytes() if authority.exists() else None
    old_last_good = last_good.read_bytes() if last_good.exists() else None
    try:
        _atomic_bytes(authority, payload)
        snapshot = copy.deepcopy(validated)
        snapshot["_cache_authority"] = os.path.normcase(str(authority.resolve()))
        _atomic_bytes(last_good, _canonical_bytes(snapshot))
    except Exception as exc:
        try:
            if old_authority is None:
                authority.unlink(missing_ok=True)
            else:
                _atomic_bytes(authority, old_authority)
            if old_last_good is None:
                last_good.unlink(missing_ok=True)
            else:
                _atomic_bytes(last_good, old_last_good)
        except Exception as rollback_error:
            _fail("registry update failed (%s); rollback failed (%s)" %
                  (exc, rollback_error))
        _fail("registry update failed: %s" % exc)
    return copy.deepcopy(validated)


def update_model(record, path=None, *, replace=False):
    """Merge explicit fields, or replace a complete record; never change roles.

    Onboarding uses replacement so omitted optional fields retain the defaults
    that were validated and probed, rather than inheriting old routing data.
    """
    if not isinstance(record, dict):
        _fail("model update must be an object")
    provider = record.get("provider")
    model_id = record.get("id")
    authority = _registry_path(path)
    with _FileLock(authority):
        # Mutations never consume recovery data: a corrupt authority must be
        # repaired explicitly, not silently overwritten from last-good.
        data = _read_validated(authority)
        updated = False
        for index, current in enumerate(data["models"]):
            if current.get("provider") == provider and current.get("id") == model_id:
                merged = {} if replace else copy.deepcopy(current)
                merged.update(copy.deepcopy(record))
                data["models"][index] = merged
                updated = True
                break
        if not updated:
            data["models"].append(copy.deepcopy(record))
        return _commit(data, authority)


def update_roles(bindings, path=None):
    """Atomically replace an explicit bounded set of manual role bindings."""
    if not isinstance(bindings, dict) or not bindings or len(bindings) > len(ROLE_NAMES):
        _fail("role updates must be a non-empty bounded object")
    unknown = set(bindings) - ROLE_NAMES
    if unknown:
        _fail("unknown roles: %s" % ", ".join(sorted(unknown)))
    if any(not isinstance(binding, dict) for binding in bindings.values()):
        _fail("each role binding must be an object")
    authority = _registry_path(path)
    with _FileLock(authority):
        # Mutations never consume recovery data: a corrupt authority must be
        # repaired explicitly, not silently overwritten from last-good.
        data = _read_validated(authority)
        for name, binding in bindings.items():
            data["roles"][name] = copy.deepcopy(binding)
        return _commit(data, authority)


def update_role(name, binding, path=None):
    """Explicitly replace one manual role binding; never changes model data."""
    return update_roles({name: binding}, path=path)


__all__ = [
    "REDIRECT_PROVIDER", "RegistryError", "RegistryFallbackWarning",
    "load_registry", "logical_aliases", "model", "models", "redirect_target",
    "role", "update_model", "update_role", "update_roles", "validate_pricing",
    "validate_registry", "wallet_kind",
]
