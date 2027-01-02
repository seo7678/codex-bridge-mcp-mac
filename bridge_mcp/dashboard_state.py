"""로컬 브리지의 요청 메타데이터. 요청 본문과 실행 핸들은 저장하지 않는다."""

from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading

from . import runner
from .errors import LaneError


_LIMIT = 120
_THREAD_LOCK = threading.RLock()
_TRANSPORTS = ("stdio", "http", "session")
_LANES = frozenset(("opencode_free", "opencode_go", "opendesign_go", "dot_astra",
                    "deepseek_auto", "other"))
_MODELS = _LANES | frozenset((
    "gpt-6.3-astra", "gpt-6.2-astra", "gpt-6-astra", "gpt-6.2-sol",
    "bridge-dot-gpt-6.3-astra", "bridge-dot-gpt-6.2-astra",
    "bridge-dot-gpt-6-astra", "bridge-dot-gpt-6.2-sol",
    "bridge-deepseek-auto", "bridge-deepseek-free", "bridge-opendesign-go", "bridge-opencode-go",
    "deepseek-v4.1-flash-auto", "deepseek-v4.1-flash-free", "deepseek-v4.1-flash",
    "deepseek-v4.1-flash-eco-1214", "deepseek-v4.1-flash-1214", "deepseek_free",
    "dot_astra_parallel",
))
_LEVELS = frozenset(("low", "middle", "medium", "high", "xhigh", "max", "ultra", "other"))
_CODES = frozenset("""
access_denied answer_limit attachment_limit auth_required browser_unavailable busy cancelled
configuration config_conflict conversion_failed dependency_missing disconnected duplicate_file
empty_answer fallback_unavailable file_download file_too_large free_context free_cooldown
free_outage free_quota go_context go_outage go_quota incompatible_codex interrupted invalid_action
invalid_artifact invalid_effort invalid_file invalid_file_indices invalid_key invalid_lane
invalid_media invalid_model invalid_prompt invalid_request invalid_response invalid_session
invalid_workspace_file login_failed managed_config media_limit missing_result model_mismatch
model_not_found not_configured opencode_go_unavailable provider_unavailable quota_declined
quota_linked quota_login quota_storage rate_limited replay session_busy session_limit
shutting_down terminal_required timeout tls_error tool_failed tool_limit transcription_failed
transcription_required unknown_session unsupported_file upstream_error worker_failed other
""".split())
_REF = re.compile(r"req-[a-f0-9]{32}\Z")
_STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z\Z", re.ASCII)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _enum(value, allowed):
    return value if isinstance(value, str) and value in allowed else "other"


def public_code(value):
    return None if value is None else _enum(value, _CODES)


def _ref(request_id):
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("요청 ID가 필요합니다.")
    digest = hashlib.sha256(b"bridge-dashboard-request\0" + request_id.encode("utf-8")).hexdigest()
    return "req-" + digest[:32]


def _count(value):
    if type(value) is not int or value < 0:
        raise ValueError
    return value


def _stamp(value, *, nullable=False):
    if nullable and value is None:
        return None
    if not isinstance(value, str) or not _STAMP.fullmatch(value):
        raise ValueError
    return value


def _empty_today():
    return {"total": 0, "done": 0, "error": 0, "by_lane": {}, "by_provider": {}}


def _empty(day):
    return {"version": 1, "day": day, "today": _empty_today(), "active": {}, "recent": [],
            "transports": dict.fromkeys(_TRANSPORTS), "catalog_served_at": None,
            "app_observed_at": None}


def _unsafe():
    return LaneError("configuration", "대시보드 상태 파일의 형식, 소유자와 권한을 확인하세요.")


def _open_private(path, flags):
    if runner._linked(path):
        raise _unsafe()
    fd = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
                 | getattr(os, "O_BINARY", 0), 0o600)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or runner._linked(path)
                or not os.path.samestat(info, path.lstat())
                or (os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
            raise _unsafe()
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def _file_lock(folder):
    # 잠금은 교체되는 JSON inode가 아니라 수명이 고정된 별도 파일에 건다.
    fd = _open_private(folder / "activity.lock", os.O_RDWR | os.O_CREAT)
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
    finally:
        os.close(fd)


def _event(row, *, live):
    ref = row["request_id"]
    if not isinstance(ref, str) or not _REF.fullmatch(ref):
        raise ValueError
    event = {
        "request_id": ref, "transport": _enum(row["transport"], _TRANSPORTS),
        "model_id": _enum(row["model_id"], _MODELS), "lane": _enum(row["lane"], _LANES),
        "effort": _enum(row["effort"], _LEVELS), "started_at": _stamp(row["started_at"]),
        "state": "running",
    }
    if not live:
        state = row["state"]
        if state not in ("done", "error", "cancelled", "disconnected"):
            raise ValueError
        event.update(state=state, finished_at=_stamp(row["finished_at"]),
                     duration_ms=_count(row["duration_ms"]),
                     provider=None if row["provider"] is None else _enum(row["provider"], _LANES),
                     fallback_reason=public_code(row["fallback_reason"]),
                     error_code=public_code(row["error_code"]))
    return event


def _read(path, day):
    try:
        fd = _open_private(path, os.O_RDONLY)
    except FileNotFoundError:
        return _empty(day)
    try:
        with os.fdopen(fd, "r", encoding="utf-8") as stream:
            raw = json.load(stream)
        if raw["version"] != 1 or not isinstance(raw["recent"], list):
            raise ValueError
        result = _empty(day)
        for key, row in raw["active"].items():
            item = _event(row, live=True)
            if item["request_id"] != key:
                raise ValueError
            result["active"][key] = item
        result["recent"] = [_event(row, live=False) for row in raw["recent"][:_LIMIT]]
        result["transports"] = {t: _stamp(raw["transports"].get(t), nullable=True)
                                for t in _TRANSPORTS}
        for key in ("catalog_served_at", "app_observed_at"):
            result[key] = _stamp(raw[key], nullable=True)
        if raw["day"] == day:
            today = raw["today"]
            totals = {k: _count(today[k]) for k in ("total", "done", "error")}
            by_lane = today["by_lane"]
            if not isinstance(by_lane, dict) or by_lane.keys() - _LANES:
                raise ValueError
            totals["by_lane"] = {k: _count(v) for k, v in by_lane.items()}
            by_provider = today.get("by_provider", {})
            if not isinstance(by_provider, dict) or by_provider.keys() - _LANES:
                raise ValueError
            totals["by_provider"] = {k: _count(v) for k, v in by_provider.items()}
            if totals["total"] != totals["done"] + totals["error"] or (
                    totals["total"] != sum(totals["by_lane"].values())):
                raise ValueError
            if totals["by_provider"] and totals["total"] != sum(totals["by_provider"].values()):
                raise ValueError
            result["today"] = totals
        return result
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise _unsafe() from None


def _save(path, data):
    fd, name = tempfile.mkstemp(prefix=".activity-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            if os.name == "posix":
                os.fchmod(stream.fileno(), 0o600)
            json.dump(data, stream, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def _transaction(write=False):
    try:
        with _THREAD_LOCK:
            folder = runner.ensure_private_dir(runner.ensure_state_dir() / "dashboard", auto_chmod=True)
            path = folder / "activity.json"
            with _file_lock(folder):
                now = utc_now()
                data = _read(path, now[:10])
                yield data, now
                if write:
                    _save(path, data)
    except OSError:
        raise LaneError("configuration", "대시보드 활동 기록을 열거나 저장할 수 없습니다.") from None


def record_start(request_id: str, *, transport: str, model_id: str, lane: str, effort: str) -> None:
    key = _ref(request_id)
    with _transaction(write=True) as (data, now):
        if key in data["active"] or any(e["request_id"] == key for e in data["recent"]):
            return
        data["active"][key] = {
            "request_id": key, "started_at": now, "state": "running",
            "transport": _enum(transport, _TRANSPORTS), "model_id": _enum(model_id, _MODELS),
            "lane": _enum(lane, _LANES), "effort": _enum(effort, _LEVELS),
        }
        if transport in _TRANSPORTS:
            data["transports"][transport] = now
        if transport == "session":
            data["app_observed_at"] = now


def record_finish(request_id: str, *, provider: str | None, state: str, duration_ms: int,
                  fallback_reason: str | None = None, error_code: str | None = None) -> None:
    key = _ref(request_id)
    with _transaction(write=True) as (data, now):
        row = data["active"].pop(key, None)
        if row is None:
            return
        if state in ("done", "success", "succeeded", "completed", "ok"):
            outcome = "done"
        elif state in ("cancelled", "canceled"):
            outcome = "cancelled"
        elif state in ("disconnect", "disconnected"):
            outcome = "disconnected"
        else:
            outcome = "error"
        row.update(state=outcome, finished_at=now,
                   duration_ms=max(0, duration_ms) if type(duration_ms) is int else 0,
                   provider=None if provider is None else _enum(provider, _LANES),
                   fallback_reason=public_code(fallback_reason), error_code=public_code(error_code))
        data["recent"].insert(0, row)
        del data["recent"][_LIMIT:]
        tally = data["today"]
        tally["total"] += 1
        tally["done" if outcome == "done" else "error"] += 1
        lane = row["lane"]
        tally["by_lane"][lane] = tally["by_lane"].get(lane, 0) + 1
        served = row["provider"] or lane
        tally.setdefault("by_provider", {})[served] = tally["by_provider"].get(served, 0) + 1
        if row["transport"] in _TRANSPORTS:
            data["transports"][row["transport"]] = now


def record_catalog_served() -> None:
    with _transaction(write=True) as (data, now):
        data["catalog_served_at"] = data["transports"]["session"] = now


def record_mcp_heartbeat(transport: str) -> None:
    if transport in _TRANSPORTS:
        with _transaction(write=True) as (data, now):
            data["transports"][transport] = now


def snapshot() -> dict:
    with _transaction() as (data, now):
        return {
            "observed_at": now,
            "live": sorted(data["active"].values(), key=lambda row: row["started_at"], reverse=True),
            "recent": data["recent"], "today": data["today"], "transports": data["transports"],
            "catalog_served_at": data["catalog_served_at"], "app_observed_at": data["app_observed_at"],
        }
