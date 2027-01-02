"""Codex 설정의 브리지 소유 테이블 두 개를 검사하고 등록한다."""
import copy
import json
import math
import os
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import subprocess
import sys
import time
import tomllib
from urllib.parse import urlsplit
from uuid import uuid4

from . import provider_daemon as daemon
from . import runner
from .errors import LaneError


DEFAULT_PORT = daemon.DEFAULT_PORT
ROOT = runner.ROOT
_NAME = "codex-bridge"
_GROUPS = ("mcp_servers", "model_providers")


def _conflict():
    return LaneError("config_conflict", "기존 Codex 설정의 소유권 또는 TOML 구조를 확인하세요. "
                     "같은 이름의 다른 설정은 교체할 수 없습니다.")


def _changed():
    return LaneError("config_changed", "등록 도중 다른 프로세스가 Codex 설정을 변경했습니다.")


def resolve_codex_home() -> Path:
    value = os.environ.get("CODEX_HOME")
    if not value and sys.platform == "darwin":
        try:
            result = subprocess.run(
                ["/bin/launchctl", "getenv", "CODEX_HOME"], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=2, check=False,
            )
            if result.returncode == 0:
                value = os.fsdecode(result.stdout).rstrip("\r\n")
        except (OSError, subprocess.TimeoutExpired):
            pass
    return daemon.absolute_path(value or Path.home() / ".codex")


def _entries(home, port):
    home = daemon.absolute_path(home)
    port = daemon.checked_port(port)
    if sys.platform == "darwin":
        command = "/bin/bash"
        prefix = [str(ROOT / "scripts" / "bridge-mac.sh")]
    else:
        command = sys.executable
        prefix = ["-I", "-X", "utf8", "-B", str(ROOT / "run_mcp.py")]
    base = f"http://127.0.0.1:{port}/v1"
    return {
        "mcp_servers": {
            "command": command, "args": [*prefix, "stdio"], "startup_timeout_sec": 30,
            "env": {"BRIDGE_MCP_HOME": str(home)},
        },
        "model_providers": {
            "name": "Codex Bridge", "base_url": base, "model_catalog_url": base + "/models",
            "wire_api": "responses", "requires_openai_auth": False, "supports_websockets": False,
            "stream_idle_timeout_ms": 1080000,
            "auth": {"command": command, "args": [*prefix, "provider-auth", "--home", str(home),
                                                 "--port", str(port)],
                     "timeout_ms": 15000, "refresh_interval_ms": 300000},
        },
    }


def _literal(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False).replace("\x7f", "\\u007f")


def _table_blocks(prefix, entry):
    blocks = []
    lines = [f"[{prefix}]"]
    for key, value in entry.items():
        if not isinstance(value, dict):
            lines.append(f"{key} = {_literal(value)}")
    blocks.append("\n".join(lines))
    for key, value in entry.items():
        if isinstance(value, dict):
            blocks.extend(_table_blocks(f"{prefix}.{key}", value))
    return blocks


def _snippet(entries, groups=_GROUPS):
    blocks = []
    for group in groups:
        blocks.extend(_table_blocks(f"{group}.{_NAME}", entries[group]))
    return "\n\n".join(blocks) + "\n"


def _pure(value):
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    flavor = PureWindowsPath if PureWindowsPath(value).drive else PurePosixPath
    path = flavor(value)
    return path if path.is_absolute() and ".." not in path.parts else None


def _managed_root(root):
    current = _pure(str(ROOT))
    if root == current:
        return True
    if (root.parent.name == "Codex Bridge Desktop" and
            re.fullmatch(r"codex-bridge-mcp-mac-[0-9a-fA-F]{40}", root.name)):
        return True
    return (current is not None and root.parent == current.parent
            and root.name == "codex-bridge-mcp-mac")


def is_managed_script(value):
    path = _pure(value)
    return bool(path and path.parts[-2:] == ("scripts", "bridge-mac.sh") and _managed_root(path.parent.parent))


def _arguments(row):
    if not isinstance(row, dict):
        return None
    args = row.get("args")
    if not isinstance(args, list) or not args or not all(isinstance(arg, str) for arg in args):
        return None
    command = row.get("command")
    if command == "/bin/bash" and is_managed_script(args[0]):
        return args[1:]
    exe = _pure(command)
    if (exe is None or not re.fullmatch(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", exe.name, re.I)
            or len(args) < 6 or args[:4] != ["-I", "-X", "utf8", "-B"]):
        return None
    main = _pure(args[4])
    if main and main.name == "run_mcp.py" and _managed_root(main.parent):
        return args[5:]
    return None


def is_managed_mcp(existing):
    return isinstance(existing, dict) and "url" not in existing and _arguments(existing) == ["stdio"]


def is_managed_provider(existing):
    if not isinstance(existing, dict):
        return False
    args = _arguments(existing.get("auth"))
    if not args or args[0] != "provider-auth":
        return False
    options = iter(args[1:])
    seen = set()
    for option in options:
        if option in seen:
            return False
        seen.add(option)
        if option == "--no-autostart":
            continue
        value = next(options, None)
        if option == "--home" and _pure(value) is not None:
            continue
        if option == "--port" and value and re.fullmatch(r"[0-9]{1,5}", value) and 1 <= int(value) <= 65535:
            continue
        return False
    for key, tail in (("base_url", "/v1"), ("model_catalog_url", "/v1/models")):
        if key not in existing:
            continue
        try:
            url = urlsplit(existing[key])
            if (url.scheme != "http" or url.hostname not in ("127.0.0.1", "localhost")
                    or url.username is not None or url.password is not None or not url.port
                    or url.path.rstrip("/") != tail or url.query or url.fragment):
                return False
        except (TypeError, ValueError, AttributeError):
            return False
    return True


def _snapshot(path):
    try:
        daemon.checked_directory(path.parent)
        if os.name == "posix" and not path.lstat().st_mode & 0o200:
            raise _conflict()
        return daemon.read_checked(path, private=False)
    except FileNotFoundError:
        return None


def _parse(raw):
    try:
        return tomllib.loads(raw.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        raise _conflict() from None


def _same(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same(v, right[k]) for k, v in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_same(a, b) for a, b in zip(left, right))
    if isinstance(left, float) and math.isnan(left):
        return math.isnan(right)
    return left == right


def _string_end(text, start):
    quote = text[start]
    delimiter = quote * 3 if text.startswith(quote * 3, start) else quote
    i = start + len(delimiter)
    while i < len(text):
        if quote == '"' and text[i] == "\\":
            i += 2
        elif text.startswith(delimiter, i):
            i += len(delimiter)
            if len(delimiter) == 3:
                while i < len(text) and text[i] == quote:
                    i += 1
            return i
        else:
            i += 1
    raise _conflict()


def _statements(text):
    # tomllib가 문법을 검증한다. 여기서는 원본 문자열 안에서 문장의 경계만 찾는다.
    i = start = depth = 0
    equals = None
    comments = []
    while i < len(text):
        char = text[i]
        if char in "\"'":
            i = _string_end(text, i)
            continue
        if char == "#":
            end = text.find("\n", i)
            if end == -1:
                end = len(text)
            indent = i
            while indent > start and text[indent - 1] in " \t":
                indent -= 1
            comments.append(text[indent:min(end + 1, len(text))])
            i = end
            continue
        if char in "[{":
            depth += 1
        elif char in "]}":
            depth -= 1
        elif char == "=" and equals is None:
            equals = i - start
        elif char == "\n" and depth == 0:
            yield text[start:i + 1], equals, "".join(comments)
            start, equals, comments = i + 1, None, []
        i += 1
    if start < len(text):
        yield text[start:], equals, "".join(comments)


def _key_path(tree):
    keys = []
    while isinstance(tree, dict) and tree:
        if len(tree) != 1:
            raise _conflict()
        key, tree = next(iter(tree.items()))
        keys.append(key)
        if isinstance(tree, list):
            tree, = tree
    return tuple(keys)


def _remove_tables(text, groups):
    targets = {(group, _NAME) for group in groups}
    section = ()
    retained = []
    for statement, equals, comments in _statements(text):
        if statement.lstrip(" \t").startswith("["):
            section = _key_path(tomllib.loads(statement))
            key = section
        elif equals is not None:
            # 키를 TOML로 해석해야 따옴표 안 마침표와 점으로 분리된 키를 구별할 수 있다.
            key = section + _key_path(tomllib.loads(statement[:equals] + "= 0"))
        else:
            retained.append(statement)
            continue
        retained.append(comments if key[:2] in targets else statement)
    return "".join(retained)


def _registrations(tree):
    rows = {}
    for group in _GROUPS:
        table = tree.get(group, {})
        if not isinstance(table, dict):
            raise _conflict()
        if _NAME in table:
            rows[group] = table[_NAME]
    return rows


def _merged_managed(existing, desired):
    merged = copy.deepcopy(existing)
    for key, value in desired.items():
        if key == "env" and isinstance(value, dict) and isinstance(merged.get("env"), dict):
            env_copy = {k: v for k, v in merged["env"].items() if k != "BRIDGE_MCP_ALLOW_OPENDESIGN_GO"}
            env_copy.update(value)
            merged["env"] = env_copy
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _matches(existing, desired, managed_check):
    return (isinstance(existing, dict) and managed_check(existing)
            and _same(existing, _merged_managed(existing, desired)))


def _change(old, entries):
    data = old if old is not None else b""
    tree = _parse(data)
    rows = _registrations(tree)
    managed = {"mcp_servers": is_managed_mcp, "model_providers": is_managed_provider}
    desired_rows = {}
    changed = []
    for group in _GROUPS:
        if group in rows:
            if not managed[group](rows[group]):
                raise _conflict()
            merged = _merged_managed(rows[group], entries[group])
            if _same(rows[group], merged):
                continue
            desired_rows[group] = merged
        else:
            desired_rows[group] = entries[group]
        changed.append(group)
    if not changed:
        return None, "already_registered"

    expected = copy.deepcopy(tree)
    for group in changed:
        expected.setdefault(group, {})[_NAME] = desired_rows[group]
    text = data.decode("utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"
    try:
        removed = [group for group in changed if group in rows]
        if removed:
            text = _remove_tables(text, removed)
        if text and not text.endswith("\n"):
            text += newline
        if text:
            text += newline
        updated = (text + _snippet(desired_rows, changed).replace("\n", newline)).encode("utf-8")
        if not _same(_parse(updated), expected):
            raise _conflict()
    except (UnicodeError, ValueError, RecursionError):
        raise _conflict() from None
    return updated, "upgraded" if rows else "applied"


def _info(folder, entries, rows):
    return {"mcp_registered": _matches(rows.get("mcp_servers"), entries["mcp_servers"], is_managed_mcp),
            "provider_registered": _matches(rows.get("model_providers"), entries["model_providers"], is_managed_provider),
            "codex_home": str(folder), "config_path": str(folder / "config.toml"),
            "config_snippet": _snippet(entries)}


def inspect_registration(home: Path, port: int = DEFAULT_PORT) -> dict:
    folder = resolve_codex_home()
    entries = _entries(home, port)
    try:
        old = _snapshot(folder / "config.toml")
        rows = _registrations(_parse(old or b""))
        info = _info(folder, entries, rows)
        for group, managed in (("mcp_servers", is_managed_mcp), ("model_providers", is_managed_provider)):
            if group in rows and not _matches(rows[group], entries[group], managed) and not managed(rows[group]):
                info["error_code"] = "config_conflict"
        return info
    except (LaneError, OSError) as exc:
        info = _info(folder, entries, {})
        info["error_code"] = exc.code if isinstance(exc, LaneError) else "config_unreadable"
        return info


def apply_registration(home: Path, port: int = DEFAULT_PORT) -> dict:
    home = daemon.absolute_path(home)
    entries = _entries(home, port)
    folder = daemon.checked_directory(resolve_codex_home(), create=True)
    config = folder / "config.toml"
    backup = None
    with daemon.exclusive_lock(folder / ".codex-bridge-register.lock", time.monotonic() + 6):
        old = _snapshot(config)
        updated, state = _change(old, entries)
        if updated is not None:
            with daemon.staged_bytes(folder, updated) as staged:
                candidate = daemon.read_checked(staged)
                if candidate != updated or not _same(_parse(candidate), _parse(updated)):
                    raise LaneError("config_write_failed", "임시 Codex 설정을 검증하지 못했습니다.")
                if _snapshot(config) != old:
                    raise _changed()
                if old is None:
                    try:
                        os.link(staged, config)
                    except FileExistsError:
                        raise _changed() from None
                else:
                    daemon.checked_directory(home, create=True)
                    backups = daemon.checked_directory(home / "backups", private=True, create=True)
                    backup = backups / f"config-before-{time.time_ns()}-{uuid4().hex}.toml"
                    daemon.write_private(backup, old)
                    daemon.sync_directory(backups)
                    if _snapshot(config) != old:
                        raise _changed()
                    os.replace(staged, config)
            daemon.sync_directory(folder)
        final = _snapshot(config)
        if final is None or final != (old if updated is None else updated):
            raise _changed()
        registration = _info(folder, entries, _registrations(_parse(final)))
        if not registration["mcp_registered"] or not registration["provider_registered"]:
            raise LaneError("config_write_failed", "저장된 Codex 공급자 설정을 검증하지 못했습니다.")
    return {"ok": True, "state": state, "registration": registration,
            "backup_path": str(backup) if backup is not None else None}
