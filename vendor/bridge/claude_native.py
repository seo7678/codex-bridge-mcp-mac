#!/usr/bin/env python3
"""Claude Code's own Claude lineup, so the bridge's 1M pins follow it.

The bridge pins the ``opus`` / ``sonnet`` / ``fable`` / ``haiku`` aliases to
concrete ``[1m]`` ids (``bridge_settings.ONE_M_ALIAS_PINS``). A concrete id
does not move by itself: when Claude Code ships a new generation, the pinned
alias keeps the old one, and the picker shows the OLD model where the new one
should be. Measured on claude.exe 2.1.284 (2026-10-09): with the sonnet pin
left on ``claude-sonnet-5[1m]`` the "Sonnet" row read "Sonnet 5" and the
"Sonnet 5.5 (1M context)" row disappeared -- exactly what a fresh install with
a stale pin showed the owner's brother. Owner rule (2026-10-09): a new Claude
model must appear the moment Claude Code knows it, bridge or not; the bridge
only adds to that.

The witness: an env pin set to the EMPTY string counts as unset (measured the
same day -- ``""`` gives the native resolution, unlike ``default`` / ``inherit``
which are taken verbatim as model ids). So a headless ``initialize`` with every
pin blanked through ``--settings`` returns Claude Code's own lineup, in ~3 s and
without a model turn. ``refresh`` records it here; ``overlay_pins`` then lets a
native generation NEWER than the registry pin win, as its ``[1m]`` id. The 1M
part is family continuity, not a lineup row: every pinned family is already 1M
(the registry validator enforces it), and claude.exe 2.1.294 stopped drawing
the ``opus[1m]`` / ``sonnet[1m]`` rows at all (2.1.284 still did), so a row is no
witness. A registry pin that is ahead of Claude Code stays. Nothing here ever
edits the registry.

Usage: python claude_native.py refresh [--force]   (warning-only, exit 0)
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

FAMILIES = ("opus", "sonnet", "fable", "haiku")
PIN_KEYS = {family: "ANTHROPIC_DEFAULT_%s_MODEL" % family.upper()
            for family in FAMILIES}
MARKER = "[1m]"
PROBE_TIMEOUT_S = 60
# Claude Code refreshes the saved /login when it expires within 5 minutes. A
# short-lived CLI started in that window can spend the refresh token and exit
# before the rotated one is saved; on 2026-11-11 that emptied the access token
# and logged out every tunnel session (the exa step's `claude mcp` calls, now
# gone). The probe cannot run without the login -- an empty config dir showed
# Fable 5.1 where the signed-in lineup had 5.2 -- so it waits instead: the
# watchdog retries every NATIVE_LINEUP_CHECK_S, and the bridge's own refresh
# moves the expiry ~8 h out at the next request.
LOGIN_REFRESH_MARGIN_S = 900.0
_ID_RE = re.compile(r"^claude-(opus|sonnet|fable|haiku)-(\d+)(?:-(\d{1,2}))?(?:-\d{8})?$")
_INIT_REQUEST = {"type": "control_request", "request_id": "native-lineup",
                 "request": {"subtype": "initialize"}}


def cache_path() -> Path:
    home = os.environ.get("CODEX_BRIDGE_HOME")
    base = Path(home) if home else Path.home() / ".codex-bridge"
    return base / "claude-native-lineup.json"


def model_version(model_id):
    """``(family, (major, minor))`` for a first-party Claude id, else None."""
    if not isinstance(model_id, str):
        return None
    bare = model_id[:-len(MARKER)] if model_id.lower().endswith(MARKER) else model_id
    match = _ID_RE.match(bare.lower())
    if not match:
        return None
    return match.group(1), (int(match.group(2)), int(match.group(3) or 0))


def newest_by_family(rows):
    """The newest generation each family shows in a lineup, as a bare id.
    ``rows`` are ``initialize`` model rows (``resolvedModel``)."""
    found = {}
    for row in rows:
        resolved = row.get("resolvedModel") if isinstance(row, dict) else None
        parsed = model_version(resolved)
        if parsed is None:
            continue
        family, version = parsed
        if family not in found or version > found[family][0]:
            bare = resolved[:-len(MARKER)] if resolved.lower().endswith(MARKER) else resolved
            found[family] = (version, bare)
    return {family: {"model": bare} for family, (_, bare) in found.items()}


def overlay_pins(pins, native):
    """Registry pins with every strictly newer native generation applied."""
    result = dict(pins)
    for family, env_key in PIN_KEYS.items():
        entry = native.get(family) if isinstance(native, dict) else None
        if env_key not in result or not isinstance(entry, dict):
            continue
        current = model_version(result[env_key])
        candidate = model_version(entry.get("model"))
        if candidate and candidate[0] == family and (current is None or candidate[1] > current[1]):
            result[env_key] = entry["model"] + MARKER
    return result


def load_native():
    """Cached native lineup (``{family: {model}}``); ``{}`` when absent
    or unreadable -- the registry pins then apply unchanged."""
    try:
        data = json.loads(cache_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    families = data.get("families") if isinstance(data, dict) else None
    return families if isinstance(families, dict) else {}


def _version_key(path):
    match = re.search(r"claude-code-(\d+(?:\.\d+)*)", str(path))
    return tuple(int(part) for part in match.group(1).split(".")) if match else ()


def discover_claude_binary():
    """The newest Claude Code the owner actually runs: the VS Code extension's
    bundled binary first (an old CLI on PATH once poisoned the shared bootstrap
    cache, REPO-FACTS 09-10), then PATH."""
    candidates = []
    for root in (".vscode", ".vscode-server", ".cursor"):
        extensions = Path.home() / root / "extensions"
        candidates.extend(extensions.glob("anthropic.claude-code-*/resources/native-binary/claude*"))
    candidates = [path for path in candidates if path.is_file()]
    if candidates:
        return str(max(candidates, key=_version_key))
    return shutil.which("claude.exe") or shutil.which("claude")


def login_refresh_near(now=None, load=None):
    """True when the saved login the probe's CLI would use expires within
    LOGIN_REFRESH_MARGIN_S (or already has). An unreadable login or one with
    no expiry is not near: the CLI then has nothing to refresh."""
    try:
        if load is None:  # the repo root is on sys.path for the script and the watchdog
            from backends.claude_saved_login import load_saved_login as load
        value, _source = load(config_dir=os.environ.get("CLAUDE_CONFIG_DIR") or None)
        oauth = value["claudeAiOauth"]
        expires = oauth["expiresAt"]
        if not oauth.get("refreshToken") or isinstance(expires, bool):
            return False
        expires_s = float(expires) / 1000.0
    except Exception:
        return False
    current = time.time() if now is None else now
    return expires_s - current <= LOGIN_REFRESH_MARGIN_S


def binary_identity(binary):
    try:
        return {"path": str(binary), "mtime_ns": Path(binary).stat().st_mtime_ns}
    except (OSError, TypeError):
        return None


def probe(binary, timeout=PROBE_TIMEOUT_S):
    """Claude Code's unpinned lineup rows from one headless ``initialize``."""
    blank = json.dumps({"env": {key: "" for key in PIN_KEYS.values()}})
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW (watchdog thread)
    with tempfile.TemporaryDirectory(prefix="codex-bridge-native-") as cwd:
        completed = subprocess.run(
            [binary, "-p", "--settings", blank, "--no-session-persistence",
             "--input-format", "stream-json", "--output-format", "stream-json",
             "--verbose"],
            input=json.dumps(_INIT_REQUEST) + "\n", capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=timeout,
            cwd=cwd, **kwargs)
    for line in completed.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        response = event.get("response") if isinstance(event, dict) else None
        body = response.get("response") if isinstance(response, dict) else None
        if isinstance(body, dict) and isinstance(body.get("models"), list):
            return body["models"]
    raise RuntimeError("initialize returned no model lineup (exit %s)" % completed.returncode)


def refresh(force=False):
    """Re-probe when the Claude Code binary changed (or ``force``). Returns
    ``(status, families)`` with status ``unchanged`` / ``updated`` /
    ``same`` / ``no-binary`` / ``deferred`` (the saved login is about to
    refresh; the cache stays and the next call retries); a failed probe
    raises and leaves the cache."""
    binary = discover_claude_binary()
    identity = binary_identity(binary) if binary else None
    if identity is None:
        return "no-binary", load_native()
    target = cache_path()
    try:
        cached = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        cached = {}
    if not force and isinstance(cached, dict) and cached.get("binary") == identity:
        return "unchanged", load_native()
    if login_refresh_near():
        return "deferred", load_native()
    families = newest_by_family(probe(binary))
    if not families:
        raise RuntimeError("the lineup named no first-party Claude family")
    previous = cached.get("families") if isinstance(cached, dict) else None
    payload = {"binary": identity, "checked": time.strftime("%Y-%m-%dT%H:%M:%S"),
               "families": families}
    target.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix=".claude-native-", dir=str(target.parent))
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2)
            stream.write("\n")
        os.replace(temp, target)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    return ("same" if previous == families else "updated"), families


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] != "refresh":
        print("usage: claude_native.py refresh [--force]", file=sys.stderr)
        return 2
    try:
        status, families = refresh(force="--force" in args)
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print("codex-bridge native lineup: WARNING - probe failed, pins stay on the"
              " registry: %s" % exc, file=sys.stderr)
        return 0
    if status == "no-binary":
        print("codex-bridge native lineup: no Claude Code binary found; pins stay on the registry")
        return 0
    if status == "deferred":
        print("codex-bridge native lineup: deferred - the saved Claude login is about to"
              " refresh; the watchdog re-probes later")
        return 0
    summary = ", ".join("%s=%s" % (family, entry["model"])
                        for family, entry in sorted(families.items()))
    print("codex-bridge native lineup (%s): %s" % (status, summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
