"""Coordinate launchd and detached instances when replacing a desktop release."""
from contextlib import contextmanager, suppress
import os
from pathlib import Path
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
import time

from . import provider_daemon as daemon, runner
from .errors import LaneError


LABEL = "com.codex-bridge-mcp.provider"
LAUNCHCTL = "/bin/launchctl"


def _require(condition, message):
    if not condition:
        raise LaneError("launch_agent", message)


def _path():
    return Path.home() / "Library" / "LaunchAgents" / (LABEL + ".plist")


def _domain():
    return f"gui/{os.getuid()}"


def _ctl(*args):
    try:
        return subprocess.run([LAUNCHCTL, *args], stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=15)
    except FileNotFoundError:
        return None
    except subprocess.TimeoutExpired:
        raise LaneError("launch_agent", "launchctl 응답 시간이 초과됐습니다.") from None


def _job(path):
    result = _ctl("print", f"{_domain()}/{LABEL}")
    if result is None or result.returncode:
        return None
    paths = [line.strip()[7:] for line in result.stdout.splitlines() if line.strip().startswith("path = ")]
    _require(str(path) in paths, "같은 이름의 다른 LaunchAgent가 로드되어 있습니다.")
    return result.stdout


def _read(path):
    parent = path.parent
    if parent.exists() or parent.is_symlink():
        info = parent.lstat()
        _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022,
                 "LaunchAgents 폴더의 소유권과 권한을 확인하세요.")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid() and info.st_nlink == 1
                 and not info.st_mode & 0o022, "기존 LaunchAgent 파일을 안전하게 교체할 수 없습니다.")
        return stream.read()


def _our_script(path):
    if path == runner.ROOT / "scripts" / "bridge-mac.sh":
        return True
    base = Path.home() / "Library" / "Application Support" / "Codex Bridge Desktop"
    parts = path.relative_to(base).parts if path.is_relative_to(base) else ()
    return (len(parts) == 3 and parts[1:] == ("scripts", "bridge-mac.sh")
            and bool(re.fullmatch(r"codex-bridge-mcp-mac-[0-9a-fA-F]{40}", parts[0])))


def _identity(raw):
    try:
        item = plistlib.loads(raw)
        args = item["ProgramArguments"]
        if not isinstance(args, list) or item.get("Program", args[0]) != args[0] or item["Label"] != LABEL:
            raise ValueError
        if args[0] == "/bin/bash":
            args = args[1:]
        script = Path(args[0])
        if args[1:] == ["provider"]:
            port = 8766
        elif len(args) == 4 and args[1:3] == ["provider", "--port"]:
            port = int(args[3])
        else:
            raise ValueError
        home = Path(item["EnvironmentVariables"]["BRIDGE_MCP_HOME"])
        if not (_our_script(script) and home.is_absolute() and ".." not in home.parts and 1 <= port <= 65535):
            raise ValueError
        return script, home.resolve(), port
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, plistlib.InvalidFileException):
        raise LaneError("launch_agent", "같은 이름의 다른 LaunchAgent 파일이 있어 중단했습니다.") from None


def _restore_file(path, previous, current):
    _require(_read(path) == current, "LaunchAgent 파일이 설치 도중 바뀌었습니다.")
    if previous == current:
        return
    if previous is None:
        path.unlink()
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(previous)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            pending.unlink(missing_ok=True)
            raise
    try:
        _require(_read(path) == current, "LaunchAgent 파일이 복구 도중 바뀌었습니다.")
        if current is None:
            os.link(pending, path)
        else:
            os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def _ours(port, token):
    probe = daemon.probe_health(port, token)
    if probe is None:
        return False
    if probe.get("state") != "ours":
        raise LaneError("port_in_use", f"127.0.0.1:{port} 포트를 다른 프로그램이 사용 중입니다.")
    return True


def _bootout(path):
    if _job(path) is None:
        return False
    result = _ctl("bootout", f"{_domain()}/{LABEL}")
    deadline = time.monotonic() + 6
    while _job(path) is not None:
        _require(result is not None and result.returncode == 0 and time.monotonic() < deadline,
                 "기존 LaunchAgent를 내리지 못했습니다.")
        time.sleep(0.1)
    return True


def stop_provider(home, port):
    token = daemon.load_or_create_token(home)
    running = _ours(port, token)
    unloaded = False
    if sys.platform == "darwin":
        path = _path()
        job = _job(path)
        if job is not None:
            raw = _read(path)
            _require(raw is not None, "로드된 LaunchAgent의 원본 파일을 확인할 수 없습니다.")
            _, agent_home, agent_port = _identity(raw)
            if (agent_home, agent_port) == (home.resolve(), port):
                unloaded = _bootout(path)
    if _ours(port, token):
        daemon.stop_daemon(home, port)
    _require(not _ours(port, token), f"기존 공급자가 아직 {port} 포트를 사용 중입니다.")
    return running or unloaded


def _wait_loaded(home, port, path):
    token = daemon.load_or_create_token(home)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        job = _job(path)
        _require(job is not None, "시작 중 LaunchAgent가 내려갔습니다.")
        health = daemon.probe_health(port, token, timeout=0.5)
        if health:
            _require(health.get("state") == "ours", "다른 프로그램이 공급자 포트를 선점했습니다.")
            pid = health["data"].get("pid")
            if type(pid) is int and re.search(rf"(?m)^\s*pid = {pid}\s*$", job):
                return
        time.sleep(0.1)
    raise LaneError("provider_start", "새 LaunchAgent의 공급자가 응답하지 않았습니다.")


@contextmanager
def replacing_agent(home, port, previous_script=None):
    path = _path()
    script = runner.ROOT / "scripts" / "bridge-mac.sh"
    previous = _read(path)
    loaded = _job(path) is not None
    _require(previous is not None or not loaded, "로드된 LaunchAgent의 소유 경로를 확인할 수 없습니다.")
    old_port = port
    if previous is not None:
        previous_script, old_home, old_port = _identity(previous)
        _require(old_home == home.resolve(), "이름이 같은 LaunchAgent가 다른 상태 폴더를 사용하고 있습니다.")
    ports = tuple(dict.fromkeys((old_port, port)))
    token = daemon.load_or_create_token(home)
    running = {number: _ours(number, token) for number in ports}
    plan = daemon.launch_agent_plist(script, home, port)
    planned = plan.encode("utf-8") if isinstance(plan, str) else plan
    env = dict(os.environ, BRIDGE_MCP_HOME=str(home))
    # Idempotent reinstall: if the exact same LaunchAgent is already loaded and serving our port, keep live sessions intact.
    if previous is not None and loaded and old_port == port and plistlib.loads(previous) == plistlib.loads(planned):
        health = daemon.probe_health(port, token, timeout=1.0)
        job = _job(path) or ""
        if health and health.get("state") == "ours":
            pid = health["data"].get("pid")
            if type(pid) is int and re.search(rf"(?m)^\s*pid = {pid}\s*$", job):
                yield {"mode": "launchd", "plist": str(path), "port": port}
                return
    try:
        for number in ports:
            if running[number] or (loaded and number == old_port):
                subprocess.run(["/bin/bash", str(script), "provider-stop", "--port", str(number)],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               env=env, check=True, timeout=35)
        gui_present = Path(LAUNCHCTL).is_file() and (_ctl("print", _domain()) or subprocess.CompletedProcess([], 1)).returncode == 0
        if Path(LAUNCHCTL).is_file():
            result = daemon.install_launch_agent(script, home, port)
            if gui_present and not result.get("loaded"):
                raise LaneError("launch_agent", "macOS LaunchAgent를 GUI 도메인에 등록하지 못했습니다.")
        else:
            path.parent.mkdir(mode=0o700, exist_ok=True)
            _restore_file(path, planned, previous)
        actual = _read(path)
        _require(actual is not None and _identity(actual) == (script, home.resolve(), port),
                 "새 LaunchAgent의 실행 경로를 확인하지 못했습니다.")
        if _job(path) is not None:
            _wait_loaded(home, port, path)
            mode = "launchd"
        else:
            daemon.ensure_running(home, port=port)
            mode = "provider-auth"
        yield {"mode": mode, "plist": str(path), "port": port}
    except BaseException:
        try:
            actual = _read(path)
            _require(actual == previous or actual is None or plistlib.loads(actual) == plistlib.loads(planned),
                     "다른 프로그램이 수정한 LaunchAgent를 보존했습니다.")
            with suppress(LaneError):
                _bootout(path)
            with suppress(LaneError):
                stop_provider(home, port)
            _restore_file(path, previous, actual)
            if loaded:
                result = _ctl("bootstrap", _domain(), str(path))
                _require(result is not None and result.returncode == 0, "이전 LaunchAgent 복구에 실패했습니다.")
                if running[old_port]:
                    _wait_loaded(home, old_port, path)
            for number in ports:
                if running[number] and not (loaded and number == old_port) and not _ours(number, token):
                    launcher = Path(previous_script) if previous_script else script
                    _require(_our_script(launcher) and launcher.is_file(), "이전 공급자 실행기를 찾지 못했습니다.")
                    subprocess.run(["/bin/bash", str(launcher), "provider-auth", "--home", str(home),
                                    "--port", str(number)], stdin=subprocess.DEVNULL,
                                   stdout=subprocess.DEVNULL, env=env, check=True, timeout=20)
        except Exception as recovery:
            print(f"이전 공급자 복구를 확인하지 못했습니다. {recovery}", file=sys.stderr)
        raise
