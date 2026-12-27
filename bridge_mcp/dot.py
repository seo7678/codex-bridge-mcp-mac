"""One text turn on a new hosted Dot worker, in the isolated lane process."""
from __future__ import annotations

import os
from contextlib import contextmanager, suppress
from pathlib import Path
import ssl
import stat

from . import tls
from .errors import LaneError
from .effort import DOT_MODEL as MODEL, normalize

_LOGIN = "MCP 전용 Dot 로그인이 필요합니다. python -m bridge_mcp dot-login 을 실행하세요."
_INVALID = ("invalid_credentials", "Dot 로그인 파일 또는 계정 고정이 손상되었습니다.")
_INCOMPLETE = ("invalid_response", "Dot 응답이 비어 있거나 불완전합니다.")
_TIMEOUT = ("timeout", "Dot 응답 대기 시간이 초과됐습니다.")
_FAILURES = {
    "dot_refresh_busy": ("refresh_busy", "Dot 토큰 갱신 잠금 대기 시간이 초과됐습니다."),
    "dot_refresh_network": ("network_error", "Dot 인증 서버 연결에 실패했습니다."),
    "dot_refresh_tls": ("tls_error", "Dot TLS 인증서 검증에 실패했습니다."),
    "dot_refresh_failed": ("auth_required", _LOGIN),
    "dot_login_invalid": _INVALID,
    "invalid_dot_binding": _INVALID,
    "unsafe_dot_profile": _INVALID,
    "dot_login_exists": ("already_configured", "유효한 Dot 로그인이 이미 있습니다."),
    "dot_account_changed": ("account_changed", "기존 Dot 로그인과 같은 계정으로 로그인하세요."),
    "dot_login_port_busy": ("login_busy", "Dot 로그인용 로컬 포트 1455를 열 수 없습니다."),
    "dot_login_busy": ("login_busy", "다른 Dot 로그인 작업이 끝난 뒤 다시 시도하세요."),
    "dot_login_timeout": ("timeout", "Dot 로그인 시간이 초과됐습니다."),
    "turn_timeout": _TIMEOUT,
    "deadline": _TIMEOUT,
    "empty_answer": _INCOMPLETE,
    "incomplete_answer": _INCOMPLETE,
    "dot_response_too_large": _INCOMPLETE,
}


def _unavailable(reason: str) -> LaneError:
    if reason in _FAILURES:
        return LaneError(*_FAILURES[reason])
    if reason.endswith("_http_401"):
        return LaneError("auth_required", _LOGIN)
    if reason.endswith("_http_403"):
        return LaneError("access_denied", "Dot 요청이 거부되었습니다.")
    if reason.endswith("_http_429"):
        return LaneError("rate_limited", "Dot 요청 한도에 도달했습니다.")
    if "login" in reason:
        return LaneError("auth_required", _LOGIN)
    return LaneError("upstream_error", "Dot에서 요청을 완료하지 못했습니다.")


def _root() -> Path:
    home = Path(os.environ.get("BRIDGE_MCP_HOME", ""))
    resolved = home.resolve()
    if (not home.is_absolute() or home.is_symlink() or resolved != Path.home().resolve()
            or ".codex-bridge" in resolved.as_posix().lower().split("/")):
        raise LaneError("configuration", "Dot 전용 실행 환경을 확인하세요.")
    root = home / "dot"
    profile = root / "login"
    files = ("auth.json", "account.sha256", "refresh.lock", "refresh.failed")
    for path in (root, profile, *(profile / f for f in files)):
        if path.is_symlink() or path.resolve() != resolved / path.relative_to(home):
            raise LaneError("configuration", "Dot 로그인 경로에 링크를 사용할 수 없습니다.")
        try:
            st = path.lstat()
        except FileNotFoundError:
            continue
        if path in (root, profile):
            if not stat.S_ISDIR(st.st_mode) or (os.name == "posix" and hasattr(os, "geteuid")
                    and (st.st_uid != os.geteuid() or st.st_mode & 0o022)):
                raise LaneError("configuration", "Dot 로그인 디렉터리 소유자와 권한을 확인하세요.")
        elif not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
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


def doctor(lane: str) -> dict:
    _check_lane(lane)
    try:
        root = _root()
        with _backend(root):
            tls.context()
        return {"ok": True, "detail": "Dot 모듈 및 TLS 확인" if _ready(root) else _LOGIN}
    except LaneError as exc:
        return {"ok": False, "detail": exc.message}
    except Exception:
        return {"ok": False, "detail": "Dot 로그인 경로와 모듈 설치를 확인하세요."}


@contextmanager
def _backend(root: Path):
    # hosted calculates STORE at import time. Bind the isolated path first,
    # bypassing the original profile discovery and migration entirely.
    from claude.skills.dot.scripts import dot_refresh

    previous = dot_refresh.profile_root
    missing = object()
    previous_context = getattr(dot_refresh, "context_factory", missing)
    dot_refresh.profile_root = lambda: root
    dot_refresh.context_factory = tls.context
    try:
        from backends.otorii import backend, hosted, login

        try:
            yield hosted, login
        except backend.Unavailable as exc:
            raise _unavailable(str(exc)) from None
    finally:
        dot_refresh.profile_root = previous
        if previous_context is missing:
            del dot_refresh.context_factory
        else:
            dot_refresh.context_factory = previous_context


def sign_in(*, reauth: bool = False, opener=None) -> str:
    """Interactive local CLI action only. Never invoked by an MCP tool."""
    try:
        with _backend(_root()) as (_, login):
            if not reauth and opener is None:
                login.sign_in()
            else:
                login.sign_in(reauth=reauth, opener=opener)
        return "MCP 전용 Dot 로그인이 완료됐습니다."
    except LaneError:
        raise
    except ssl.SSLError:
        raise LaneError("tls_error", "Dot TLS 인증서 검증에 실패했습니다.") from None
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
    except ssl.SSLError:
        raise LaneError("tls_error", "Dot TLS 인증서 검증에 실패했습니다.") from None
    except TimeoutError:
        raise LaneError("timeout", "Dot 응답 대기 시간이 초과됐습니다.") from None
    except Exception:
        raise LaneError("upstream_error", "Dot 연결 또는 응답 처리에 실패했습니다.") from None
