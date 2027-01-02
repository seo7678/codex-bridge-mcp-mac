"""Give each provider a fresh interpreter, a bounded environment and private state."""
from contextlib import suppress
import json
import os
from pathlib import Path
import queue
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata

from . import browser as browser_mod
from .effort import normalize_dot_model
from .errors import LaneError

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor" / "bridge"
LANES = ("opencode_free", "opencode_go", "opendesign_go", "dot_astra")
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
    if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
        return True
    if os.name == "nt":
        try:
            return bool(getattr(path.lstat(), "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)
        except FileNotFoundError:
            pass
    return False


def _state_path(raw: Path, *, isolated_home=False) -> Path:
    if not raw.is_absolute() or ".." in raw.parts or _BLOCKED.intersection(_parts(raw)):
        raise LaneError("configuration", _BAD_HOME)
    try:
        candidate = raw.parent.resolve() / raw.name
        if (_linked(candidate) or candidate == Path(candidate.anchor)
                or _BLOCKED.intersection(_parts(candidate))):
            raise LaneError("configuration", _BAD_HOME)
        user_home = Path.home().resolve()
        protected = [ROOT, *ROOT.parents, *user_home.parents]
        if not isolated_home or candidate != user_home:
            protected.append(user_home)
        if any(_same_or_alias(candidate, path) for path in protected):
            raise LaneError("configuration", _BAD_HOME)
        if any(_same_or_alias(p, VENDOR) for p in (candidate, *candidate.parents)):
            raise LaneError("configuration", _BAD_HOME)
        return candidate
    except (OSError, RuntimeError, ValueError):
        raise LaneError("configuration", _BAD_HOME) from None


def state_dir() -> Path:
    """Canonicalize system aliases such as /tmp, but never follow a linked state leaf."""
    return _state_path(Path(os.environ.get("BRIDGE_MCP_HOME", ROOT / ".bridge-state")))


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
            if base := confstr(65537):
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
    from .lane_keys import ENV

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
    for name in ENV.get(lane, ()):
        if name in os.environ:
            env[name] = os.environ[name]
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


def _track_windows_archive(proc: subprocess.Popen) -> None:
    try:
        import pywintypes
        import win32job
    except ImportError:
        return
    job = None
    try:
        job = win32job.CreateJobObject(None, "")
        kind = win32job.JobObjectExtendedLimitInformation
        info = win32job.QueryInformationJobObject(job, kind)
        info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        win32job.SetInformationJobObject(job, kind, info)
        win32job.AssignProcessToJobObject(job, int(proc._handle))
    except (pywintypes.error, OSError, AttributeError, TypeError, ValueError):
        if job is not None:
            with suppress(pywintypes.error):
                job.Close()
        return
    proc._bridge_archive_job = job


def _close_archive_job(proc: subprocess.Popen, *, terminating: bool = False) -> bool:
    job = vars(proc).get("_bridge_archive_job")
    if job is None:
        return False
    import pywintypes
    import win32job
    try:
        if terminating and sys.executable != getattr(sys, "_base_executable", None):
            info = win32job.QueryInformationJobObject(job, win32job.JobObjectBasicAccountingInformation)
            if info["ActiveProcesses"] < 2:
                return False
        job.Close()
        del proc._bridge_archive_job
        return True
    except (pywintypes.error, OSError):
        return False


def _kill_windows_trees(procs: tuple[subprocess.Popen, ...]) -> None:
    args = []
    for proc in procs:
        if not _close_archive_job(proc, terminating=True) and proc.poll() is None:
            args.extend(("/PID", str(proc.pid)))
    if args:
        with suppress(OSError, subprocess.SubprocessError):
            subprocess.run(["taskkill", *args, "/T", "/F"], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=5,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    for proc in procs:
        _close_archive_job(proc)
        with suppress(OSError):
            if proc.poll() is None:
                proc.kill()
    for proc in procs:
        with suppress(OSError, subprocess.TimeoutExpired):
            proc.wait(timeout=2)
        _close_pipes(proc)


def _kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        _kill_windows_trees((proc,))
        return
    try:
        if os.name == "posix" and hasattr(os, "killpg"):
            if proc.poll() is None:
                from .deepseek import _descendants
                with suppress(OSError, ValueError, subprocess.SubprocessError):
                    proc.send_signal(signal.SIGSTOP)
                    for pid in reversed(_descendants(proc.pid)):
                        with suppress(OSError):
                            os.kill(pid, signal.SIGKILL)
            with suppress(OSError):
                os.killpg(proc.pid, signal.SIGTERM)
            if proc.poll() is None:
                with suppress(OSError):
                    proc.send_signal(signal.SIGCONT)
            with suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=1)
            with suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        else:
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
    if active and os.name == "nt":
        _kill_windows_trees(active)
        return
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
    elif action == "probe":
        from .deepseek import _probe_result

        valid = (isinstance(value, dict) and type(value.get("ok")) is bool
                 and value == _probe_result(value.get("lane"), value.get("error_code")))
    elif action == "session":
        valid = (isinstance(value, dict) and value.keys() == {"thread_id", "text"}
                 and isinstance(value["thread_id"], str) and 0 < len(value["thread_id"]) <= 256
                 and isinstance(value["text"], str) and 0 < len(value["text"].strip()) <= 256000)
    elif action == "plan":
        valid = (isinstance(value, dict) and value.keys() == {"text", "calls"}
                 and isinstance(value["text"], str) and len(value["text"]) <= 256000
                 and isinstance(value["calls"], list) and (value["text"].strip() or value["calls"])
                 and all(isinstance(c, dict) and c.keys() == {"id", "name", "input"}
                         and isinstance(c["id"], str) and isinstance(c["name"], str)
                         and isinstance(c["input"], dict) for c in value["calls"]))
    elif action == "quota":
        valid = (isinstance(value, dict) and value.get("state") in ("ok", "unlinked", "error", "auth", "expired")
                 and not value.keys() - {"state", "http_status", "tier", "balance_usd", "eligible", "windows",
                                         "checked_at", "balance_expires_at", "period_end_at"})
    elif action in ("archive", "quota-login", "quota-disconnect"):
        valid = value is True
    elif action == "convert":
        valid = (isinstance(value, dict) and value.keys() == {"blocks", "mode"}
                 and value["mode"] in ("image", "document", "text", "transcript", "sampled_frames", "sampled_frames+transcript")
                 and isinstance(value["blocks"], list) and bool(value["blocks"])
                 and all(isinstance(b, dict) and b.get("type") in ("text", "image") for b in value["blocks"]))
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
        remaining = 34 * 1024 * 1024 if action == "convert" else _MAX_REPLY
        read = proc.stdout.readline if action in ("login", "quota-login") else proc.stdout.read
        while True:
            raw = read(remaining + 1)
            if not raw or len(raw) > remaining:
                raise _failed()
            remaining -= len(raw)
            data = json.loads(raw)
            if action == "login" and isinstance(data, dict) and data.get("event") == "auth_url":
                _auth_url(data, browser)
                continue
            if action == "quota-login" and isinstance(data, dict) and data.get("event") == "quota_code":
                device, code = data.get("device"), data.get("code")
                if (not isinstance(device, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", device)
                        or not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9]{4,16}", code)
                        or not sys.stderr or not sys.stderr.isatty()):
                    raise _failed()
                print("한도를 조회할 OpenDesign 워크스페이스에서 승인하세요. 코드:", code,
                      f"\nhttps://open-design.ai/cloud/cli/activate?deviceId={device}&userCode={code}",
                      file=sys.stderr, flush=True)
                continue
            replies.put(data)
            return
    except LaneError as exc:
        replies.put(exc)
    except Exception:
        replies.put(_failed())


def _completed_reply(data, lane, action, home):
    from .lane_keys import mark_free_cooldown

    try:
        value = _reply(data, action)
    except LaneError as exc:
        if lane == "opencode_free" and action in ("generate", "plan") and exc.code == "free_quota":
            mark_free_cooldown("free_quota", home=home)
        raise
    if action == "probe":
        if value["lane"] != lane:
            raise _failed()
        if lane == "opencode_free" and value["error_code"] == "free_quota":
            mark_free_cooldown("free_quota", home=home)
    return value


def _run(lane: str, action: str, prompt: str | list | dict, effort: str | None, opts: dict,
         browser: bool, *, scratch: Path | None = None, stop: threading.Event | None = None):
    from . import lane_keys

    if scratch is not None:
        home = scratch
    elif action in ("status", "quota", "quota-disconnect"):
        home = state_dir()
        try:
            _check_private(home)
        except FileNotFoundError:
            pass
        except OSError:
            raise LaneError("configuration", _BAD_HOME) from None
    else:
        home = ensure_state_dir()
    generate_timeout = 1020 if lane == "dot_astra" else 600 if lane in lane_keys.PAID_LANES else 180
    timeout = {"status": 15, "doctor": 30, "login": 360, "session": 1020, "archive": 20,
               "quota": 25, "quota-login": 945, "quota-disconnect": 15,
               "convert": 180}.get(action, generate_timeout)
    proc = None
    finished = False
    try:
        env = worker_env(lane, home)
        if action == "probe" and lane in lane_keys.PAID_LANES:
            flag, name = lane_keys.env_names(lane)
            inherited = env.pop(name, None)
            if prompt["api_key"] is None and env.get(flag) == "1" and inherited:
                # Invalid environment keys follow the same store fallback as resolve_key.
                with suppress(LaneError):
                    prompt = {"api_key": lane_keys.validate_key(inherited)}
        payload = json.dumps([lane, action, prompt, effort, opts], ensure_ascii=True).encode("ascii")
        if action == "convert":
            env.update(HF_HUB_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
            if model := os.environ.get("BRIDGE_MCP_WHISPER_MODEL"):
                env["BRIDGE_MCP_WHISPER_MODEL"] = model
        with _LOCK:
            _check_shutdown()
            if stop is not None and stop.is_set():
                raise LaneError("cancelled", "로컬 워커가 중단되었습니다.")
            proc = subprocess.Popen(
                [sys.executable, "-I", "-B", "-X", "utf8", str(ROOT / "bridge_mcp" / "worker.py")],
                cwd=home if home.is_dir() else ROOT, env=env, stdin=subprocess.PIPE,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=os.name == "posix",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            _ACTIVE.add(proc)
            if os.name == "nt" and action == "archive":
                _track_windows_archive(proc)
        deadline = time.monotonic() + timeout
        replies = queue.SimpleQueue()
        threading.Thread(target=_exchange, args=(proc, payload, action, browser, replies),
                         daemon=True).start()
        while True:
            remaining = deadline - time.monotonic()
            if stop is not None and stop.is_set():
                raise LaneError("cancelled", "로컬 워커가 중단되었습니다.")
            try:
                data = replies.get(timeout=max(0, remaining) if stop is None else max(0, min(.25, remaining)))
                break
            except queue.Empty:
                if stop is None or time.monotonic() >= deadline:
                    raise
        if isinstance(data, LaneError):
            raise data
        code = proc.wait(timeout=max(0, deadline - time.monotonic()))
        finished = True
        if code:
            raise _failed()
        return _completed_reply(data, lane, action, home)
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
                    if os.name == "nt" and action == "archive":
                        _close_archive_job(proc)
                    _close_pipes(proc)
                else:
                    _kill_tree(proc)


def convert_attachment(item: dict) -> dict:
    """Keep native decoders out of the server and of the authenticated provider process."""
    try:
        with tempfile.TemporaryDirectory(prefix="decode-", dir=ensure_state_dir()) as tmp:
            return _run("media", "convert", item, None, {"parent": os.getpid()}, False, scratch=Path(tmp))
    except LaneError as exc:
        if exc.code not in ("worker_failed", "timeout"):
            raise
        raise LaneError("conversion_failed", "첨부 변환에 실패했습니다. 파일 형식과 크기를 확인하세요.") from None


def plan(lane: str, request: dict, effort: str, stop: threading.Event, *,
         model: str | None = None, direct_text: bool = False) -> dict:
    if lane not in LANES:
        raise _failed()
    if model is not None:
        if lane != "dot_astra":
            raise LaneError("invalid_model", "Dot 레인에서만 모델을 선택할 수 있습니다.")
        model = normalize_dot_model(model)
    opts = {"parent": os.getpid(), "model": model}
    if direct_text and lane == "dot_astra":
        opts["direct_text"] = True
    return _run(lane, "plan", request, effort, opts, False, stop=stop)


def probe(lane: str, api_key: str | None = None) -> dict:
    from .deepseek import _probe_result

    if lane not in LANES or lane == "dot_astra":
        return _probe_result("", "invalid_lane")
    try:
        with _LOCK:
            _check_shutdown()
        return _run(lane, "probe", {"api_key": api_key}, None, {"parent": os.getpid()}, False)
    except LaneError as exc:
        return _probe_result(lane, exc.code)


def invoke(lane: str, action: str = "status", prompt: str | list | dict = "",
           effort: str | None = None, *, model: str | None = None):
    with _LOCK:
        _check_shutdown()
    if lane not in LANES or action not in ("status", "generate", "login", "doctor", "session", "archive"):
        raise LaneError("invalid_lane", "지원하지 않는 요청입니다.")
    if action in ("login", "session", "archive") and lane != "dot_astra":
        raise LaneError("invalid_lane", "로그인 경로가 잘못되었습니다.")
    opts = {"parent": os.getpid(), "reauth": False, "browser": True}
    if model is not None:
        if lane != "dot_astra" or action not in ("generate", "session"):
            raise LaneError("invalid_model", "Dot 생성 요청에서만 모델을 선택할 수 있습니다.")
        opts["model"] = normalize_dot_model(model)
    return _run(lane, action, prompt, effort, opts, True)


def quota(action: str = "quota"):
    if action not in ("quota", "quota-login", "quota-disconnect"):
        raise _failed()
    if action == "quota-login" and (not sys.stderr or not sys.stderr.isatty()):
        raise LaneError("terminal_required", "한도 조회 연결은 대화형 터미널에서 실행하세요.")
    return _run("opendesign_quota", action, "", None, {"parent": os.getpid()}, False)


def login(*, reauth: bool = False, browser: bool = True) -> str:
    with _LOCK:
        _check_shutdown()
    opts = {"parent": os.getpid(), "reauth": bool(reauth),
            "browser": bool(browser and sys.platform != "darwin")}
    return _run("dot_astra", "login", "", None, opts, browser)
