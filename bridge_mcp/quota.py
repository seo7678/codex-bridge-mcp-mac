"""OpenDesign billing for the standalone worker, independent of paid inference.

Only the local CLI may pair/unpair. A lookup is read-only and never returns
identifiers, keys, provider messages or arbitrary strings from an HTTP body.
"""
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import stat
import time

import httpx

from backends.opencode_auth import OpenCodeAccountStore, OpencodeAuthError
from backends.opencode_usage import _reset_at
from . import runner, tls
from .errors import LaneError

_API = "https://amr-api.open-design.ai/api/v1"
_DEVICE = "/cli/device-authorizations"
_SLOT = "od-quota"
_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_CONTROL = re.compile(r"vela_ctrl_[!-~]{6,4086}")
_WINDOWS = {18000: "session", 604800: "weekly"}
_TIERS = ("go", "go_plus", "go_pro", "go_max", "plus", "pro", "max", "free")


class _ControlStore(OpenCodeAccountStore):
    STORE_TYPE = "bridge-mcp-opendesign-quota-v1"
    LABEL = "OpenDesign quota"
    ID_RE = re.compile(r"^od-quota$")

    def __init__(self):
        home = os.environ.get("BRIDGE_MCP_HOME")
        if not home or os.environ.get("CODEX_BRIDGE_HOME") != home or not Path(home).is_absolute():
            raise ValueError("missing worker home")
        super().__init__(Path(home) / "opendesign-quota")
        try:
            runner._check_private(self.directory)
            path = self.path_for(_SLOT)
            info = path.lstat()
        except FileNotFoundError:
            return
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or runner._linked(path)
                or (os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
            raise ValueError("unsafe quota store")


def _credits(value):
    if type(value) not in (int, str) or not re.fullmatch(r"[0-9]{1,16}", str(value)):
        raise ValueError("invalid credits")
    number = int(value)
    if number > 2**53 - 1:
        raise ValueError("unsafe credit count")
    return number


def _balance(value):
    if re.fullmatch(r"-?[0-9]{1,12}(?:\.[0-9]{1,12})?", str(value)):
        return float(value)
    return None


def _utc(timestamp):
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat().replace("+00:00", "Z")


def parse_preflight(data, workspace):
    plan = data.get("codingPlan") if isinstance(data, dict) else None
    if (not isinstance(plan, dict) or not workspace
            or data.get("workspaceId", workspace) != workspace
            or plan.get("workspaceId", workspace) != workspace
            or workspace not in (data.get("workspaceId"), plan.get("workspaceId"))
            or ("workspaceMemberId" in data and "workspaceMemberId" in plan
                and data["workspaceMemberId"] != plan["workspaceMemberId"])):
        raise ValueError("unexpected workspace")
    rows = plan.get("windows")
    if not isinstance(rows, list) or type(plan.get("eligible")) is not bool:
        raise ValueError("unrecognized plan")
    tier = plan.get("tier")
    result = {"tier": tier if tier in _TIERS else "", "balance_usd": _balance(data.get("balanceUsd")),
              "windows": [], "eligible": plan["eligible"]}
    if not plan["eligible"] and not rows:
        return result
    by_duration = {}
    for row in rows:
        span = row.get("durationSeconds") if isinstance(row, dict) else None
        if type(span) is not int or span not in _WINDOWS:
            continue
        used = _credits(row.get("usedCredits"))
        limit = _credits(row.get("limitCredits"))
        left = max(0, limit - used)
        if (not limit or span in by_duration or not plan["eligible"]
                or ("remainingCredits" in row and _credits(row["remainingCredits"]) != left)):
            raise ValueError("inconsistent window")
        by_duration[span] = {"name": _WINDOWS[span], "duration_seconds": span, "used_credits": used,
                             "remaining_credits": left, "limit_credits": limit,
                             "used_percent": 100 * (limit - left) / limit,
                             "reset_at": _reset_at(row.get("resetsAt"))}
    if not by_duration:
        raise ValueError("missing windows")
    result["windows"] = [by_duration[span] for span in sorted(by_duration)]
    return result


def _request(path, *, body=None, control=None, workspace=None):
    headers = {"Accept": "application/json", "User-Agent": "Local-Usage-Client/1.0"}
    if control is not None:
        if not isinstance(control, str) or not _CONTROL.fullmatch(control):
            raise ValueError("invalid control key")
        headers["Authorization"] = "Bearer " + control
    if workspace:
        headers["X-Vela-Workspace-Id"] = workspace
    response = httpx.request("GET" if body is None else "POST", _API + path, headers=headers,
                             json=body, timeout=8, verify=tls.context(), follow_redirects=False, trust_env=False)
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError("invalid reply")
    return data


def _fetch(control, workspace):
    prefix = "/workspaces/" + workspace + "/billing/"
    data = _request(prefix + "preflight", control=control, workspace=workspace)
    # Scoped URL + header: allow an omitted ID, never overwrite a conflicting one.
    data.setdefault("workspaceId", workspace)
    result = parse_preflight(data, workspace)
    try:
        meta = _request(prefix + "snapshot", control=control, workspace=workspace)
    except (httpx.HTTPError, ValueError, LaneError):
        return result
    member = data.get("workspaceMemberId") or data["codingPlan"].get("workspaceMemberId")
    if meta.get("workspaceId") != workspace or (member and meta.get("workspaceMemberId", member) != member):
        return result
    plan, wallet = meta.get("plan"), meta.get("wallet")
    if isinstance(plan, dict):
        result["period_end_at"] = _utc(_reset_at(plan.get("currentPeriodEnd")))
    if isinstance(wallet, dict):
        result["balance_expires_at"] = _utc(_reset_at(wallet.get("expiresAt")))
        if result["balance_usd"] is None:
            result["balance_usd"] = _balance(wallet.get("balanceUsd"))
    return result


def lookup():
    try:
        store = _ControlStore()
        link = store._read(_SLOT)
        if not link:
            return {"state": "unlinked"}
        workspace, key = link.get("label"), link.get("api_key")
        if (not isinstance(workspace, str) or not _ID.fullmatch(workspace)
                or not isinstance(key, str) or not _CONTROL.fullmatch(key)):
            return {"state": "auth"}
        result = _fetch(key, workspace)
        if store._read(_SLOT) != link:  # Disconnected or replaced during the lookup.
            return {"state": "unlinked"}
        now = time.time()
        for window in result["windows"]:
            reset = window["reset_at"]
            if reset is not None and reset <= now:
                return {"state": "expired", "checked_at": _utc(now)}
            window["reset_at"] = _utc(reset)
        return dict(result, state="ok", checked_at=_utc(now))
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        return {"state": "auth" if code in (401, 403) else "error", "http_status": code}
    except (httpx.HTTPError, LaneError, OpencodeAuthError, OSError, TypeError, ValueError, OverflowError):
        return {"state": "error"}


def _approve(emit):
    reply = _request(_DEVICE, body={"cliVersion": "0.0.33", "host": "local-usage-client", "profile": "prod"})
    device, secret, code = (reply.get(k) for k in ("deviceId", "deviceSecret", "userCode"))
    if (not all(isinstance(v, str) for v in (device, secret, code)) or not _ID.fullmatch(device)
            or not re.fullmatch(r"[A-Za-z0-9._-]{1,256}", secret) or not re.fullmatch(r"[A-Za-z0-9]{4,16}", code)
            or not str(reply.get("activationUrl", "")).startswith("https://open-design.ai/")):
        raise ValueError("invalid device authorization")
    now = time.time()
    expires = min(_reset_at(reply.get("expiresAt")) or now + 600, now + 900)
    interval = reply.get("pollIntervalSeconds")
    interval = max(2, min(30, interval)) if type(interval) is int else 3
    if expires <= now:
        raise ValueError("expired device authorization")
    emit({"event": "quota_code", "device": device, "code": code})
    while time.time() + interval < expires:
        time.sleep(interval)
        if time.time() >= expires:
            break
        try:
            reply = _request(_DEVICE + "/" + device + "/token", body={"deviceSecret": secret})
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (400, 409, 428, 429):
                raise
            try:
                body = exc.response.json()
            except ValueError:
                continue
            # Never accept a key carried by a failed response.
            reply = {"status": body.get("status") if isinstance(body, dict) else None}
        if str(reply.get("status")).lower() in ("expired", "denied", "rejected", "cancelled", "canceled"):
            break
        if control := reply.get("controlKey"):
            current = _request("/workspaces/current", control=control)
            workspace = current.get("activeWorkspaceId") or current.get("workspaceId")
            if not isinstance(workspace, str) or not _ID.fullmatch(workspace):
                raise ValueError("missing workspace")
            return control, workspace
    raise LaneError("quota_declined", "OpenDesign 승인이 거절되거나 만료됐습니다.")


def pair(emit):
    try:
        store = _ControlStore()
        if store.path_for(_SLOT).exists():
            raise LaneError("quota_linked", "기존 연결을 quota-disconnect로 해제한 뒤 다시 연결하세요.")
        control, workspace = _approve(emit)
        # No runtime key, inference key or device secret is persisted.
        store.add_account(control, label=workspace, account_id=_SLOT)
        return True
    except (httpx.HTTPError, OpencodeAuthError, OSError, ValueError, TypeError):
        raise LaneError("quota_login", "OpenDesign 한도 조회를 연결하지 못했습니다.") from None


def disconnect():
    try:
        store = _ControlStore()
        if store.path_for(_SLOT).exists() and not store.remove_account(_SLOT):
            raise ValueError("unexpected record")
        return True
    except (OpencodeAuthError, OSError, ValueError):
        raise LaneError("quota_storage", "저장된 한도 조회 연결을 해제하지 못했습니다.") from None
