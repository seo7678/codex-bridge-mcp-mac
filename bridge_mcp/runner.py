"""Give each provider a fresh interpreter, a bounded environment and private state."""
import json
import os
from pathlib import Path
import subprocess
import sys

from .errors import LaneError

ROOT = Path(__file__).resolve().parents[1]
VENDOR = ROOT / "vendor" / "bridge"
LANES = ("opencode_free", "opendesign_go", "dot_astra")
_OPTS = ("BRIDGE_MCP_ALLOW_OPENDESIGN_GO", "BRIDGE_MCP_OPENDESIGN_KEY")
_ALLOWED = ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT",
            "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "LANG", "LC_ALL",
            "DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")


def state_dir() -> Path:
    raw = Path(os.environ.get("BRIDGE_MCP_HOME", ROOT / ".bridge-state"))
    # Never point an MCP process at the live bridge, even by a directory link.
    home = raw.resolve()
    blocked = {".codex-bridge", ".codex", ".claude", "codex-bridge"}
    if (not raw.is_absolute() or raw != home or home == Path.home().resolve()
            or blocked.intersection(s.casefold() for s in home.parts)
            or home == Path(home.anchor) or home == ROOT or home.is_relative_to(VENDOR)):
        raise LaneError("configuration", "BRIDGE_MCP_HOME에 새 전용 절대 경로를 지정하세요.")
    return home


def worker_env(lane: str, home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in _ALLOWED}
    paths = []
    for entry in os.get_exec_path():
        path = Path(entry)
        if (path.is_absolute() and not {".codex-bridge", "codex-bridge"}.intersection(
                part.casefold() for part in path.parts)):
            paths.append(entry)
    if sys.platform == "darwin":
        # GUI clients commonly launch without the Apple Silicon Homebrew path.
        for candidate in ("/usr/bin", "/bin", "/usr/sbin", "/sbin", "/opt/homebrew/bin"):
            if candidate not in paths:
                paths.append(candidate)
    env["PATH"] = os.pathsep.join(paths)
    env["CODEX_BRIDGE_PROMPT_LEDGER"] = "0"
    for name in ("HOME", "USERPROFILE", "CODEX_BRIDGE_HOME", "BRIDGE_MCP_HOME",
                 "LOCALAPPDATA", "APPDATA", "TMP", "TEMP", "TMPDIR"):
        env[name] = str(home)
    for name in ("DATA", "STATE", "CONFIG", "CACHE"):
        env[f"XDG_{name}_HOME"] = str(home / name.lower())
    if lane == "opendesign_go":
        env.update({k: os.environ[k] for k in _OPTS if k in os.environ})
    return env


def invoke(lane: str, action: str = "status", prompt: str = "", effort: str | None = None):
    if lane not in LANES or action not in ("status", "generate", "login"):
        raise LaneError("invalid_lane", "지원하지 않는 요청입니다.")
    if action == "login" and lane != "dot_astra":
        raise LaneError("invalid_lane", "로그인 경로가 잘못되었습니다.")
    timeout = {"status": 15, "login": 360, "generate": 1020 if lane == "dot_astra" else 180}[action]
    try:
        home = state_dir()
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Avoid implicit cwd imports, inherited API keys and arguments in process lists.
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(ROOT / "bridge_mcp" / "worker.py")],
            cwd=home, env=worker_env(lane, home), timeout=timeout, check=True,
            input=json.dumps([lane, action, prompt, effort]).encode("ascii"),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        data = json.loads(result.stdout)
        if "error" in data:
            raise LaneError(data["error"], data["message"])
        return data["value"]
    except subprocess.TimeoutExpired:
        raise LaneError("timeout", "호출 대기 시간이 초과됐습니다. 자동 재시도하지 않습니다.") from None
    except (subprocess.SubprocessError, OSError, ValueError, TypeError, KeyError):
        raise LaneError("worker_failed", "독립 실행 환경 및 패키지 설치를 확인하세요.") from None
