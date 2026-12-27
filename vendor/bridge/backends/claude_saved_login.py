"""Read Claude Code's saved ``/login`` OAuth from the store Claude Code uses.

Windows and Linux keep it in ``<config dir>/.credentials.json``. macOS keeps it
in the login Keychain as a generic password (service ``Claude Code-credentials``,
account ``$USER``) and writes the JSON file only as a fallback when the Keychain
is unavailable -- so on a Mac the file is usually absent or stale and the
Keychain must be read first. The value is the same JSON object either way.

Stdlib only: the Remote Control wrapper imports this outside the proxy.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path

CREDENTIALS_NAME = ".credentials.json"
KEYCHAIN_SERVICE = "Claude Code-credentials"
KEYCHAIN_TIMEOUT_S = 5.0
_ACCOUNT_RE = re.compile(r"^[a-zA-Z0-9._-]+$")


class SavedLoginError(Exception):
    """The saved login could not be read from any store."""


def default_config_dir() -> Path:
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return Path(configured).expanduser() if configured else Path.home() / ".claude"


def keychain_service(config_dir: str | None = None) -> str:
    """Mirror Claude Code's service name: a non-default config dir gets a
    sha256 suffix so each profile keeps its own Keychain item."""
    if not config_dir:
        return KEYCHAIN_SERVICE
    digest = hashlib.sha256(config_dir.encode("utf-8")).hexdigest()[:8]
    return "%s-%s" % (KEYCHAIN_SERVICE, digest)


def keychain_account() -> str:
    try:
        name = os.environ.get("USER") or os.getlogin()
    except OSError:
        name = ""
    return name if name and _ACCOUNT_RE.match(name) else "claude-code-user"


def _read_keychain(service: str) -> dict:
    try:
        completed = subprocess.run(
            ["security", "find-generic-password", "-a", keychain_account(),
             "-w", "-s", service],
            capture_output=True, text=True, timeout=KEYCHAIN_TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise SavedLoginError("Keychain lookup failed (%s)" % type(exc).__name__) from None
    if completed.returncode != 0:
        # Never echo stderr/stdout: a partial read must not reach a log.
        raise SavedLoginError("no Keychain item %r" % service)
    return json.loads(completed.stdout)


def _read_file(path: Path) -> dict:
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def load_saved_login(credentials_path=None, config_dir=None) -> tuple[dict, str]:
    """Return ``(credentials object, where it came from)``.

    ``credentials_path`` pins a file and skips the Keychain (the
    ``CODEX_BRIDGE_CLAUDE_CREDENTIALS`` override and tests use this).
    ``config_dir`` selects the profile; None means the default ``~/.claude``
    profile regardless of ``CLAUDE_CONFIG_DIR`` (the policy adapter's fixed
    primary identity). Raises SavedLoginError when no store yields an object.
    """
    if credentials_path is not None:
        sources = [("file", Path(credentials_path).expanduser())]
    else:
        root = Path(config_dir).expanduser() if config_dir else Path.home() / ".claude"
        sources = []
        if sys.platform == "darwin":
            sources.append(("keychain", keychain_service(config_dir)))
        sources.append(("file", root / CREDENTIALS_NAME))
    failures = []
    for kind, where in sources:
        try:
            value = _read_keychain(where) if kind == "keychain" else _read_file(where)
        except (SavedLoginError, OSError, UnicodeError, ValueError) as exc:
            failures.append("%s: %s" % (kind, type(exc).__name__ if kind == "file" else exc))
            continue
        if isinstance(value, dict):
            return value, ("Keychain item %r" % where if kind == "keychain" else str(where))
        failures.append("%s: not a JSON object" % kind)
    raise SavedLoginError("; ".join(failures) or "no credential store")
