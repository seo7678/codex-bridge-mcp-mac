#!/usr/bin/env python3
"""Ownership-safe Claude Code settings switch for codex-bridge.

The switch is intentionally testable through ``CLAUDE_CONFIG_DIR`` and never
repairs or replaces an existing malformed settings file.  ``off`` also moves a
bridge-only model alias back to a real Anthropic model because direct Anthropic
sessions cannot resolve bridge-only aliases.
"""
import json
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

import claude_native
from atomic_json import atomic_write_json
from model_registry import load_registry


BRIDGE_URL = "http://127.0.0.1:4141"
CLAUDE_PIN_ROLES = (
    ("ANTHROPIC_DEFAULT_OPUS_MODEL", "claude.opus_pin"),
    ("ANTHROPIC_DEFAULT_SONNET_MODEL", "claude.sonnet_pin"),
    ("ANTHROPIC_DEFAULT_FABLE_MODEL", "claude.fable_pin"),
    ("ANTHROPIC_DEFAULT_HAIKU_MODEL", "claude.haiku_pin"),
)


def registry_claude_values():
    """Read all Claude settings roles from one validated registry snapshot."""
    roles = load_registry()["roles"]
    return {
        "direct": roles["claude.direct"]["alias"],
        "session": roles["claude.session"]["alias"],
        "pins": {env_key: roles[role_name]["alias"]
                 for env_key, role_name in CLAUDE_PIN_ROLES},
    }


def effective_claude_values(native=None):
    """Registry values with every newer generation Claude Code itself shows
    applied (owner rule 2026-10-09: a new Claude model appears the moment
    Claude Code knows it; the bridge only adds -- see claude_native)."""
    values = registry_claude_values()
    native = claude_native.load_native() if native is None else native
    pins = claude_native.overlay_pins(values["pins"], native)
    fable_key = "ANTHROPIC_DEFAULT_FABLE_MODEL"
    # The session seed is the fable alias's generation (registry validator:
    # claude.session == claude.fable_pin), so it moves with that pin.
    if values["session"] == values["pins"].get(fable_key):
        values["session"] = pins[fable_key]
    values["pins"] = pins
    return values


_CLAUDE_VALUES = effective_claude_values()
# Canonical direct-Claude fallback when ``off`` clears a bridge-only alias.
# The concrete model is a manual registry role; the machine-local override keeps
# its established precedence.
DIRECT_MODEL = os.environ.get(
    "CODEX_BRIDGE_DIRECT_MODEL", _CLAUDE_VALUES["direct"])
# Owner's standing session default: Fable 5.2 with 1M context (the ``fable``
# alias's current generation, owner rule since 2026-07-28; the Fable 5 value
# written here on 2026-09-05 was a one-day A/B, not the default). ``on`` writes
# it, so every machine that turns the bridge on inherits it with no extra
# command. This only decides which model is SELECTED; which rows the picker
# shows is decided by gateway discovery (proxy.LEGACY_CLAUDE_PICKER_MODELS +
# the picker cache).
#
# The value must be the EXACT id the picker's Fable row writes
# (``claude-fable-5-2[1m]``, see additionalModelOptionsCache in ~/.claude.json),
# not just the same family. History (Fable 5.1): Claude Code 2.1.26x restores a resumed session's
# model from the transcript's last assistant message, which carries the bare id
# the API returned (``claude-fable-5-1``), and re-appends ``[1m]`` ONLY when
# settings.json ``model`` is that same bare id + ``[1m]``. Any other value there
# (another family, or Fable 5) makes every reloaded Fable 5.1 session come back
# as bare ``claude-fable-5-1`` = 200K context (measured 2026-09-05 with isolated
# CLAUDE_CONFIG_DIR resumes; a VS Code reload is exactly such a resume).
#
# Deliberately applied in ``switch`` and NOT in ``apply_mode``: the watchdog's
# repair path shares apply_mode, and forcing the model there would undo a /model
# pick seconds after the user made it. ``on`` is explicit; repair is not.
# Set CODEX_BRIDGE_DEFAULT_MODEL to "" to opt a machine out.
DEFAULT_SESSION_MODEL = os.environ.get(
    "CODEX_BRIDGE_DEFAULT_MODEL", _CLAUDE_VALUES["session"])
# DO NOT put models in ``availableModels`` to get lineup rows. It does add a row
# per id, but it is an ENFORCING allowlist: the lineup builder ends in a filter
# that drops every row the list does not permit, so naming four legacy Opus ids
# there collapsed the whole picker to those four (2b0cc11, reverted here). The
# routing probe that cleared it only proved ``--model <id>`` still answers --
# explicit ids bypass the picker entirely, so it never touched the failure.
# Machines that took 2b0cc11 carry that list in settings.json; ``on`` removes it.
BROKEN_LINEUP_MODELS = [
    "claude-opus-4-8",
    "claude-opus-4-8[1m]",
    "claude-opus-4-6",
    "claude-opus-4-6[1m]",
]
# 1M-only Claude (owner rule 2026-09-05: "a non-1M Claude model has no use").
# Claude Code resolves the ``opus`` / ``sonnet`` / ``fable`` aliases through
# ANTHROPIC_DEFAULT_<FAMILY>_MODEL, verbatim. Pinning each to the current
# generation's ``[1m]`` id does three things at once (all measured headless on
# claude.exe 2.1.261, 2026-09-05):
#   * every alias resolves to a 1M id -- ``--model opus`` / ``Agent(model:
#     "opus")`` gave bare ``claude-opus-5`` (200K) before, ``claude-opus-5[1m]``
#     after; the picker's bare ``sonnet`` row now resolves to
#     ``claude-sonnet-5[1m]``, so no selectable Claude row is non-1M any more
#     (Haiku 4.5 had no 1M variant; Haiku 5.5 does, and ``haiku`` is pinned
#     to ``claude-haiku-5-5[1m]`` since 2026-10-08 -- claude.exe 2.1.284 still
#     resolved the bare alias to Haiku 4.5 at 200K);
#   * the lineup itself does not change (22 rows, 13 gateway rows intact, no
#     "Custom ... model" relabel) -- under a subscription login these env vars
#     draw no row, they only re-point the alias;
#   * Claude Code SKIPS its resume model restore whenever any of these env vars
#     is set (``wxe()`` in the resume path), so a VS Code reload can no longer
#     bring a session back on the transcript's bare id: measured -- Fable 5.1
#     session + settings ``claude-opus-5[1m]`` resumed as ``claude-opus-5[1m]``
#     with the pins, as bare ``claude-fable-5-1`` (200K) without them.
# The bare-id/200K and resume observations above are 2.1.261 history, not a
# universal rule for current native Claude ids. Since 2.1.285, recognized
# native 1M models (Opus 4.7+, Sonnet 5+, Fable) retain their native window
# behind a custom base URL without [1m]. Unknown bridge aliases still need
# the marker on the 2.1.292 floor and 2.1.321; keep concrete generation pins
# and provider-specific context guards, not just the historical 200K rationale.
# Concrete ids do not move by themselves, and a stale pin HIDES the new model
# (sonnet pinned to Sonnet 5 dropped the Sonnet 5.5 row, 2026-10-09). So the
# registry pin is only the floor: claude_native records Claude Code's own
# unpinned lineup (bridge-on, and the watchdog whenever the Claude Code binary
# changes) and a newer native generation with a 1M row wins here.
ONE_M_ALIAS_PINS = _CLAUDE_VALUES["pins"]
# Env slots the bridge once used for picker rows, now RETIRED: ``on`` and the
# watchdog strip them, and their presence makes settings unhealthy. Legacy
# Claude rows (Fable 5 / Opus 4.8 / Opus 4.6) ride gateway discovery instead --
# proxy.LEGACY_CLAUDE_PICKER_MODELS, written into the picker cache by
# write-picker-cache.py (owner 2026-09-05).
#
# Why (claude.exe 2.1.259/2.1.261 lineup builder, decoded 2026-09-05):
#   * ANTHROPIC_DEFAULT_FABLE_MODEL never produced a row on this install. The
#     builder's subscriber branch (claude.ai OAuth) does not draw that row at
#     all -- only the API-key and 3P branches do. Under a subscription the env
#     var just re-points the ``fable`` alias, so the Fable 5 row people saw was
#     the picker's "currently selected model" insert, which vanishes as soon as
#     anything else is picked (the one-way trap). That alias re-pointing is
#     exactly what ONE_M_ALIAS_PINS now uses it for; only the NAME/DESCRIPTION
#     companions stay retired (they label a row that is never drawn).
#   * ANTHROPIC_CUSTOM_MODEL_OPTION does draw one row, but a gateway-discovery
#     row for the same id is deduplicated against it, so it buys nothing once
#     the id is advertised -- and it is a single slot for a three-model roster.
#   * ``availableModels`` adds rows but is the enforcing allowlist that
#     collapsed the picker in 2b0cc11 (see above).
STRIPPED_ENV_KEYS = (
    "ANTHROPIC_DEFAULT_FABLE_MODEL_NAME",
    "ANTHROPIC_DEFAULT_FABLE_MODEL_DESCRIPTION",
    "ANTHROPIC_CUSTOM_MODEL_OPTION",
    "ANTHROPIC_CUSTOM_MODEL_OPTION_NAME",
    "ANTHROPIC_CUSTOM_MODEL_OPTION_DESCRIPTION",
)
# Tool search (owner 2026-10-03). Through a custom ANTHROPIC_BASE_URL Claude
# Code loads every tool schema up front on every turn (no ToolSearch, no
# defer_loading); this flag restores deferral: a main-session first request
# fell 189KB -> 127KB and an unlisted Codex worker 140.9KB -> 98.8KB in capture
# (claude 2.1.284, 2026-10-03). The translated legs handle the deferral wire
# shapes in backends/tool_search.py.
# Subagent cache TTL (owner 2026-10-03). On a subscription Claude Code gives
# the main conversation a 1h cache but subagents 5m; subagents idling 6-15 min
# on long commands rewrote their whole context ~950M tokens/week. Seeded as the
# env form so every machine running bridge-on gets it, not only one settings.json.
COST_ENV = {"ENABLE_TOOL_SEARCH": "true",
            "CLAUDE_CODE_SUBAGENT_PROMPT_CACHE_TTL": "1h"}
# Desktop bridge-model picker (owner 2026-10-19). Standard-mode Desktop fills its
# Code dropdown from claude.ai's catalog alone and no plugin can reach that
# widget, so the bridge-models mod draws a lane picker in the Desktop footer.
# The settings env reaches the Desktop Code tab's local session too, so the
# plugin dir rides here; any dirs the owner listed stay ahead of it.
PLUGIN_DIRS_KEY = "CLAUDE_CODE_PLUGIN_DIRS"
BRIDGE_MODS_DIR = Path(__file__).resolve().parent / "claude" / "mods" / "bridge-models"
BRIDGE_ENV_KEYS = (
    "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY",
) + tuple(ONE_M_ALIAS_PINS) + tuple(COST_ENV) + STRIPPED_ENV_KEYS + (PLUGIN_DIRS_KEY,)
# Keys an ownership sidecar written before the sidecar recorded its key set
# could have snapshotted. A managed key outside this set (or outside a newer
# sidecar's ``keys``) was never captured, so ``on`` snapshots it before the
# first write -- otherwise ``off`` would delete a value the owner had set.
_LEGACY_SIDECAR_KEYS = frozenset(BRIDGE_ENV_KEYS) - frozenset(COST_ENV) - {PLUGIN_DIRS_KEY}
# Every non-Anthropic model family the bridge routes. api.anthropic.com serves
# only ``claude-*`` catalog models, so any of these left in ``model`` when the
# bridge is off would 404 -- ``off`` therefore resets them to a real Anthropic
# model. Bare ``claude-sonnet-*`` / ``claude-opus-*`` are deliberately NOT here:
# they are ambiguous with real Anthropic models, and the bridge only ever routes
# them via the ``claude-antigravity-`` alias prefix (which IS covered).
BRIDGE_MODEL_PREFIXES = (
    "claude-codex-", "claude-antigravity-", "antigravity-", "gpt-", "gemini-",
    "claude-opusmax-", "claude-opencode-", "claude-commandcode-",
)
LOCK_NAME = "codex-bridge-settings.lock"
STATE_NAME = "codex-bridge-settings-state.json"


def settings_path():
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    root = Path(config_dir).expanduser() if config_dir else Path.home() / ".claude"
    return root / "settings.json"


def owner_settings_path(settings=None):
    """Ownership sidecar co-located with settings.json (so a test's isolated
    ``CLAUDE_CONFIG_DIR`` isolates the sidecar too, and we never touch the real
    developer sidecar). Records the exact pre-bridge value of every managed env
    key captured at the first ``on``, so ``off`` restores those values instead
    of blindly deleting the user's corporate gateway config."""
    base = Path(settings) if settings is not None else settings_path()
    return base.parent / "codex-bridge-settings-owner.json"


def settings_lock_path(settings=None):
    """Return the cross-process lock shared by on/off and watchdog repair."""
    base = Path(settings) if settings is not None else settings_path()
    return base.parent / LOCK_NAME


def settings_state_path(settings=None):
    """Return the minimal last-known-good state used for partial-write repair."""
    base = Path(settings) if settings is not None else settings_path()
    return base.parent / STATE_NAME


@contextmanager
def settings_lock(path):
    """Serialize settings mutations across bridge-on/off and watchdog repair.

    Claude's UI can rewrite ``settings.json`` while the bridge is running. The
    lock does not control that external writer, but it makes the bridge's own
    repair and explicit off switch deterministic: an off operation can never be
    followed by a stale in-flight repair that silently turns the bridge on again.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("a+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell() == 0:
            stream.write(b"\0")
            stream.flush()
        stream.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def read_settings(path):
    """Return a settings object; missing is empty, existing invalid is an error."""
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8-sig") as stream:
            value = json.load(stream)
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError("settings.json is malformed - fix or remove it") from exc
    if not isinstance(value, dict):
        raise ValueError("settings.json is not a JSON object - fix or remove it")
    return value


def read_owner(path):
    """Read the ownership sidecar; any problem (missing / unreadable / malformed
    / non-object) yields ``None`` so ``off`` safely falls back to deleting the
    bridge-added keys rather than restoring a corrupt snapshot."""
    p = Path(path)
    if not p.exists():
        return None
    try:
        with p.open("r", encoding="utf-8-sig") as stream:
            value = json.load(stream)
    except (OSError, UnicodeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def capture_owner(settings):
    """Snapshot the pre-bridge value of every managed env key that is currently
    present. Absent keys are recorded by omission -> ``off`` deletes them (they
    were added by the bridge). Only these keys are stored; nothing else."""
    raw_env = settings.get("env") if isinstance(settings, dict) else None
    env = raw_env if isinstance(raw_env, dict) else {}
    owner = {"env": {k: env[k] for k in BRIDGE_ENV_KEYS if k in env},
             "keys": list(BRIDGE_ENV_KEYS)}
    if isinstance(settings, dict) and "availableModels" in settings:
        owner["availableModels"] = settings["availableModels"]
    return owner


def adopt_new_keys(owner, settings):
    """Extend an existing ownership sidecar to keys the bridge started managing
    after it was captured. Such a key's current value predates the bridge
    touching it, so it is the owner's value and ``off`` must restore it.
    Returns a new owner dict, or ``None`` when nothing changed."""
    if not isinstance(owner, dict):
        return None
    recorded = owner.get("keys")
    known = (set(recorded) if isinstance(recorded, list)
             else set(_LEGACY_SIDECAR_KEYS))
    missing = [k for k in BRIDGE_ENV_KEYS if k not in known]
    if not missing:
        return None
    raw_env = settings.get("env") if isinstance(settings, dict) else None
    env = raw_env if isinstance(raw_env, dict) else {}
    snap_raw = owner.get("env")
    snapshot = dict(snap_raw) if isinstance(snap_raw, dict) else {}
    for key in missing:
        if key in env:
            snapshot[key] = env[key]
    adopted = dict(owner)
    adopted["env"] = snapshot
    adopted["keys"] = sorted(known | set(BRIDGE_ENV_KEYS))
    return adopted


def capture_runtime_state(settings):
    """Capture only the selected model; an empty object means Default."""
    model = settings.get("model") if isinstance(settings, dict) else None
    return {"model": model} if isinstance(model, str) and model else {}


def _bridge_env_is_healthy(settings):
    raw_env = settings.get("env") if isinstance(settings, dict) else None
    env = raw_env if isinstance(raw_env, dict) else {}
    models = settings.get("availableModels") if isinstance(settings, dict) else None
    return (
        env.get("ANTHROPIC_BASE_URL") == BRIDGE_URL
        and env.get("CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY") == "1"
        # The 1M alias pins are part of the contract: a missing or edited pin
        # would let an alias resolve to a 200K id again (and re-enable the
        # bare-id resume restore), so the watchdog restores it.
        and all(env.get(key) == value for key, value in ONE_M_ALIAS_PINS.items())
        and all(env.get(key) == value for key, value in COST_ENV.items())
        # A retired picker slot left behind (an older bridge build, or a hand
        # edit) is unhealthy: the watchdog strips it so the row set stays the
        # one gateway discovery defines.
        and not any(key in env for key in STRIPPED_ENV_KEYS)
        and models != BROKEN_LINEUP_MODELS
        # Picker mode switched on or off since the last write: the mod listing
        # follows it, so the watchdog adds or drops the footer mod.
        and (_with_bridge_mods(env.get(PLUGIN_DIRS_KEY)) or None) == (env.get(PLUGIN_DIRS_KEY) or None)
    )


def _is_bridge_model(model):
    return isinstance(model, str) and model.lower().startswith(BRIDGE_MODEL_PREFIXES)


def _picker_mode_on():
    """Desktop picker mode puts the bridge rows in Desktop's own dropdown, so
    the footer mod is redundant there -- and not free: its ``turn.step`` hook
    passes every streamed delta of every main-loop request, CLI included
    (measured 2026-10-21: 4,295 deltas took Claude Code 20-55 s with the mod,
    0.4 s without; 45% of DeepSeek Max model time in the 10-20 bench)."""
    try:
        import desktop_picker
        return bool(desktop_picker.enabled())
    except Exception:  # noqa: BLE001 - a picker probe must never break bridge-on
        return False


def _with_bridge_mods(value):
    """``value`` (a path list) with the bridge-models mod appended once -- or,
    in picker mode, taken out. A checkout without the mod's hooks wiring is left
    as it was. An emptied list comes back as ``None`` (drop the key)."""
    parts = [p for p in value.split(os.pathsep) if p] if isinstance(value, str) else []
    if not (BRIDGE_MODS_DIR / "hooks" / "hooks.json").is_file():
        return value
    mods = str(BRIDGE_MODS_DIR)
    listed = [p for p in parts if os.path.normcase(p) == os.path.normcase(mods)]
    # Another checkout's copy of this mod (a worktree that ran ``on`` writes its
    # own path, since BRIDGE_MODS_DIR follows __file__) is stale here: the
    # worktree gets merged and deleted, and the global list kept pointing at it
    # (2026-11-11: a removed agent worktree, never cleaned in picker mode).
    copies = [p for p in parts if p not in listed and _is_bridge_mods_copy(p)]
    if copies:
        parts = [p for p in parts if p not in copies]
    if _picker_mode_on():
        if not listed and not copies:
            return value
        parts = [p for p in parts if p not in listed]
        return os.pathsep.join(parts) or None
    if not listed:
        parts.append(mods)
    return os.pathsep.join(parts)


def _is_bridge_mods_copy(path):
    """True for any checkout's ``claude/mods/bridge-models`` directory."""
    tail = [part.lower() for part in Path(path).parts[-3:]]
    return tail == ["claude", "mods", "bridge-models"]


def apply_mode(settings, mode, owner=None):
    """Pure settings transformation. Unrelated keys are preserved.

    ``off`` restores each managed env key to the exact value recorded in the
    ownership sidecar ``owner`` (captured at the first ``on``); a key absent from
    that snapshot -- or when ``owner`` is ``None`` -- is deleted, because the
    bridge added it. This is what turns ``off`` from "delete the user's corporate
    ANTHROPIC_BASE_URL / ANTHROPIC_CUSTOM_MODEL_OPTION" into "restore them"."""
    result = dict(settings)
    raw_env = result.get("env")
    env = dict(raw_env) if isinstance(raw_env, dict) else {}

    if mode == "on":
        env["ANTHROPIC_BASE_URL"] = BRIDGE_URL
        env["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"] = "1"
        env.update(ONE_M_ALIAS_PINS)
        env.update(COST_ENV)
        mods = _with_bridge_mods(env.get(PLUGIN_DIRS_KEY))
        if mods:
            env[PLUGIN_DIRS_KEY] = mods
        elif mods is None:
            env.pop(PLUGIN_DIRS_KEY, None)
        for key in STRIPPED_ENV_KEYS:
            env.pop(key, None)
        # Undo 2b0cc11 on machines that already applied it: restore whatever the
        # ownership sidecar captured, or drop the list entirely when the bridge
        # was what added it. Anything else the user put there is left alone.
        current = result.get("availableModels")
        if current == BROKEN_LINEUP_MODELS:
            snapshot = owner.get("availableModels") if isinstance(owner, dict) else None
            if snapshot is None:
                result.pop("availableModels", None)
            else:
                result["availableModels"] = snapshot
    elif mode == "off":
        snapshot = owner.get("env") if isinstance(owner, dict) else None
        for key in BRIDGE_ENV_KEYS:
            if isinstance(snapshot, dict) and key in snapshot:
                env[key] = snapshot[key]      # restore exact pre-bridge value
            else:
                env.pop(key, None)            # bridge-added (or unknown) -> remove
        if _is_bridge_model(result.get("model")):
            result["model"] = DIRECT_MODEL
        if isinstance(owner, dict) and "availableModels" in owner:
            result["availableModels"] = owner["availableModels"]
        else:
            result.pop("availableModels", None)
    else:
        raise ValueError("mode must be on or off")

    result["env"] = env
    return result


def remove_owner(path):
    """Ownership-safe sidecar removal: unlink if present, ignore a missing file
    (or any OS error) so releasing ownership never fails the ``off`` switch."""
    try:
        Path(path).unlink()
    except OSError:
        pass


def _read_file_bytes(path):
    """Snapshot exact bytes; only an absent file is safe to treat as absent."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _restore_file_bytes(path, prior):
    """Restore bytes or absence without reserializing BOMs or line endings."""
    if _read_file_bytes(path) == prior:
        return  # A failed atomic write left this file intact; do not rewrite it.
    if prior is None:
        path.unlink()
        return
    fd, temporary = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(prior)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def switch(mode, path=None, owner_path=None, lock_path=None, state_path=None):
    target = Path(path) if path is not None else settings_path()
    owner_file = Path(owner_path) if owner_path is not None else owner_settings_path(target)
    lock_file = Path(lock_path) if lock_path is not None else settings_lock_path(target)
    state_file = Path(state_path) if state_path is not None else settings_state_path(target)
    with settings_lock(lock_file):
        settings = read_settings(target)
        owner = read_owner(owner_file)

        if mode == "on":
            # Capture the pre-bridge state ONLY on the first on (no sidecar yet), so
            # re-running on never overwrites the snapshot with the bridge's own
            # values (which would make a later off restore the bridge URL).
            previous_owner = owner
            if owner is None:
                owner = capture_owner(settings)
            else:
                owner = adopt_new_keys(owner, settings) or owner
            updated = apply_mode(settings, "on", owner)
            if DEFAULT_SESSION_MODEL:
                updated["model"] = DEFAULT_SESSION_MODEL
            # Windows may protect settings.json from replacement. A repeat install
            # needs no writes when the settings and both sidecars already agree.
            state = capture_runtime_state(updated)
            if updated == settings and owner == previous_owner and read_owner(state_file) == state:
                return target
            # The sidecars make activation reversible. Snapshot before any write
            # and roll back inside the lock if any part of activation fails.
            prior = {p: _read_file_bytes(p) for p in (target, owner_file, state_file)}
            try:
                atomic_write_json(target, updated)
                atomic_write_json(owner_file, owner)
                atomic_write_json(state_file, state)
            except BaseException as error:
                rollback_error = None
                for p, contents in prior.items():
                    try:
                        _restore_file_bytes(p, contents)
                    except BaseException as exc:
                        # Attempt every restore, even if the filesystem now also
                        # rejects rollback. Preserve the activation exception and
                        # expose the rollback error rather than hiding data loss.
                        rollback_error = exc
                if rollback_error is not None:
                    raise error from rollback_error
                raise
        elif mode == "off":
            updated = apply_mode(settings, "off", owner)
            atomic_write_json(target, updated)
            remove_owner(owner_file)              # release ownership
            remove_owner(state_file)
        else:
            raise ValueError("mode must be on or off")
    return target


def repair_if_owned(path=None, owner_path=None, lock_path=None, state_path=None):
    """Restore bridge env keys after a valid partial external settings write.

    The ownership sidecar is the enable/disable contract. Without a readable
    sidecar this function is a strict no-op, so ``bridge-off`` remains final.
    Malformed settings still raise through ``read_settings`` and are never
    replaced. Returns ``True`` only when an atomic repair was written.
    """
    target = Path(path) if path is not None else settings_path()
    owner_file = Path(owner_path) if owner_path is not None else owner_settings_path(target)
    lock_file = Path(lock_path) if lock_path is not None else settings_lock_path(target)
    state_file = Path(state_path) if state_path is not None else settings_state_path(target)
    with settings_lock(lock_file):
        owner = read_owner(owner_file)
        if owner is None:
            return False
        settings = read_settings(target)
        state = read_owner(state_file)
        # A newly managed key is snapshotted before repair writes it, so a
        # watchdog running new code on an old sidecar cannot lose the owner's
        # value (``off`` restores what this records).
        adopted = adopt_new_keys(owner, settings)
        if adopted is not None:
            owner = adopted
            atomic_write_json(owner_file, owner)
        if _bridge_env_is_healthy(settings):
            current_state = capture_runtime_state(settings)
            if state != current_state:
                atomic_write_json(state_file, current_state)
            return False
        updated = apply_mode(settings, "on", owner)
        # A healthy settings write that intentionally selects Default updates
        # the state sidecar to {} above. Only an env-damaging partial write is
        # allowed to recover a missing model from the last known good state.
        stored_model = state.get("model") if isinstance(state, dict) else None
        if "model" not in updated and isinstance(stored_model, str) and stored_model:
            updated["model"] = stored_model
        atomic_write_json(target, updated)
        atomic_write_json(state_file, capture_runtime_state(updated))
        return True


def ensure_worktree_git_prerequisites():
    """bridge-on: install the unquoted UTF-8 path default for all projects.

    Local/worktree config overrides are deliberately not rewritten: the
    preflight hook reports those with the repository-scoped repair command.
    No HEAD commit is fabricated; that prerequisite needs the caller's commit.
    """
    def run(*args):
        return subprocess.run(
            ["git", "config", "--global", *args],
            capture_output=True, encoding="utf-8", errors="replace", timeout=10,
        )

    try:
        current = run("--type=bool", "--get", "core.quotepath")
        if current.returncode == 0 and current.stdout.strip() == "false":
            return False
        written = run("--replace-all", "core.quotepath", "false")
        checked = run("--type=bool", "--get", "core.quotepath")
        if written.returncode != 0 or checked.returncode != 0 or checked.stdout.strip() != "false":
            detail = (written.stderr or checked.stderr).strip()
            raise RuntimeError("core.quotepath repair failed: " + (detail or "value is not false"))
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError("core.quotepath prerequisite unavailable: " + str(exc)) from exc
    return True


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1 or args[0] not in ("on", "off"):
        print("usage: bridge_settings.py on|off", file=sys.stderr)
        return 2
    mode = args[0]
    try:
        switch(mode)
    except (OSError, ValueError) as exc:
        print("codex-bridge: %s - aborting" % exc, file=sys.stderr)
        return 1
    if mode == "on":
        try:
            ensure_worktree_git_prerequisites()
        except RuntimeError as exc:
            # Activation remains usable; isolation stays fail-closed in the hook.
            print("codex-bridge: WARNING - %s; run git config --global core.quotepath false" % exc,
                  file=sys.stderr)
        print("codex-bridge: ON - new sessions route via 127.0.0.1:4141")
    else:
        print("codex-bridge: OFF - new sessions use api.anthropic.com with an Anthropic model")
        print("codex-bridge: restart Claude Code or reload VS Code to apply the direct transport")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
