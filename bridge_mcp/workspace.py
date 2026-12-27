"""Local evidence for a single writer in an operator-selected workspace. No Git or subprocesses."""
import base64
from contextlib import contextmanager, ExitStack
from dataclasses import dataclass, field
import difflib
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import unicodedata

from mcp import types

from . import artifacts
from .errors import LaneError

_MAX_FILE = 8 * 1024 * 1024
_MAX_ENTRIES = 8192
_MAX_DEPTH = 32
_MAX_PATH = 1024
_SCAN_BYTES = 64 * 1024 * 1024
_KEEP_BYTES = 4 * 1024 * 1024
_SMALL = 64 * 1024
_MAX_FILES = 128
_FILES_JSON = 64 * 1024
_DIFF_JSON = 48 * 1024
_CACHES = {"node_modules", "bower_components", "__pycache__", "__pypackages__", "venv",
           "target", "coverage", "deriveddata", "cmakefiles", "pods"}
_EXPECTED_SKIPS = {"node_modules", "__pycache__", "venv", ".venv", ".ds_store", ".pytest_cache", ".mypy_cache"}
_PROJECT_DOTS = {".github", ".vscode", ".husky", ".gitignore", ".gitattributes", ".editorconfig", ".dockerignore",
                 ".prettierignore", ".eslintignore", ".gitlab-ci.yml"}
_READ_ONLY = {".git", ".codex", ".agents"}
# Source modules often describe authentication. Keep key material, backups and
# credential stores off limits even when an extra source suffix is appended.
_SOURCE = re.compile(r"\.(?:pyi?|[cm]?[jt]sx?|go|rs|swift|kt|java|rb|php|c|cc|cpp|h|hpp|cs|m|mm|scala|vue|svelte)$")
_PRIVATE = re.compile(
    r"(?:^|[._ -])(?:netrc|kubeconfig|id_rsa|id_dsa|id_ecdsa|id_ed25519)(?:[._ -]|$)"
    r"|^(?:auth|oauth2?)\.(?:json|ya?ml|toml)|\.(?:pem|key|p12|pfx|ppk|jks|kdbx|keystore|"
    r"keychain|gpg|tfstate|sqlite3?|db|env)(?:[.-]|$)"
)
_SENSITIVE = re.compile(
    r"credential|secret|(?:^|[._ -])(?:env|tokens?|passwords?|passwd|cookies?|"
    r"api[-_]?key|private[-_]?key|service[-_]?account)(?:[._ -]|$)"
)
_DATA = re.compile(r"\.(?:json|ya?ml|toml|ini|cfg|conf|txt|csv|xml|plist)(?:[.-]|$)")
_IMAGES = {".png": "PNG", ".jpeg": "JPEG", ".jpg": "JPEG", ".webp": "WEBP"}


def _invalid() -> LaneError:
    return LaneError("invalid_workspace_file", "작업 폴더의 파일을 확인할 수 없습니다.")


def _public(part: str, *, directory=False) -> bool:
    name = unicodedata.normalize("NFKC", part).casefold()
    if (not name or (name.startswith(".") and name not in _PROJECT_DOTS)
            or name.endswith((".", " ")) or name in _CACHES or _PRIVATE.search(name)
            or (_SENSITIVE.search(name) and (directory or not _SOURCE.search(name) or _DATA.search(name)))
            or any(c in "/\\:" or unicodedata.category(c).startswith("C") for c in name)):
        return False
    if os.name == "nt":
        # Also reject DOS short-name aliases of hidden/private paths and device names.
        reserved = os.path.isreserved(name) if hasattr(os.path, "isreserved") else PureWindowsPath(name).is_reserved()
        return not reserved and not re.search(r"~[0-9]", name)
    return True


def _safe(info: os.stat_result, directory: bool) -> bool:
    blocked = stat.FILE_ATTRIBUTE_REPARSE_POINT | stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM
    if getattr(info, "st_file_attributes", 0) & blocked or getattr(info, "st_flags", 0) & stat.UF_HIDDEN:
        return False
    if directory:
        return stat.S_ISDIR(info.st_mode)
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


def _at(parent, name):
    # On POSIX the name is a single component relative to a pinned directory fd.
    return (parent / name, None) if isinstance(parent, Path) else (name, parent)


def _info(parent, name):
    path, fd = _at(parent, name)
    return os.lstat(path, dir_fd=fd)


def _windows_open(path: Path) -> int:
    import _winapi
    import msvcrt

    # FILE_SHARE_READ only: keep ancestors pinned against rename/replacement. Open
    # the reparse point itself, not its target; BACKUP_SEMANTICS permits directories.
    handle = _winapi.CreateFile(str(path), _winapi.GENERIC_READ, 1, 0, _winapi.OPEN_EXISTING,
                                0x00200000 | 0x02000000, 0)
    try:
        return msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        _winapi.CloseHandle(handle)
        raise


@contextmanager
def _opened(parent, name, info, *, directory=False):
    if not _safe(info, directory):
        raise _invalid()
    path, base = _at(parent, name)
    if os.name == "nt":
        fd = _windows_open(path)
    else:
        flags = os.O_RDONLY | os.O_NOFOLLOW | (os.O_DIRECTORY if directory else os.O_NONBLOCK)
        fd = os.open(path, flags, dir_fd=base)
    try:
        opened = os.fstat(fd)
        if not _safe(opened, directory) or not os.path.samestat(info, opened):
            raise _invalid()
        yield path if directory and os.name == "nt" else fd
    finally:
        os.close(fd)


def _stamp(info):
    # Windows lstat and fstat can disagree on what ctime means for the same open file.
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, None if os.name == "nt" else info.st_ctime_ns


def _read(parent, name, info, limit):
    if not 0 <= info.st_size <= limit:
        raise _invalid()
    with _opened(parent, name, info) as fd:
        with open(fd, "rb", closefd=False) as stream:
            data = stream.read(info.st_size + 1)
        end = os.fstat(fd)
        if len(data) != info.st_size or not _safe(end, False) or _stamp(info) != _stamp(end):
            raise _invalid()
        return data


def read_file(root: Path, name: str, max_bytes: int) -> bytes:
    """Read exactly one bounded, public regular file; never normalize away path components."""
    try:
        if (not isinstance(name, str) or not 0 < len(name) <= _MAX_PATH or len(name.encode()) > _MAX_PATH
                or type(max_bytes) is not int or max_bytes < 0):
            raise _invalid()
        parts = name.split("/")
        if (len(parts) > _MAX_DEPTH or not _public(parts[-1])
                or not all(_public(p, directory=True) for p in parts[:-1])):
            raise _invalid()
        with ExitStack() as stack:
            parent = stack.enter_context(_opened(None, root, os.lstat(root), directory=True))
            for part in parts[:-1]:
                parent = stack.enter_context(_opened(parent, part, _info(parent, part), directory=True))
            return _read(parent, parts[-1], _info(parent, parts[-1]), max_bytes)
    except (OSError, ValueError, TypeError, OverflowError):
        raise _invalid() from None


@dataclass(frozen=True)
class _Entry:
    size: int
    stamp: tuple
    digest: str | None
    data: bytes | None = field(repr=False)


@dataclass
class _Snapshot:
    root: tuple
    files: dict[str, _Entry] = field(default_factory=dict)
    unknown: set[str] = field(default_factory=set)
    incomplete: bool = False
    excluded: int = 0

    def exclude(self, name: str):
        self.excluded += 1
        self.unknown.add(name)
        leaf = name.rpartition('/')[2].casefold()
        if name not in _READ_ONLY and leaf not in _EXPECTED_SKIPS:
            self.incomplete = True

    def missing(self, name: str) -> bool:
        # A skipped subtree, e.g. a directory replaced with a link, isn't a deletion.
        while name and name not in self.unknown:
            name = name.rpartition("/")[0]
        return name not in self.unknown


def snapshot(root: Path) -> _Snapshot:
    """Bound directory enumeration, total reads and retained small-file preimages separately."""
    remaining, budget, keep = _MAX_ENTRIES, _SCAN_BYTES, _KEEP_BYTES

    def walk(parent, prefix, depth):
        nonlocal remaining, budget, keep
        try:
            with os.scandir(parent) as entries:
                for item in entries:
                    if remaining == 0:
                        result.unknown.add("")
                        result.incomplete = True
                        return
                    remaining -= 1
                    name = f"{prefix}/{item.name}" if prefix else item.name
                    if not _public(item.name) or len(name.encode()) > _MAX_PATH:
                        result.exclude(name)
                        continue
                    try:
                        info = _info(parent, item.name)
                        directory = stat.S_ISDIR(info.st_mode)
                        if not _safe(info, directory):
                            result.exclude(name)
                            continue
                        if directory:
                            if depth >= _MAX_DEPTH or not _public(item.name, directory=True):
                                result.exclude(name)
                                continue
                            with _opened(parent, item.name, info, directory=True) as child:
                                walk(child, name, depth + 1)
                            continue
                        size = info.st_size
                        digest = data = None
                        if size <= min(_MAX_FILE, budget):
                            budget -= size
                            raw = _read(parent, item.name, info, size)
                            digest = hashlib.sha256(raw).hexdigest()
                            if size <= _SMALL and b"\0" not in raw:
                                if size <= keep:
                                    data = raw
                                    keep -= size
                                else:
                                    result.incomplete = True
                        else:
                            result.incomplete = True
                        result.files[name] = _Entry(size, _stamp(info), digest, data)
                    except (OSError, LaneError):
                        result.exclude(name)
        except OSError:
            result.exclude(prefix)

    try:
        info = os.lstat(root)
        result = _Snapshot((info.st_dev, info.st_ino))
        with _opened(None, root, info, directory=True) as parent:
            walk(parent, "", 1)
        return result
    except (OSError, ValueError, TypeError, OverflowError):
        raise _invalid() from None


def _lines(entry):
    if entry is None:
        return []
    if entry.data is not None:
        try:
            return entry.data.decode("utf-8").splitlines(keepends=True)
        except UnicodeDecodeError:
            pass
    return None


def changes(root: Path, before: _Snapshot) -> dict:
    """Compare contents, not mtimes. Keep whole unified patches within the JSON budget."""
    after = snapshot(root)
    if not isinstance(before, _Snapshot) or before.root != after.root:
        raise _invalid()
    incomplete = before.incomplete or after.incomplete
    files, patches = [], []
    space, diff_space, comparisons = _FILES_JSON, _DIFF_JSON, 4_000_000
    for name in sorted(before.files.keys() | after.files.keys()):
        old, new = before.files.get(name), after.files.get(name)
        if old and new:
            if old.digest and new.digest:
                if old.digest == new.digest:
                    continue
            elif old.stamp == new.stamp:
                continue
        elif not (before if old is None else after).missing(name):
            incomplete = True
            continue
        record = {"path": name, "kind": "added" if not old else "deleted" if not new else "modified"}
        if new:
            record["bytes"] = new.size
            if new.digest:
                record["sha256"] = new.digest
        space -= len(json.dumps(record)) + 2
        if len(files) == _MAX_FILES or space < 0:
            incomplete = True
            break
        files.append(record)
        a, b = _lines(old), _lines(new)
        if a is None or b is None:
            continue
        # SequenceMatcher can take quadratic time on repetitive source.
        cost = max(1, len(a)) * max(1, len(b))
        if cost > comparisons or max(len(a), len(b)) > 2048:
            incomplete = True
            continue
        comparisons -= cost
        lines = difflib.unified_diff(a, b, "a/" + name if old else "/dev/null", "b/" + name if new else "/dev/null")
        patch = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in lines)
        length = len(json.dumps(patch))
        if length <= diff_space:
            patches.append(patch)
            diff_space -= length
        else:
            incomplete = True
    result = {"files": files, "diff": "".join(patches), "incomplete": incomplete}
    if before.excluded or after.excluded:
        result["excluded"] = {"before": before.excluded, "after": after.excluded}
    return result


def artifact(root: Path, file: dict) -> types.CallToolResult:
    """Re-open a stored change record, never a provider-supplied path or preview."""
    if (not isinstance(file, dict) or file.get("kind") not in ("added", "modified")
            or type(file.get("bytes")) is not int or not isinstance(file.get("sha256"), str)):
        raise _invalid()
    name = file.get("path")
    data = read_file(root, name, _MAX_FILE)
    digest = hashlib.sha256(data).hexdigest()
    if len(data) != file["bytes"] or digest != file["sha256"]:
        raise _invalid()
    info = {"path": name, "kind": file["kind"], "bytes": len(data), "sha256": digest}
    blocks = [types.TextContent(text=json.dumps(info, ensure_ascii=False))]
    fmt = _IMAGES.get(Path(name).suffix.lower())
    if fmt:
        artifacts._check_image(data, fmt)
        blocks.append(types.ImageContent(mime_type="image/" + fmt.lower(), data=base64.b64encode(data).decode("ascii")))
    return types.CallToolResult(content=blocks, structured_content=info)
