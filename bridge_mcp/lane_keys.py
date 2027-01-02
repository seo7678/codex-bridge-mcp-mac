"""Private MCP inference credentials and the shared Free quota deadline."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import time

from . import runner
from .errors import LaneError


ENV = {
    "opencode_go": ("BRIDGE_MCP_ALLOW_OPENCODE_GO", "BRIDGE_MCP_OPENCODE_GO_KEY"),
    "opendesign_go": ("BRIDGE_MCP_ALLOW_OPENDESIGN_GO", "BRIDGE_MCP_OPENDESIGN_KEY"),
}
PAID_LANES = tuple(ENV)
_LIMIT = 16384


def _unsafe():
    return LaneError("configuration", "MCP 키 저장소의 경로, 소유자와 접근 권한을 확인하세요.")


def env_names(lane):
    if not isinstance(lane, str) or lane not in ENV:
        raise LaneError("invalid_lane", "전용 키를 지원하지 않는 레인입니다.")
    return ENV[lane]


def validate_key(raw: str) -> str:
    key = raw.strip() if isinstance(raw, str) else ""
    if not re.fullmatch(r"[!-~]{8,512}", key):
        raise LaneError("invalid_key", "전용 키는 공백 없는 ASCII 문자 8~512자로 입력하세요.")
    return key


def fingerprint(key: str) -> str:
    return hashlib.sha256(key.encode("ascii")).hexdigest()[:12]


def _maybe_key(raw):
    try:
        return validate_key(raw)
    except LaneError:
        return ""


def _now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    except (ValueError, OverflowError):
        pass
    return None


def _windows_acl(path, *, directory, create=False, seal=False):
    """Create a user-only directory atomically. Verify ownership as well as the DACL."""
    try:
        import ntsecuritycon as nt
        import pywintypes
        import win32api
        import win32file
        import win32security as sec

        token = sec.OpenProcessToken(win32api.GetCurrentProcess(), nt.TOKEN_QUERY)
        try:
            user = sec.GetTokenInformation(token, sec.TokenUser)[0]
        finally:
            token.Close()

        if create or seal:
            sid = sec.ConvertSidToStringSid(user)
            inheritance = "OICI" if directory else ""
            descriptor = sec.ConvertStringSecurityDescriptorToSecurityDescriptor(
                f"O:{sid}D:P(A;{inheritance};FA;;;{sid})", 1)
            if create:
                attributes = pywintypes.SECURITY_ATTRIBUTES()
                attributes.SECURITY_DESCRIPTOR = descriptor
                try:
                    win32file.CreateDirectory(str(path), attributes)
                except pywintypes.error as exc:
                    if exc.winerror != 183:
                        raise
            elif seal:
                sec.SetNamedSecurityInfo(
                    str(path), sec.SE_FILE_OBJECT,
                    sec.DACL_SECURITY_INFORMATION | sec.PROTECTED_DACL_SECURITY_INFORMATION,
                    None, None, descriptor.GetSecurityDescriptorDacl(), None)

        security = sec.GetFileSecurity(
            str(path), sec.OWNER_SECURITY_INFORMATION | sec.DACL_SECURITY_INFORMATION)
        owner = security.GetSecurityDescriptorOwner()
        own_sid = sec.ConvertSidToStringSid(user)
        owner_sid = sec.ConvertSidToStringSid(owner)
        admin_sid = "S-1-5-32-544"
        acl = security.GetSecurityDescriptorDacl()
        if ((owner_sid != own_sid and not (owner_sid == admin_sid and sec.CheckTokenMembership(None, owner)))
                or acl is None or acl.GetAceCount() != 1):
            raise _unsafe()
        (kind, flags), mask, trustee = acl.GetAce(0)
        protected = bool(security.GetSecurityDescriptorControl()[0] & sec.SE_DACL_PROTECTED)
        if kind != sec.ACCESS_ALLOWED_ACE_TYPE or mask != nt.FILE_ALL_ACCESS or trustee != user:
            raise _unsafe()
        if directory:
            if not protected or flags != (sec.OBJECT_INHERIT_ACE | sec.CONTAINER_INHERIT_ACE):
                raise _unsafe()
        elif flags not in (0, sec.INHERITED_ACE) or (seal and not protected):
            raise _unsafe()
    except LaneError:
        raise
    except Exception:
        raise _unsafe() from None


@contextmanager
def _directory(home, *, create=False):
    try:
        raw = Path(home if home is not None else
                   os.environ.get("BRIDGE_MCP_HOME", runner.ROOT / ".bridge-state"))
        # worker_env deliberately rebinds the process's own home to this directory.
        isolated = all(os.environ.get(name) == str(raw) for name in
                       ("HOME", "USERPROFILE", "CODEX_BRIDGE_HOME", "BRIDGE_MCP_HOME"))
        root = runner._state_path(raw, isolated_home=isolated)
        folder = root / "lane-keys"
        if create:
            runner.ensure_private_dir(root, auto_chmod=root == runner.ROOT / ".bridge-state")
            if os.name == "nt":
                if runner._linked(folder):
                    raise _unsafe()
                _windows_acl(folder, directory=True, create=True)
            else:
                folder.mkdir(mode=0o700, exist_ok=True)
        try:
            runner._check_private(root)
            runner._check_private(folder)
        except FileNotFoundError:
            if create:
                raise _unsafe() from None
        else:
            if os.name == "nt":
                if not create:
                    _windows_acl(folder, directory=True)
            elif stat.S_IMODE(folder.lstat().st_mode) != 0o700:
                raise _unsafe()
        yield folder
    except LaneError:
        raise
    except (OSError, RuntimeError, ValueError):
        raise _unsafe() from None


def _file_info(path):
    info = path.lstat()
    if runner._linked(path) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise _unsafe()
    if os.name == "nt":
        _windows_acl(path, directory=False)
    elif info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
        raise _unsafe()
    return info


def _existing_file(path):
    try:
        return _file_info(path)
    except FileNotFoundError:
        return None


def _open_file(path, *, lock=False):
    flags = os.O_RDWR if lock else os.O_RDONLY
    flags |= getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    if lock:
        try:
            fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            pass
        else:
            os.close(fd)

    for _ in range(4):
        before = _file_info(path)
        fd = os.open(path, flags)
        try:
            opened = os.fstat(fd)
            if os.path.samestat(before, opened) and opened.st_nlink == 1:
                if os.name == "posix" and (opened.st_uid != os.geteuid()
                                           or stat.S_IMODE(opened.st_mode) != 0o600):
                    raise _unsafe()
                return os.fdopen(fd, "r+b" if lock else "rb")
        except BaseException:
            os.close(fd)
            raise
        os.close(fd)
    raise _unsafe()


@contextmanager
def _locked(folder):
    # Lock an inode that survives replacement or removal of individual records.
    with _open_file(folder / ".lock", lock=True) as stream:
        if os.name == "nt":
            import msvcrt

            stream.seek(0)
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


def _read(path):
    try:
        with _open_file(path) as stream:
            raw = stream.read(_LIMIT + 1)
    except FileNotFoundError:
        return {}
    if len(raw) > _LIMIT:
        raise _unsafe()
    try:
        record = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError):
        return {}
    return record if isinstance(record, dict) else {}


def _replace(path, record):
    _existing_file(path)
    data = json.dumps(record, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
    if len(data) > _LIMIT:
        raise _unsafe()
    fd, filename = tempfile.mkstemp(prefix=".new-", suffix=".tmp", dir=path.parent)
    temp = Path(filename)
    try:
        with os.fdopen(fd, "wb") as stream:
            if os.name == "nt":
                _windows_acl(temp, directory=False, seal=True)
            else:
                os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(4):
            try:
                os.replace(temp, path)
                break
            except PermissionError as exc:
                if attempt == 3 or getattr(exc, "winerror", None) not in (5, 32):
                    raise
                time.sleep(.01 * 2**attempt)
    finally:
        temp.unlink(missing_ok=True)


def _selection(lane, home, flag, key_name):
    if flag == "1":
        key = _maybe_key(os.environ.get(key_name))
        if key:
            return key, True, "env", None
    with _directory(home) as folder:
        record = _read(folder / f"{lane}.json")
    key = _maybe_key(record.get("api_key"))
    enabled = flag == "1" or (not flag and record.get("enabled") is True and bool(key))
    return key, enabled, "store" if key else "none", _timestamp(record.get("updated_at")) if key else None


def read_lane(lane: str, home: Path | None = None) -> dict:
    allow, key_name = env_names(lane)
    key, enabled, source, updated = _selection(lane, home, os.environ.get(allow, ""), key_name)
    return {"configured": bool(key and enabled), "enabled": enabled, "key_present": bool(key),
            "fingerprint": fingerprint(key) if key else "", "updated_at": updated, "source": source}


def resolve_key(lane: str, home: Path | None = None) -> tuple[str, bool, str]:
    allow, key_name = env_names(lane)
    flag = os.environ.get(allow, "")
    if flag == "0":
        return "", False, "env_disabled"
    if flag not in ("", "1"):
        return "", False, "env_invalid"
    key, enabled, source, _ = _selection(lane, home, flag, key_name)
    allowed = bool(key and enabled)
    return key if allowed else "", allowed, source


def _check_enabled(enabled):
    if type(enabled) is not bool:
        raise LaneError("invalid_request", "활성화 여부는 참 또는 거짓으로 지정하세요.")


def save_key(lane: str, api_key: str, *, enabled: bool = True, home: Path | None = None) -> dict:
    env_names(lane)
    key = validate_key(api_key)
    _check_enabled(enabled)
    with _directory(home, create=True) as folder, _locked(folder):
        path = folder / f"{lane}.json"
        previous = _read(path)
        check = {"state": "unchecked", "at": None, "status": None}
        if previous.get("api_key") == key and isinstance(previous.get("last_check"), dict):
            check = previous["last_check"]
        _replace(path, {"api_key": key, "enabled": enabled, "fingerprint": fingerprint(key),
                        "updated_at": _now(), "last_check": check})
        return read_lane(lane, home)


def set_enabled(lane: str, enabled: bool, home: Path | None = None) -> dict:
    env_names(lane)
    _check_enabled(enabled)
    missing = LaneError("not_configured", "저장된 전용 키가 없습니다.")
    with _directory(home) as folder:
        if not folder.exists():
            raise missing
        with _locked(folder):
            path = folder / f"{lane}.json"
            record = _read(path)
            key = _maybe_key(record.get("api_key"))
            if not key:
                raise missing
            record.update(api_key=key, fingerprint=fingerprint(key), enabled=enabled, updated_at=_now())
            record.setdefault("last_check", {"state": "unchecked", "at": None, "status": None})
            _replace(path, record)
            return read_lane(lane, home)


def clear_key(lane: str, home: Path | None = None) -> bool:
    env_names(lane)
    return _clear(f"{lane}.json", home)


def _clear(name, home):
    with _directory(home) as folder:
        if not folder.exists():
            return False
        with _locked(folder):
            path = folder / name
            if _existing_file(path) is None:
                return False
            path.unlink()
            return True


def _record_check(lane, key, result, home):
    """A delayed probe must never certify, replace or re-enable a rotated key."""
    env_names(lane)
    with _directory(home) as folder:
        if not folder.exists():
            return
        with _locked(folder):
            path = folder / f"{lane}.json"
            record = _read(path)
            if record.get("api_key") == key:
                record["last_check"] = {"state": "ok" if result["ok"] else "error", "at": _now(),
                                        "status": 200 if result["ok"] else result["error_code"]}
                _replace(path, record)


def _deadline(record):
    value = record.get("until")
    if type(value) not in (float, int):
        return 0.0
    try:
        return float(value) if math.isfinite(value) else 0.0
    except OverflowError:
        return 0.0


def free_cooldown_remaining(home: Path | None = None) -> float:
    with _directory(home) as folder:
        return max(0.0, _deadline(_read(folder / "free_cooldown.json")) - time.time())


def mark_free_cooldown(reason: str, seconds: float = 300.0, home: Path | None = None) -> None:
    try:
        duration = float(seconds)
        until = time.time() + duration
    except (ValueError, TypeError, OverflowError):
        raise LaneError("invalid_request", "무료 레인 대기 시간을 확인하세요.") from None
    if (not isinstance(reason, str) or not math.isfinite(until) or duration < 0
            or isinstance(seconds, bool)):
        raise LaneError("invalid_request", "무료 레인 대기 시간을 확인하세요.")
    with _directory(home, create=True) as folder, _locked(folder):
        path = folder / "free_cooldown.json"
        if until >= _deadline(_read(path)):
            _replace(path, {"reason": reason, "until": until})


def clear_free_cooldown(home: Path | None = None) -> None:
    _clear("free_cooldown.json", home)
