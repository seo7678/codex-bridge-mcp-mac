"""Give each provider a fresh interpreter, a bounded environment and private state."""
from contextlib import suppress
import json
import os
from pathlib import Path
import queue
import signal
import stat
import subprocess
import sys
import threading
import time
import unicodedata

from . import browser as browser_mod
from .errors import LaneError

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor" / "bridge"
LANES = ("opencode_free", "opendesign_go", "dot_astra")
_OPTS = ("BRIDGE_MCP_ALLOW_OPENDESIGN_GO", "BRIDGE_MCP_OPENDESIGN_KEY")
_ALLOWED = ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT",
            "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "LANG", "LC_ALL",
            "SSL_CERT_FILE", "SSL_CERT_DIR",
            "DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
_BLOCKED = {".codex-bridge", ".codex", ".claude", "codex-bridge"}
_BAD_HOME = "BRIDGE_MCP_HOME에 새 전용 절대 경로를 지정하세요."
_LOCK = threading.Lock()
_ACTIVE: set[subprocess.Popen] = set()
_SHUTTING_DOWN = False
_MAX_REPLY = 4 * 1024 * 1024


def _parts(path: Path) -> tuple[str, ...]:
    return tuple(unicodedata.normalize("NFC", part).casefold() for part in path.parts)


def _same_or_alias(left: Path, right: Path) -> bool:
    if _parts(left) == _parts(right):
        return True
    try:
        return os.path.samefile(left, right)
    except (FileNotFoundError, NotADirectoryError):
        return False


def _linked(path: Path) -> bool:
    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def state_dir() -> Path:
    """Canonicalize system aliases such as /tmp, but never follow a linked state leaf."""
    raw = Path(os.environ.get("BRIDGE_MCP_HOME", ROOT / ".bridge-state"))
    if not raw.is_absolute() or ".." in raw.parts:
        raise LaneError("configuration", _BAD_HOME)
    try:
        candidate = raw.parent.resolve() / raw.name
        if (_linked(candidate) or candidate == Path(candidate.anchor)
                or _BLOCKED.intersection(_parts(candidate))):
            raise LaneError("configuration", _BAD_HOME)
        for protected in (Path.home().resolve(), ROOT):
            if any(_same_or_alias(candidate, p) for p in (protected, *protected.parents)):
                raise LaneError("configuration", _BAD_HOME)
        if any(_same_or_alias(p, VENDOR) for p in (candidate, *candidate.parents)):
            raise LaneError("configuration", _BAD_HOME)
        return candidate
    except (OSError, RuntimeError, ValueError):
        raise LaneError("configuration", _BAD_HOME) from None


def _check_private(path: Path, *, auto_chmod: bool = False) -> None:
    st = path.lstat()
    if _linked(path) or not stat.S_ISDIR(st.st_mode):
        raise LaneError("configuration", _BAD_HOME)
    if os.name != "posix" or not hasattr(os, "geteuid"):
        return
    if st.st_uid != os.geteuid():
        raise LaneError("configuration", f"상태 디렉터리 소유자를 확인하세요: {path}")
    if st.st_mode & 0o022:
        raise LaneError("configuration", f"상태 디렉터리 권한이 안전하지 않습니다(그룹/기타 쓰기 허용): chmod 700 {path}")
    if st.st_mode & 0o055:
        if not auto_chmod:
            raise LaneError("configuration", f"상태 디렉터리 권한을 제한하세요: chmod 700 {path}")
        os.chmod(path, 0o700)
        _check_private(path)


def ensure_private_dir(path: Path, *, auto_chmod: bool = False) -> Path:
    try:
        if _linked(path) or _linked(path.parent):
            raise LaneError("configuration", _BAD_HOME)
        try:
            path.mkdir(mode=0o700, exist_ok=True)
        except FileNotFoundError:
            # mkdir(parents=True) would use the default mode for intermediate directories.
            if path == path.parent:
                raise
            ensure_private_dir(path.parent)
            path.mkdir(mode=0o700, exist_ok=True)
        _check_private(path, auto_chmod=auto_chmod)
        return path
    except (OSError, RuntimeError, ValueError):
        raise LaneError("configuration", _BAD_HOME) from None


def ensure_state_dir() -> Path:
    home = state_dir()
    return ensure_private_dir(home, auto_chmod=home == ROOT / ".bridge-state")


def cli_temp_root() -> Path | None:
    if sys.platform != "darwin":
        return None
    bases = []
    confstr = getattr(os, "confstr", None)
    if confstr:
        with suppress(OSError, ValueError):
            if base := confstr(65537):  # _CS_DARWIN_USER_TEMP_DIR
                bases.append(Path(base))
    bases.append(Path("/private/tmp"))
    for base in bases:
        try:
            base = base.resolve(strict=True)
            if base.is_dir() and not any(
                    (p / ".git").exists() or (p / ".git").is_symlink() for p in (base, *base.parents)):
                return base
        except (OSError, RuntimeError, ValueError):
            continue
    return None


def worker_env(lane: str, home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in _ALLOWED}
    if (os.name == "posix" or sys.platform == "darwin") and not env.get("LANG"):
        env["LANG"] = "en_US.UTF-8"
    paths = []
    for entry in os.get_exec_path():
        path = Path(entry)
        if (path.is_absolute() and not {".codex-bridge", "codex-bridge"}.intersection(
                part.casefold() for part in path.parts)):
            paths.append(entry)
    if sys.platform == "darwin":
        # GUI clients commonly launch without the Apple Silicon Homebrew path.
        for candidate in ("/usr/bin", "/bin", "/usr/sbin", "/sbin", "/opt/homebrew/bin",
                          "/usr/local/bin"):
            if candidate not in paths:
                paths.append(candidate)
    env["PATH"] = os.pathsep.join(paths)
    env["CODEX_BRIDGE_PROMPT_LEDGER"] = "0"
    for name in ("HOME", "USERPROFILE", "CODEX_BRIDGE_HOME", "BRIDGE_MCP_HOME",
                 "LOCALAPPDATA", "APPDATA", "TMP", "TEMP", "TMPDIR", "XDG_RUNTIME_DIR"):
        env[name] = str(home)
    for name in ("DATA", "STATE", "CONFIG", "CACHE"):
        env[f"XDG_{name}_HOME"] = str(home / name.lower())
    if lane == "opendesign_go":
        env.update({k: os.environ[k] for k in _OPTS if k in os.environ})
    if lane == "opencode_free":
        if "BRIDGE_MCP_ALLOW_PATH_OPENCODE" in os.environ:
            env["BRIDGE_MCP_ALLOW_PATH_OPENCODE"] = os.environ["BRIDGE_MCP_ALLOW_PATH_OPENCODE"]
        if tmp := cli_temp_root():
            env["BRIDGE_MCP_CLI_TMP"] = str(tmp)
    return env


def accept_workers() -> None:
    global _SHUTTING_DOWN
    with _LOCK:
        _SHUTTING_DOWN = False


def _check_shutdown() -> None:
    if _SHUTTING_DOWN:
        raise LaneError("shutting_down", "서버가 종료 중입니다.")


def _close_pipes(proc: subprocess.Popen) -> None:
    for pipe in (proc.stdin, proc.stdout, proc.stderr):
        if pipe is not None:
            with suppress(OSError, ValueError):
                pipe.close()


def _kill_tree(proc: subprocess.Popen) -> None:
    try:
        if os.name == "posix" and hasattr(os, "killpg"):
            with suppress(OSError):
                os.killpg(proc.pid, signal.SIGTERM)
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=1)
            # The group can still contain a CLI child after the worker exits.
            with suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        else:
            if os.name == "nt":
                with suppress(OSError, subprocess.SubprocessError):
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
            with suppress(OSError):
                proc.kill()
        with suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=2)
    finally:
        _close_pipes(proc)


def terminate_all() -> None:
    global _SHUTTING_DOWN
    with _LOCK:
        _SHUTTING_DOWN = True
        active = tuple(_ACTIVE)
        _ACTIVE.clear()
    for proc in active:
        _kill_tree(proc)


def _failed() -> LaneError:
    return LaneError("worker_failed", "독립 실행 환경 및 패키지 설치를 확인하세요.")


def _reply(data: dict, action: str):
    if not isinstance(data, dict):
        raise _failed()
    if action == "login" and any(isinstance(s, str) and "https://auth.openai.com/" in s
                                 for s in data.values()):
        raise _failed()
    if "error" in data:
        if not isinstance(data["error"], str) or not isinstance(data.get("message"), str):
            raise _failed()
        raise LaneError(data["error"], data["message"])
    if data.keys() != {"value"}:
        raise _failed()
    value = data["value"]
    if action == "status":
        valid = (isinstance(value, dict) and isinstance(value.get("configured"), bool)
                 and isinstance(value.get("detail"), str))
    elif action == "doctor":
        valid = isinstance(value, dict) and isinstance(value.get("ok"), bool)
    else:
        valid = action in ("generate", "login") and isinstance(value, str)
    if not valid:
        raise _failed()
    return value


def _auth_url(msg: dict, browser: bool) -> None:
    url = msg.get("url")
    if not browser_mod.valid_login_url(url):
        raise _failed()
    opened = bool(msg.get("opened"))
    if browser and not opened:
        # Browser implementations can raise errors that contain the full URL.
        with suppress(Exception):
            opened = browser_mod.open_login(url)
    if not opened:
        if sys.stderr is None or not sys.stderr.isatty():
            raise LaneError("browser_unavailable", "브라우저를 열 수 없고 대화형 터미널도 아닙니다. "
                            "대화형 터미널에서 --no-browser 로 실행하세요.")
        print("브라우저에서 다음 주소를 열어 Dot 로그인을 완료하세요.", url,
              sep="\n", file=sys.stderr, flush=True)


def _exchange(proc: subprocess.Popen, payload: bytes, action: str, browser: bool,
              replies: queue.SimpleQueue) -> None:
    """Bound both blocking pipe writes and reads by the caller's single deadline."""
    try:
        with proc.stdin:
            proc.stdin.write(payload)
        remaining = _MAX_REPLY
        read = proc.stdout.readline if action == "login" else proc.stdout.read
        while True:
            raw = read(remaining + 1)
            if not raw or len(raw) > remaining:
                raise _failed()
            remaining -= len(raw)
            data = json.loads(raw)
            if action == "login" and isinstance(data, dict) and data.get("event") == "auth_url":
                _auth_url(data, browser)
                continue
            replies.put(data)
            return
    except LaneError as exc:
        replies.put(exc)
    except Exception:
        # This thread must always wake the waiter, including on malformed JSON.
        replies.put(_failed())


def _run(lane: str, action: str, prompt: str, effort: str | None, opts: dict, browser: bool):
    if action == "status":
        home = state_dir()
        try:
            _check_private(home)
        except FileNotFoundError:
            pass
        except OSError:
            raise LaneError("configuration", _BAD_HOME) from None
    else:
        home = ensure_state_dir()
    timeout = {"status": 15, "doctor": 30, "login": 360,
               "generate": 1020 if lane == "dot_astra" else (600 if lane == "opendesign_go" else 180)}[action]
    proc = None
    finished = False
    try:
        payload = json.dumps([lane, action, prompt, effort, opts], ensure_ascii=True).encode("ascii")
        env = worker_env(lane, home)
        with _LOCK:
            _check_shutdown()
            proc = subprocess.Popen(
                [sys.executable, "-I", "-B", "-X", "utf8", str(ROOT / "bridge_mcp" / "worker.py")],
                cwd=home if home.is_dir() else ROOT, env=env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=os.name == "posix",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            _ACTIVE.add(proc)
        deadline = time.monotonic() + timeout
        replies = queue.SimpleQueue()
        threading.Thread(target=_exchange, args=(proc, payload, action, browser, replies),
                         daemon=True).start()
        data = replies.get(timeout=max(0, deadline - time.monotonic()))
        if isinstance(data, LaneError):
            raise data
        code = proc.wait(timeout=max(0, deadline - time.monotonic()))
        finished = True
        if code:
            raise _failed()
        return _reply(data, action)
    except (queue.Empty, subprocess.TimeoutExpired):
        raise LaneError("timeout", "호출 대기 시간이 초과됐습니다. 자동 재시도하지 않습니다.") from None
    except (subprocess.SubprocessError, OSError, ValueError, RecursionError, TypeError):
        raise _failed() from None
    finally:
        if proc is not None:
            with _LOCK:
                owned = proc in _ACTIVE
                _ACTIVE.discard(proc)
            if owned:
                if finished:
                    _close_pipes(proc)
                else:
                    _kill_tree(proc)


def invoke(lane: str, action: str = "status", prompt: str = "", effort: str | None = None):
    with _LOCK:
        _check_shutdown()
    if lane not in LANES or action not in ("status", "generate", "login", "doctor"):
        raise LaneError("invalid_lane", "지원하지 않는 요청입니다.")
    if action == "login" and lane != "dot_astra":
        raise LaneError("invalid_lane", "로그인 경로가 잘못되었습니다.")
    opts = {"parent": os.getpid(), "reauth": False, "browser": True}
    return _run(lane, action, prompt, effort, opts, True)


def login(*, reauth: bool = False, browser: bool = True) -> str:
    with _LOCK:
        _check_shutdown()
    opts = {"parent": os.getpid(), "reauth": bool(reauth),
            "browser": bool(browser and sys.platform != "darwin")}
    return _run("dot_astra", "login", "", None, opts, browser)
