"""로컬 공급자의 자격 증명, 기동 잠금 및 프로세스 수명 관리."""
from contextlib import contextmanager, suppress
import errno
import hashlib
import hmac
import http.client
import json
import math
import os
from pathlib import Path
import plistlib
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
from uuid import uuid4

from . import runner
from .errors import LaneError


DEFAULT_PORT = 8766
SERVICE = "codex-bridge-session-provider"
LABEL = "com.codex-bridge-mcp.provider"
STOP_PATH = "/_bridge/stop"
_BINARY = getattr(os, "O_BINARY", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)

if os.name == "nt":
    import msvcrt
    try:
        import ntsecuritycon as nt
        import pywintypes
        import win32api
        import win32file
        import win32security as sec
    except ImportError:
        sec = None


def checked_port(port):
    if type(port) is not int or not 1 <= port <= 65535:
        raise LaneError("configuration", "포트는 1부터 65535 사이의 정수여야 합니다.")
    return port


def _unsafe():
    return LaneError("configuration", "로컬 설정 경로의 소유자, 접근 권한 및 링크 여부를 확인하세요.")


def absolute_path(value):
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise _unsafe()
    return path


def _windows_user():
    if sec is None:
        raise LaneError("dependency_missing", "Windows 파일 권한 검사에 필요한 pywin32를 설치하세요.")
    handle = sec.OpenProcessToken(win32api.GetCurrentProcess(), nt.TOKEN_QUERY)
    try:
        return sec.GetTokenInformation(handle, sec.TokenUser)[0]
    finally:
        handle.Close()


def _windows_attributes(directory):
    sid = sec.ConvertSidToStringSid(_windows_user())
    flags = "OICI" if directory else ""
    attrs = pywintypes.SECURITY_ATTRIBUTES()
    attrs.SECURITY_DESCRIPTOR = sec.ConvertStringSecurityDescriptorToSecurityDescriptor(
        f"O:{sid}D:P(A;{flags};FA;;;{sid})", 1)
    return attrs


def _windows_access(path, private):
    user = _windows_user()
    sd = sec.GetNamedSecurityInfo(str(path), sec.SE_FILE_OBJECT,
                                  sec.OWNER_SECURITY_INFORMATION | sec.DACL_SECURITY_INFORMATION)
    owner = sd.GetSecurityDescriptorOwner()
    own = sec.ConvertSidToStringSid(user)
    owner_sid = sec.ConvertSidToStringSid(owner)
    admin = "S-1-5-32-544"
    if owner_sid != own and not (owner_sid == admin and sec.CheckTokenMembership(None, owner)):
        raise _unsafe()
    acl = sd.GetSecurityDescriptorDacl()
    if acl is None:
        raise _unsafe()
    modify = 0x500D0156
    untrusted_broad = {"S-1-1-0", "S-1-5-11", "S-1-5-32-545"}
    for index in range(acl.GetAceCount()):
        ace = acl.GetAce(index)
        kind, flags = ace[0]
        if kind == sec.ACCESS_DENIED_ACE_TYPE:
            continue
        sid = sec.ConvertSidToStringSid(ace[-1])
        if sid in (own, admin, "S-1-5-18"):
            continue
        if flags & sec.INHERIT_ONLY_ACE and (not private or sid == "S-1-3-0"):
            continue
        if private:
            raise _unsafe()
        if sid in untrusted_broad and ace[1] & modify:
            raise _unsafe()


def _checked(path, *, directory, private):
    info = path.lstat()
    if (stat.S_ISLNK(info.st_mode) or
            getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
        raise _unsafe()
    if directory:
        if not stat.S_ISDIR(info.st_mode):
            raise _unsafe()
    elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise _unsafe()
    if os.name == "nt":
        _windows_access(path, private)
    elif info.st_uid != os.geteuid() or info.st_mode & (0o077 if private else 0o022):
        raise _unsafe()
    return info


def checked_directory(path, *, private=False, create=False):
    path = absolute_path(path)
    try:
        _checked(path, directory=True, private=private)
    except FileNotFoundError:
        if not create:
            raise
        if not path.parent.exists():
            checked_directory(path.parent, private=private, create=True)
        if path.parent.is_symlink() or runner._linked(path.parent):
            raise _unsafe()
        if os.name == "nt":
            _windows_user()
            try:
                win32file.CreateDirectory(str(path), _windows_attributes(True))
            except pywintypes.error as exc:
                if exc.winerror != 183:
                    raise _unsafe() from None
        else:
            path.mkdir(mode=0o700, exist_ok=True)
        _checked(path, directory=True, private=private)
    return path


def _new_fd(path):
    if os.name != "nt":
        return os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | _NOFOLLOW, 0o600)
    _windows_user()
    try:
        handle = win32file.CreateFile(
            str(path), nt.GENERIC_READ | nt.GENERIC_WRITE,
            win32file.FILE_SHARE_READ | win32file.FILE_SHARE_WRITE,
            _windows_attributes(False), win32file.CREATE_NEW, win32file.FILE_ATTRIBUTE_NORMAL, None)
    except pywintypes.error as exc:
        if exc.winerror in (80, 183):
            raise FileExistsError(str(path)) from None
        raise _unsafe() from None
    raw = handle.Detach()
    try:
        return msvcrt.open_osfhandle(raw, os.O_RDWR | _BINARY)
    except BaseException:
        win32api.CloseHandle(raw)
        raise


def _existing_fd(path, flags, *, private):
    before = _checked(path, directory=False, private=private)
    fd = os.open(path, flags | _BINARY | _NOFOLLOW | _NONBLOCK)
    try:
        actual = os.fstat(fd)
        if (actual.st_nlink != 1 or not os.path.samestat(before, actual)
                or not os.path.samestat(actual, _checked(path, directory=False, private=private))):
            raise _unsafe()
        return fd
    except BaseException:
        os.close(fd)
        raise


def read_checked(path, *, private=True, limit=None):
    with os.fdopen(_existing_fd(path, os.O_RDONLY, private=private), "rb") as stream:
        before = os.fstat(stream.fileno())
        data = stream.read() if limit is None else stream.read(limit + 1)
        after_fd = os.fstat(stream.fileno())
        after = _checked(path, directory=False, private=private)
        if (not os.path.samestat(before, after) or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns
                or before.st_mtime_ns != after_fd.st_mtime_ns
                or before.st_ctime_ns != after_fd.st_ctime_ns
                or (limit is not None and len(data) > limit)):
            raise _unsafe()
    return data


def write_private(path, data):
    fd = _new_fd(path)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise


@contextmanager
def staged_bytes(folder, data):
    path = folder / (".codex-bridge-" + uuid4().hex + ".tmp")
    write_private(path, data)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def sync_directory(path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


@contextmanager
def exclusive_lock(path, deadline):
    # 잠금 파일의 이름은 유지한다. 대기자가 이전 inode를 잠그는 경쟁을 방지한다.
    try:
        fd = _existing_fd(path, os.O_RDWR, private=True)
    except FileNotFoundError:
        try:
            fd = _new_fd(path)
        except FileExistsError:
            fd = _existing_fd(path, os.O_RDWR, private=True)
    try:
        while True:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise LaneError("lock_timeout", "다른 로컬 설정 작업의 종료를 기다리다 시간이 초과됐습니다.")
                time.sleep(min(0.05, remaining))
        yield
    finally:
        os.close(fd)


def _folder(home, *, create=True):
    home = checked_directory(home, create=create)
    return checked_directory(home / "provider", private=True, create=create)


def health_instance(token: str) -> str:
    return hashlib.sha256((token + ":health").encode("ascii")).hexdigest()[:32]


def _read_token(folder):
    raw = read_checked(folder / "token", limit=1024)
    match = re.fullmatch(rb"([A-Za-z0-9._~+/\-]+=*)(?:\r?\n)?", raw)
    if not match:
        raise LaneError("invalid_token", "공급자의 로컬 토큰 파일 형식을 확인하세요.")
    return match[1].decode("ascii")


def load_or_create_token(home: Path) -> str:
    folder = _folder(home)
    with exclusive_lock(folder / ".token.lock", time.monotonic() + 3):
        try:
            return _read_token(folder)
        except FileNotFoundError:
            pass
        value = secrets.token_urlsafe(32)
        with staged_bytes(folder, (value + "\n").encode("ascii")) as staged:
            try:
                os.link(staged, folder / "token")
            except FileExistsError:
                pass
        sync_directory(folder)
        return _read_token(folder)


def probe_health(port: int, token: str, *, timeout: float = 1.5) -> dict | None:
    checked_port(port)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        try:
            conn.connect()
        except OSError:
            return None
        try:
            conn.request("GET", "/health", headers={"Host": f"127.0.0.1:{port}", "Connection": "close"})
            response = conn.getresponse()
            if response.status == 200:
                raw = response.read(16385)
                if len(raw) <= 16384:
                    data = json.loads(raw)
                    if (isinstance(data, dict) and data.get("service") == SERVICE
                            and data.get("instance") == health_instance(token)):
                        return {"state": "ours", "data": data}
            return {"state": "foreign", "status": response.status}
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            # TCP 연결이 성립했으므로 비어 있는 포트로 취급하지 않는다.
            return {"state": "foreign"}
    finally:
        conn.close()


def _in_use(port):
    return LaneError("port_in_use", f"127.0.0.1:{port} 포트를 다른 프로그램이 사용 중입니다.")


def _ours(port, token, deadline):
    remaining = max(0.01, deadline - time.monotonic())
    result = probe_health(port, token, timeout=min(1.5, remaining))
    if result is None:
        return None
    if result["state"] != "ours":
        raise _in_use(port)
    return result["data"]


def _start_timeout():
    return LaneError("provider_start_timeout", "공급자 기동 시간이 초과됐습니다. provider/daemon.log를 확인하세요.")


def _pause(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _start_timeout()
    time.sleep(min(0.1, remaining))


def _append_log(path):
    try:
        fd = _existing_fd(path, os.O_WRONLY | os.O_APPEND, private=True)
    except FileNotFoundError:
        try:
            os.close(_new_fd(path))
        except FileExistsError:
            pass
        fd = _existing_fd(path, os.O_WRONLY | os.O_APPEND, private=True)
    return os.fdopen(fd, "ab", buffering=0)


def _spawn(home, folder, port):
    flags = 0
    if os.name == "nt":
        flags = (subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
                 | subprocess.CREATE_BREAKAWAY_FROM_JOB)
    args = [sys.executable, "-I", "-X", "utf8", "-B", str(runner.ROOT / "run_mcp.py"),
            "provider", "--port", str(port)]
    with _append_log(folder / "daemon.log") as log:
        try:
            return subprocess.Popen(
                args, cwd=runner.ROOT, env=dict(os.environ, BRIDGE_MCP_HOME=str(home)),
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log, close_fds=True,
                start_new_session=os.name == "posix", creationflags=flags,
            )
        except OSError:
            raise LaneError("provider_start_failed", "독립 공급자 프로세스를 시작하지 못했습니다.") from None


def ensure_running(home: Path, port: int = DEFAULT_PORT, *, autostart: bool = True,
                   timeout: float = 12.0) -> tuple[str, dict]:
    checked_port(port)
    if not math.isfinite(timeout) or timeout <= 0:
        raise LaneError("configuration", "공급자 기동 대기 시간을 확인하세요.")
    deadline = time.monotonic() + timeout
    home = absolute_path(home)
    token = load_or_create_token(home)
    if (data := _ours(port, token, deadline)) is not None:
        return token, data
    if not autostart:
        raise LaneError("provider_stopped", "로컬 세션 공급자가 실행 중이지 않습니다.")

    folder = _folder(home)
    marker = folder / "start.lock"
    # 별도 OS 잠금으로 오래된 start.lock 검사·제거와 새 잠금 생성을 직렬화한다.
    with exclusive_lock(folder / ".start.guard", deadline):
        while True:
            if (data := _ours(port, token, deadline)) is not None:
                return token, data
            if time.monotonic() >= deadline:
                raise _start_timeout()
            try:
                fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _BINARY | _NOFOLLOW, 0o600)
            except FileExistsError:
                try:
                    info = _checked(marker, directory=False, private=True)
                    if time.time() - info.st_mtime > 15:
                        marker.unlink()
                        continue
                except FileNotFoundError:
                    continue
                _pause(deadline)
            else:
                identity = os.fstat(fd)
                os.close(fd)
                break

        proc = None
        ready = False
        try:
            if (data := _ours(port, token, deadline)) is not None:
                return token, data
            proc = _spawn(home, folder, port)
            while True:
                if (data := _ours(port, token, deadline)) is not None:
                    ready = True
                    threading.Thread(target=proc.wait, daemon=True).start()
                    return token, data
                if proc.poll() is not None:
                    raise LaneError("provider_start_failed", "공급자가 기동 중 종료됐습니다. provider/daemon.log를 확인하세요.")
                _pause(deadline)
        finally:
            try:
                if proc is not None and not ready and proc.poll() is None:
                    with suppress(OSError):
                        proc.terminate()
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        with suppress(OSError):
                            proc.kill()
                        threading.Thread(target=proc.wait, daemon=True).start()
            finally:
                with suppress(FileNotFoundError):
                    if os.path.samestat(identity, marker.lstat()):
                        marker.unlink()


def _stop_ticket(token, port, pid, stamp):
    payload = f"{SERVICE}/stop/{port}/{pid}/{stamp}".encode("ascii")
    signature = hmac.new(token.encode("ascii"), payload, hashlib.sha256).hexdigest()
    return f"{stamp}.{signature}"


def valid_stop_ticket(ticket, token, port, pid):
    if not isinstance(ticket, str) or not re.fullmatch(r"[0-9]{1,12}\.[a-f0-9]{64}", ticket):
        return False
    stamp = int(ticket.split(".", 1)[0])
    return (abs(time.time() - stamp) <= 5 and
            hmac.compare_digest(ticket, _stop_ticket(token, port, pid, stamp)))


def _launchctl(*args):
    try:
        return subprocess.run(["/bin/launchctl", *args], stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=6, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None


def _bootout_pid(pid):
    if sys.platform != "darwin":
        return False
    target = f"gui/{os.getuid()}/{LABEL}"
    info = _launchctl("print", target)
    if info is None or info.returncode or not re.search(
            rb"(?m)^[ \t]*pid = " + str(pid).encode("ascii") + rb"[ \t]*$", info.stdout):
        return False
    result = _launchctl("bootout", target)
    return result is not None and result.returncode == 0


def stop_daemon(home: Path, port: int = DEFAULT_PORT) -> bool:
    checked_port(port)
    try:
        folder = _folder(home, create=False)
        with exclusive_lock(folder / ".token.lock", time.monotonic() + 3):
            token = _read_token(folder)
    except FileNotFoundError:
        return False
    result = probe_health(port, token)
    if not result or result["state"] != "ours":
        return False
    pid = result["data"].get("pid")
    if type(pid) is not int or pid <= 1 or pid == os.getpid():
        return False

    if not _bootout_pid(pid):
        # 공개 health 지문과 PID만으로 타 프로세스에 OS 신호를 보내지 않는다.
        # 포트가 교체되어도 수신자는 토큰이나 재사용 가능한 인증 정보를 받지 않는다.
        ticket = _stop_ticket(token, port, pid, int(time.time()))
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        try:
            conn.request("POST", STOP_PATH, body=b"", headers={
                "Host": f"127.0.0.1:{port}", "X-Codex-Bridge-Stop": ticket, "Connection": "close",
            })
            if conn.getresponse().status != 202:
                raise LaneError("provider_stop_failed", "실행 중인 공급자가 종료 요청을 승인하지 않았습니다.")
        except (OSError, http.client.HTTPException):
            if probe_health(port, token) is not None:
                raise LaneError("provider_stop_failed", "공급자 종료 응답을 확인할 수 없습니다.") from None
        finally:
            conn.close()
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        current = probe_health(port, token, timeout=0.4)
        if current is None:
            return True
        if current["state"] != "ours":
            raise _in_use(port)
        time.sleep(0.1)
    raise LaneError("provider_stop_timeout", "공급자가 포트를 해제할 때까지 기다리다 시간이 초과됐습니다.")


def launch_agent_plist(bridge_script: Path, home: Path, port: int = DEFAULT_PORT) -> str:
    script = absolute_path(bridge_script)
    home = absolute_path(home)
    log = str(home / "provider" / "launchd.log")
    data = {"Label": LABEL,
            "ProgramArguments": ["/bin/bash", str(script), "provider", "--port", str(checked_port(port))],
            "RunAtLoad": True, "KeepAlive": True, "Umask": 0o077,
            "EnvironmentVariables": {"BRIDGE_MCP_HOME": str(home)},
            "StandardOutPath": log, "StandardErrorPath": log}
    return plistlib.dumps(data, fmt=plistlib.FMT_XML, sort_keys=False).decode("utf-8")


def install_launch_agent(bridge_script: Path, home: Path, port: int = DEFAULT_PORT) -> dict:
    if sys.platform != "darwin":
        return {"installed": False, "loaded": False, "fallback": "provider-auth"}
    from .chatgpt_register import is_managed_script

    script = absolute_path(bridge_script)
    home = absolute_path(home)
    payload = launch_agent_plist(script, home, port).encode("utf-8")
    folder = _folder(home)
    with _append_log(folder / "launchd.log"):
        pass
    library = checked_directory(Path.home() / "Library")
    agents = checked_directory(library / "LaunchAgents", create=True)
    path = agents / (LABEL + ".plist")
    info = {"installed": True, "loaded": False, "label": LABEL, "plist_path": str(path),
            "fallback": "provider-auth"}
    with exclusive_lock(folder / ".launch-agent.lock", time.monotonic() + 10):
        try:
            old = read_checked(path, private=False)
        except FileNotFoundError:
            old = None
        if old is not None:
            try:
                previous = plistlib.loads(old)
                args = previous["ProgramArguments"]
                if not isinstance(args, list) or previous.get("Label") != LABEL:
                    raise ValueError
                if previous.get("Program", args[0]) != args[0]:
                    raise ValueError
                rest = args[1:] if args[:1] == ["/bin/bash"] else args
                if len(rest) == 2 and rest[1] == "provider":
                    valid_args = True
                elif len(rest) == 4 and rest[1:3] == ["provider", "--port"]:
                    checked_port(int(rest[3]))
                    valid_args = True
                else:
                    valid_args = False
                owned = valid_args and (rest[0] == str(script) or is_managed_script(rest[0]))
            except (ValueError, TypeError, KeyError, IndexError, LaneError, plistlib.InvalidFileException):
                owned = False
            if not owned:
                raise LaneError("config_conflict", "같은 이름의 다른 LaunchAgent가 있습니다.")
        token = load_or_create_token(home)
        live = probe_health(port, token)
        if live and live["state"] != "ours":
            raise _in_use(port)
        if old != payload:
            with staged_bytes(agents, payload) as staged:
                if old is None:
                    os.link(staged, path)
                else:
                    if read_checked(path, private=False) != old:
                        raise LaneError("config_changed", "LaunchAgent 설정이 작업 중 바뀌었습니다.")
                    os.replace(staged, path)
            sync_directory(agents)
        domain = f"gui/{os.getuid()}"
        gui = _launchctl("print", domain)
        if gui is None or gui.returncode:
            return info
        _launchctl("bootout", domain, str(path))
        live = probe_health(port, token)
        if live:
            if live["state"] != "ours":
                raise _in_use(port)
            if not stop_daemon(home, port):
                return info
        result = _launchctl("bootstrap", domain, str(path))
        if result is not None and result.returncode == 0:
            info.update(loaded=True, fallback=None)
        return info
