"""One text turn on a new hosted Dot worker, in the isolated lane process."""
from __future__ import annotations

import os
from contextlib import contextmanager, suppress
from pathlib import Path

from .errors import LaneError
from .effort import DOT_MODEL as MODEL, normalize

_LOGIN = "MCP 전용 Dot 로그인이 필요합니다. python -m bridge_mcp dot-login 을 실행하세요."


def _root() -> Path:
    home = Path(os.environ.get("BRIDGE_MCP_HOME", ""))
    if (not home.is_absolute() or home.resolve() != Path.home().resolve()
            or ".codex-bridge" in home.resolve().as_posix().lower().split("/")):
        raise LaneError("configuration", "Dot 전용 실행 환경을 확인하세요.")
    root = home / "dot"
    profile = root / "login"
    for path in (root, profile, *(profile / f for f in ("auth.json", "account.sha256", "refresh.lock"))):
        if path.resolve() != home.resolve() / path.relative_to(home) or path.is_symlink():
            raise LaneError("configuration", "Dot 로그인 경로에 링크를 사용할 수 없습니다.")
        if path.is_file() and path.stat().st_nlink != 1:
            raise LaneError("configuration", "Dot 로그인 파일에 링크를 사용할 수 없습니다.")
    return root


def _ready(root: Path) -> bool:
    return all((root / "login" / name).is_file() for name in ("auth.json", "account.sha256"))


def _check_lane(lane: str) -> None:
    if lane != "dot_astra":
        raise LaneError("invalid_lane", "지원하지 않는 Dot 모델입니다.")


def status(lane: str) -> dict:
    _check_lane(lane)
    try:
        configured = _ready(_root())
    except (LaneError, OSError, RuntimeError):
        return {"configured": False, "detail": "Dot 전용 로그인 경로를 확인하세요."}
    return {"configured": configured,
            "detail": "Dot 로그인 파일이 있습니다. 유효성은 호출 시 확인합니다." if configured else _LOGIN}


@contextmanager
def _backend(root: Path):
    # hosted calculates STORE at import time. Bind the isolated path first,
    # bypassing the original profile discovery and migration entirely.
    from claude.skills.dot.scripts import dot_refresh

    previous = dot_refresh.profile_root
    dot_refresh.profile_root = lambda: root
    try:
        from backends.otorii import backend, hosted, login

        try:
            yield hosted, login
        except backend.Unavailable as exc:
            reason = str(exc)
            if reason == "dot_login_exists":
                raise LaneError("already_configured", "유효한 Dot 로그인이 이미 있습니다.") from None
            if reason == "dot_account_changed":
                raise LaneError("account_changed", "기존 Dot 로그인과 같은 계정으로 로그인하세요.") from None
            if reason == "dot_login_port_busy":
                raise LaneError("login_busy", "Dot 로그인용 로컬 포트 1455를 열 수 없습니다.") from None
            if reason == "dot_login_timeout":
                raise LaneError("timeout", "Dot 로그인 시간이 초과됐습니다.") from None
            if reason == "dot_login_busy":
                raise LaneError("login_busy", "다른 Dot 로그인 작업이 끝난 뒤 다시 시도하세요.") from None
            if "login" in reason or reason.endswith("_http_401"):
                raise LaneError("auth_required", _LOGIN) from None
            if reason.endswith("_http_429"):
                raise LaneError("rate_limited", "Dot 요청 한도에 도달했습니다.") from None
            if reason == "turn_timeout":
                raise LaneError("timeout", "Dot 응답 대기 시간이 초과됐습니다.") from None
            raise LaneError("upstream_error", "Dot에서 요청을 완료하지 못했습니다.") from None
    finally:
        dot_refresh.profile_root = previous


def sign_in() -> str:
    """Interactive local CLI action only. Never invoked by an MCP tool."""
    try:
        with _backend(_root()) as (_, login):
            login.sign_in()
        return "MCP 전용 Dot 로그인이 완료됐습니다."
    except LaneError:
        raise
    except Exception:
        raise LaneError("login_failed", "Dot 로그인을 완료하지 못했습니다.") from None


def generate(lane: str, prompt: str, effort: str | None = None) -> str:
    _check_lane(lane)
    level = normalize(lane, effort)
    try:
        root = _root()
        if not _ready(root):
            raise LaneError("auth_required", _LOGIN)
        with _backend(root) as (hosted, _):
            client = hosted.Client()
            thread = client.create(MODEL)
            try:
                return client.ask(thread, prompt, MODEL, level)
            finally:
                # Archiving is best effort. Never repeat a submitted turn.
                with suppress(Exception):
                    client.archive(thread)
    except LaneError:
        raise
    except TimeoutError:
        raise LaneError("timeout", "Dot 응답 대기 시간이 초과됐습니다.") from None
    except Exception:
        raise LaneError("upstream_error", "Dot 연결 또는 응답 처리에 실패했습니다.") from None
