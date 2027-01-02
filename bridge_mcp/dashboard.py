"""세션 공급자의 루프백 웹 대시보드. routes()가 반환하는 경로만 로컬 앱에 장착한다."""

from contextlib import contextmanager
from datetime import datetime
from functools import lru_cache
import html
import json
import math
import os
from pathlib import Path
import queue
import re
import secrets
import stat
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qsl, urlencode, urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import browser, dashboard_state, effort, runner, tls
from .errors import LaneError


DASHBOARD_SKINS = (
    ("arcade", "아케이드 · 핑크"), ("pendual", "메탈 · 다이얼"), ("knit", "패널 · 옐로"),
    ("technika2", "펄 · 프리즘"), ("ledger", "모던 · 뉴트럴"), ("aurora", "모던 · 오로라"),
    ("classic", "클래식"),
)
_SKIN_IDS = tuple(key for key, _ in DASHBOARD_SKINS)
_SKIN_CSS = ("fonts.css", "skins.css")
_DECK_CSS = ("deck.css", "pendual.css", "knit.css", "technika2.css",
             "deck-board.css", "deck-console.css", "deck-art.css")
_SKIN_FONTS = {
    "/dashboard-pretendard.woff2": "fonts/PretendardVariable.woff2",
    "/dashboard-exo2-italic.woff2": "fonts/Exo2-Italic.woff2",
    "/dashboard-cinzel.woff2": "fonts/Cinzel.woff2",
    "/dashboard-nunito.woff2": "fonts/Nunito.woff2",
    "/dashboard-outfit.woff2": "fonts/Outfit.woff2",
}
_SKIN_MARKS = {f"/dashboard-mark-{name}.png": f"marks/{name}.png" for name in (
    "claude", "codex", "antigravity", "gemini", "opencode", "opencode-dark",
    "commandcode", "chatgpt", "exa", "pendual", "knit", "technika2", "technika2-pop",
)}
SKIN_ASSET_PATHS = frozenset((*_SKIN_FONTS, *_SKIN_MARKS))
_ASSETS = Path(__file__).resolve().with_name("dashboard_assets")
_AUTO = ("opencode_free", "opencode_go", "opendesign_go")
_ALL_LANES = (*_AUTO, "dot_astra")
_MODEL_LANE = {
    "bridge-deepseek-auto": "deepseek_auto", "bridge-deepseek-free": "opencode_free",
    "bridge-opendesign-go": "opendesign_go", "bridge-opencode-go": "opencode_go",
}
_PREFIX = "/api/dashboard/"
DASHBOARD_HEADER = "x-codex-bridge-dashboard"
_KEY_ACTIONS = {
    "deepseek/" + slug + suffix: (lane, suffix)
    for slug, lane in (("opendesign", "opendesign_go"), ("opencode-go", "opencode_go"))
    for suffix in ("", "/enable", "/clear")
}
_QUOTA_BASE = "deepseek/opendesign/"
_POST = {*_KEY_ACTIONS, "deepseek/check", "dot/login", "setup/apply",
         *(_QUOTA_BASE + action for action in ("quota-login", "quota-refresh", "quota-disconnect"))}
_GET = {"status", "models", "doctor", "activity"}
_LIMIT = 8192


@lru_cache(maxsize=72)
def _asset_bytes(name, mtime, size):
    return (_ASSETS / name).read_bytes()


def _asset(name):
    info = (_ASSETS / name).stat()
    return _asset_bytes(name, info.st_mtime_ns, info.st_size)


def skin_asset(path: str):
    name = _SKIN_FONTS.get(path) or _SKIN_MARKS.get(path)
    if name is None:
        return None
    return ("font/woff2" if path in _SKIN_FONTS else "image/png"), _asset(name)


def default_skin():
    value = os.environ.get("CODEX_BRIDGE_DASHBOARD_SKIN", "").strip().lower()
    return value if value in _SKIN_IDS else _SKIN_IDS[0]


def render_page(nonce: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", nonce):
        raise ValueError("잘못된 CSP nonce입니다.")
    skin = default_skin()
    options = "".join(
        f'<option value="{key}"{" selected" if key == skin else ""}>{html.escape(label)}</option>'
        for key, label in DASHBOARD_SKINS
    )

    def css(*names):
        return "\n".join(_asset(name).decode("utf-8") for name in names)

    values = {
        "__NONCE__": nonce, "__BASE_CSS__": css("base.css"), "__SKINS_CSS__": css(*_SKIN_CSS),
        "__USAGE_CSS__": css("usage.css"), "__OVERVIEW_CSS__": css("overview.css"),
        "__MODELS_CSS__": css("models.css", *_DECK_CSS), "__DEFAULT_SKIN__": skin,
        "__SKIN_OPTIONS__": options, "__SKIN_IDS__": json.dumps(_SKIN_IDS),
    }
    template = _asset("page.html").decode("utf-8")
    return re.sub("|".join(values), lambda m: values[m[0]], template).encode("utf-8")


def _headers(nonce, binary=False):
    return {
        "Cache-Control": "no-cache" if binary else "no-store",
        "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": (
            "default-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'; "
            f"style-src 'nonce-{nonce}'; script-src 'nonce-{nonce}'; "
            "img-src 'self'; font-src 'self'; connect-src 'self'; object-src 'none'"
        ),
    }


class _Problem(Exception):
    def __init__(self, status, code, message):
        self.status, self.code, self.message = status, code, message


def _invalid():
    return _Problem(400, "invalid_request", "요청의 JSON 필드와 값 형식을 확인하세요.")


def _busy():
    return _Problem(409, "busy", "같은 설정에 대한 작업이 진행 중입니다.")


@contextmanager
def _claim(lock):
    if not lock.acquire(blocking=False):
        raise _busy()
    try:
        yield
    finally:
        lock.release()


def _secure(request, port):
    h = request.headers
    hosts = h.getlist("host")
    allowed = {f"localhost:{port}", f"127.0.0.1:{port}"}
    if port == 0:
        allowed.update(("localhost", "127.0.0.1"))
    denied = _Problem(403, "forbidden", "이 대시보드는 같은 출처의 로컬 연결만 허용합니다.")
    if (request.scope.get("scheme", "http") != "http" or len(hosts) != 1 or hosts[0] not in allowed
            or (request.client and request.client.host not in ("127.0.0.1", "::1", "testclient"))
            or any(k == "forwarded" or k.startswith("x-forwarded-") for k in h.keys())):
        raise denied
    for value in h.getlist("sec-fetch-site"):
        if "cross-site" in [item.strip().lower() for item in value.split(",")]:
            raise denied
    origins = h.getlist("origin")
    expected = ["http://" + hosts[0]]
    if origins and origins != expected:
        raise denied
    if request.method == "POST" and (origins != expected or h.getlist(DASHBOARD_HEADER) != ["1"]):
        raise denied
    if request.scope.get("path", "").startswith(_PREFIX + "operations/") and h.getlist(DASHBOARD_HEADER) != ["1"]:
        raise denied


def _unique(pairs):
    result = {}
    for k, v in pairs:
        if k in result:
            raise ValueError
        result[k] = v
    return result


async def _body(request):
    types = request.headers.getlist("content-type")
    if (len(types) != 1 or types[0].partition(";")[0].strip().lower() != "application/json"
            or "content-encoding" in request.headers):
        raise _Problem(415, "content_type", "application/json 본문이 필요합니다.")
    raw = bytearray()
    async for chunk in request.stream():
        if len(chunk) > _LIMIT - len(raw):
            raise _Problem(413, "body_limit", "설정 요청의 본문이 너무 큽니다.")
        raw.extend(chunk)
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise _invalid() from None
    if type(value) is not dict:
        raise _invalid()
    return value


def _fields(body, *names):
    if body.keys() - set(names):
        raise _invalid()


def _boolean(body, name, default=None):
    value = body.get(name, default)
    if type(value) is not bool:
        raise _invalid()
    return value


def _safe_url(url):
    if not browser.valid_login_url(url) or len(url) > 8192 or "\\" in url:
        return False
    try:
        parts = urlsplit(url)
        pairs = parse_qsl(parts.query, keep_blank_values=True, max_num_fields=20)
    except ValueError:
        return False
    allowed = {"response_type", "client_id", "redirect_uri", "scope", "code_challenge",
               "code_challenge_method", "state", "codex_cli_simplified_flow",
               "id_token_add_organizations", "originator", "prompt"}
    params = dict(pairs)
    return (parts.scheme == "https" and parts.netloc == "auth.openai.com"
            and parts.path == "/oauth/authorize" and not parts.fragment
            and len(params) == len(pairs) and not params.keys() - allowed
            and params.get("response_type", "code") == "code"
            and ("redirect_uri" not in params or re.fullmatch(
                r"http://(?:localhost|127\.0\.0\.1):[1-9][0-9]{0,4}/auth/callback",
                params["redirect_uri"]) is not None))


def _interactive(kind, home, reauth, open_browser, publish):
    """기존 격리 워커의 줄 단위 이벤트를 터미널 대신 해당 브라우저 작업에 전달한다."""
    is_dot = kind == "dot-login"
    lane, action = ("dot_astra", "login") if is_dot else ("opendesign_quota", "quota-login")
    # URL 검증과 브라우저 열기는 부모에서 한다. 워커의 홈은 격리된 상태 폴더다.
    opts = {"parent": os.getpid(), "browser": False, "reauth": reauth}
    payload = json.dumps([lane, action, "", None, opts]).encode("ascii")
    env = runner.worker_env(lane, home)
    with runner._LOCK:
        runner._check_shutdown()
        proc = subprocess.Popen(
            [sys.executable, "-I", "-B", "-X", "utf8", str(runner.ROOT / "bridge_mcp" / "worker.py")],
            cwd=home, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            start_new_session=os.name == "posix", creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        runner._ACTIVE.add(proc)

    messages = queue.SimpleQueue()
    deadline = time.monotonic() + (360 if is_dot else 945)
    finished = False

    def read_worker():
        try:
            with proc.stdin:
                proc.stdin.write(payload)
            # 계약상 승인 이벤트 최대 하나와 최종 응답 하나다.
            for _ in range(2):
                line = proc.stdout.readline(16385)
                if not line or len(line) > 16384:
                    break
                data = json.loads(line)
                if not isinstance(data, dict):
                    break
                messages.put(data)
                if "event" not in data:
                    return
        except (OSError, ValueError, RecursionError):
            pass
        messages.put(None)

    try:
        threading.Thread(target=read_worker, daemon=True).start()
        seen = False
        while True:
            data = messages.get(timeout=max(0, deadline - time.monotonic()))
            if data is None:
                raise LaneError("worker_failed", "승인 작업의 응답을 읽지 못했습니다.")
            if "event" not in data:
                if proc.wait(timeout=max(0, deadline - time.monotonic())):
                    raise LaneError("worker_failed", "승인 워커가 종료되었습니다.")
                finished = True
                runner._reply(data, action)
                return
            if seen:
                raise LaneError("invalid_response", "승인 이벤트 형식을 확인하세요.")
            seen = True
            if is_dot and data["event"] == "auth_url" and _safe_url(data.get("url")):
                url = data["url"]
                opened = data.get("opened") is True
                publish(auth_url=url, opened=opened)
                if open_browser and not opened:
                    try:
                        opened = bool(browser.open_login(url))
                    except Exception:
                        opened = False
                    publish(opened=opened)
            elif not is_dot and data["event"] == "quota_code":
                device, code = data.get("device"), data.get("code")
                if (not isinstance(device, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", device)
                        or not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9]{4,16}", code)):
                    raise LaneError("invalid_response", "기기 승인 코드를 확인할 수 없습니다.")
                query = urlencode({"deviceId": device, "userCode": code})
                publish(user_code=code, device_url="https://open-design.ai/cloud/cli/activate?" + query)
            else:
                raise LaneError("invalid_response", "승인 주소를 검증하지 못했습니다.")
    except (queue.Empty, subprocess.TimeoutExpired):
        raise LaneError("timeout", "승인 대기 시간이 지났습니다.") from None
    finally:
        with runner._LOCK:
            owned = proc in runner._ACTIVE
            runner._ACTIVE.discard(proc)
        if owned:
            if finished:
                runner._close_pipes(proc)
            else:
                runner._kill_tree(proc)


def _date(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return at.isoformat() if at.utcoffset() is not None else None
    except ValueError:
        return None


def _billing(data):
    # 내부 워커 응답에서도 브라우저에 쓰는 필드만 꺼낸다.
    state = data.get("state")
    if state not in ("ok", "auth", "unlinked", "expired", "error"):
        raise LaneError("invalid_response", "한도 응답 상태를 확인할 수 없습니다.")
    value = {"state": state}
    for k in ("checked_at", "period_end_at", "balance_expires_at"):
        if date := _date(data.get(k)):
            value[k] = date.replace("+00:00", "Z")
    if type(data.get("http_status")) is int:
        value["http_status"] = data["http_status"]
    if state != "ok":
        return value
    value["eligible"] = data.get("eligible") is True
    tier = data.get("tier")
    value["tier"] = tier if tier in ("go", "go_plus", "go_pro", "go_max", "plus", "pro", "max", "free") else ""
    balance = data.get("balance_usd")
    value["balance_usd"] = balance if type(balance) in (int, float) and math.isfinite(balance) else None
    value["windows"] = []
    for row in data.get("windows", []):
        if not isinstance(row, dict) or row.get("name") not in ("session", "weekly"):
            continue
        if not all(type(row.get(k)) is int and 0 <= row[k] < 2**53 for k in
                   ("limit_credits", "used_credits", "remaining_credits")):
            continue
        limit, used, left = (row[k] for k in ("limit_credits", "used_credits", "remaining_credits"))
        if not limit or left != max(0, limit - used):
            continue
        reset = _date(row.get("reset_at"))
        value["windows"].append({
            "name": row["name"], "duration_seconds": 18000 if row["name"] == "session" else 604800,
            "limit_credits": limit, "used_credits": used, "remaining_credits": left,
            "used_percent": 100 * (limit - left) / limit,
            "reset_at": reset.replace("+00:00", "Z") if reset else None,
        })
    return value


def _lane_error(exc):
    code = dashboard_state.public_code(exc.code) or "other"
    messages = {
        "invalid_key": "키는 공백 없는 8~512자의 인쇄 가능한 ASCII 문자열이어야 합니다.",
        "config_conflict": "같은 이름의 다른 설정이 있어 등록을 중단했습니다.",
        "not_configured": "이 레인에 저장된 키가 없습니다.",
        "access_denied": "공급자가 인증을 거부했습니다.",
        "rate_limited": "공급자의 사용 한도에 도달했습니다.",
        "quota_declined": "워크스페이스 승인이 거절되거나 만료됐습니다.",
        "quota_linked": "이미 연결된 워크스페이스가 있습니다.",
        "tls_error": "TLS 인증서를 확인할 수 없습니다.",
        "timeout": "작업 대기 시간이 지났습니다.",
        "configuration": "로컬 설정의 경로, 소유자와 권한을 확인하세요.",
    }
    status = 400 if code in ("invalid_key", "invalid_request") else 502
    if code in ("config_conflict", "not_configured", "quota_linked", "busy"):
        status = 409
    elif code in ("configuration", "worker_failed", "shutting_down"):
        status = 503
    return _Problem(status, code, messages.get(code, "작업을 완료하지 못했습니다."))


class Dashboard:
    def __init__(self, home, port):
        from . import chatgpt_register, lane_keys, session_provider

        self.register = chatgpt_register
        self.keys = lane_keys
        self.catalog = session_provider.catalog_response
        self.home = runner.state_dir()
        if home is not None and Path(home).resolve() != self.home.resolve():
            raise LaneError("configuration", "대시보드와 워커의 상태 폴더가 다릅니다.")
        self.port = port
        self.started = time.monotonic()
        self.lock = threading.RLock()
        self.status_lock = threading.Lock()
        self.quota_lock = threading.Lock()
        self.apply_lock = threading.Lock()
        self.key_locks = {lane: threading.Lock() for lane in _AUTO}
        self.status_cache = {}
        self.operations = {}
        self.bill = {"state": "unlinked"}
        self.bill_stamp = None

    def _local_status(self, lane):
        with self.status_lock:
            now = time.monotonic()
            cached = self.status_cache.get(lane)
            if cached and now < cached[0]:
                return cached[1]
            try:
                raw = runner.invoke(lane, "status")
                configured, detail = raw["configured"], raw["detail"]
            except LaneError as exc:
                configured, detail = False, _lane_error(exc).message
            result = {"configured": configured, "enabled": True, "key_present": False,
                      "fingerprint": "", "detail": detail, "updated_at": None, "cooldown_s": 0,
                      "source": "profile" if lane == "dot_astra" else "cli"}
            self.status_cache[lane] = (now + 8, result)
            return result

    def _paid(self, lane):
        raw = self.keys.read_lane(lane, home=self.home)
        source = raw.get("source")
        source = source if source in ("env", "store", "env_disabled", "env_invalid", "none") else "none"
        fp = raw.get("fingerprint")
        configured, enabled, present = (raw.get(k) is True for k in ("configured", "enabled", "key_present"))
        detail = "호출 가능" if configured and enabled else ("키 저장됨 · 꺼짐" if present else "키 미연결")
        if source == "env_disabled":
            detail = "환경 설정으로 꺼짐"
        if source == "env_invalid":
            detail = "환경 설정값 확인 필요"
        return {"configured": configured, "enabled": enabled, "key_present": present,
                "fingerprint": fp if isinstance(fp, str) and re.fullmatch(r"[0-9a-f]{12}", fp) else "",
                "updated_at": _date(raw.get("updated_at")), "source": source, "detail": detail,
                "cooldown_s": 0}

    def lanes(self):
        free = dict(self._local_status("opencode_free"))
        free["cooldown_s"] = max(0, math.ceil(self.keys.free_cooldown_remaining(home=self.home)))
        return {"opencode_free": free, "opencode_go": self._paid("opencode_go"),
                "opendesign_go": self._paid("opendesign_go"), "dot_astra": self._local_status("dot_astra")}

    def registration(self):
        try:
            raw = self.register.inspect_registration(self.home, self.port)
        except LaneError as exc:
            problem = _lane_error(exc)
            return {"mcp_registered": False, "provider_registered": False, "state": "error",
                    "error_code": problem.code, "detail": problem.message, "config_snippet": ""}
        # config_snippet은 registrar가 생성한 등록 예시다. 기존 config.toml 본문은 읽어 보내지 않는다.
        return {k: raw[k] for k in ("mcp_registered", "provider_registered", "codex_home",
                                    "config_path", "config_snippet", "conflict")
                if k in raw}

    def _quota_stamp(self):
        folder = self.home / "opendesign-quota"
        try:
            runner._check_private(folder)
            path = folder / "od-quota.json"
            info = path.lstat()
        except FileNotFoundError:
            return None
        if (runner._linked(path) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (os.name == "posix" and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
            raise LaneError("configuration", "워크스페이스 연결 파일의 권한을 확인하세요.")
        return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size

    def _refresh_quota(self):
        before = self._quota_stamp()
        value = _billing(runner.quota("quota"))
        after = self._quota_stamp()
        if before != after:
            value = {"state": "unlinked"}
        with self.lock:
            self.bill_stamp, self.bill = after, value
        return value

    def _latest(self, kind, *, summary_only=False):
        with self.lock:
            for item in reversed(self.operations.values()):
                if item["kind"] == kind:
                    copy_item = dict(item)
                    if summary_only:
                        for secret_field in ("auth_url", "user_code", "device_url"):
                            copy_item.pop(secret_field, None)
                    return copy_item
        return None

    def status(self):
        lanes = self.lanes()
        activity = dashboard_state.snapshot()
        reg = self.registration()
        stamp = self._quota_stamp()
        with self.lock:
            bill = self.bill if stamp == self.bill_stamp else {"state": "unlinked"}
        design = dict(lanes["opendesign_go"], billing=bill, quota_linked=stamp is not None,
                      quota_op=self._latest("quota-login", summary_only=True))
        dot = lanes["dot_astra"]
        levels = effort.choices()
        base = f"http://127.0.0.1:{self.port}/v1"
        actions = []

        def action(key, label, tab, target):
            actions.append({"id": key, "label": label, "tab": tab, "target": target})

        if not dot["configured"]:
            action("dot-login", "Dot 미로그인", "dot", "dot-login-btn")
        if not design["key_present"]:
            action("opendesign-key", "OpenDesign Go 키 미연결", "usage", "oc-design-key")
        if not reg.get("provider_registered") or not reg.get("mcp_registered"):
            action("app-registration", "ChatGPT 맥 앱 등록 확인", "models", "setup-apply")
        if not lanes["opencode_free"]["configured"]:
            action("free-doctor", "OpenCode Free 설치 확인", "settings", "doctor-run")
        return {
            "service": {"name": "codex-bridge-mcp", "port": self.port,
                        "uptime_s": int(time.monotonic() - self.started), "state_dir": str(self.home)},
            "lanes": lanes,
            "deepseek": {"auto_order": list(_AUTO), "fallback_enabled": any(
                lanes[k]["configured"] and lanes[k]["enabled"] for k in _AUTO[1:]),
                "effort": levels["deepseek"], "free_cooldown_s": lanes["opencode_free"]["cooldown_s"],
                "opendesign": design, "opencode_go": lanes["opencode_go"]},
            "dot": {"configured": dot["configured"], "detail": dot["detail"],
                    "models": list(effort.DOT_MODELS), "default_model": effort.DOT_MODEL,
                    "default_effort": effort.DOT_DEFAULT, "efforts": levels["dot_astra"]["values"],
                    "login_op": self._latest("dot-login", summary_only=True)},
            "session_provider": {"state": "running", "port": self.port, "base_url": base,
                                 "catalog_url": base + "/models", "model_count": len(self.catalog()["models"]),
                                 "catalog_served_at": activity["catalog_served_at"],
                                 "app_observed_at": activity["app_observed_at"], "registration": reg},
            "activity": activity, "actions": actions,
        }

    def models(self):
        lanes = self.lanes()
        reg = self.registration()
        ready = {k: v["configured"] and v["enabled"] and not v["cooldown_s"] for k, v in lanes.items()}
        ready["deepseek_auto"] = any(ready[k] for k in _AUTO)
        result = []
        for model in self.catalog()["models"]:
            slug = model["slug"]
            lane = "dot_astra" if slug.startswith("bridge-dot-") else _MODEL_LANE.get(slug, "other")
            result.append({
                "id": slug, "slug": slug, "display_name": model["display_name"], "lane": lane,
                "ready": ready.get(lane, False), "default_effort": model["default_reasoning_level"],
                "efforts": [v["effort"] for v in model["supported_reasoning_levels"]],
                "context_window": model.get("context_window"),
            })
        return {"models": result, "registration": reg, "config_snippet": reg.get("config_snippet", "")}

    @staticmethod
    def _doctor_lane(lane):
        try:
            check = runner.invoke(lane, "doctor")
            return {"ok": check["ok"] is True, "detail": check["detail"]}
        except LaneError as exc:
            problem = _lane_error(exc)
            return {"ok": False, "detail": problem.message, "error_code": problem.code}

    def doctor(self):
        try:
            tls.context()
            cert = {"ok": True, "detail": "TLS 신뢰 저장소 확인"}
        except LaneError as exc:
            cert = {"ok": False, "detail": _lane_error(exc).message}
        checks = {k: self._doctor_lane(k) for k in _ALL_LANES}
        return {"ok": cert["ok"] and all(c["ok"] for c in checks.values()),
                "tls": cert, "lanes": checks, "state_dir": str(self.home)}

    def _check(self, body):
        _fields(body, "lane", "live")
        lane, live = body.get("lane"), _boolean(body, "live", False)
        if lane not in (*_AUTO, "all"):
            raise _invalid()
        lanes = self.lanes()
        checks = {}
        for key in (_AUTO if lane == "all" else (lane,)):
            configured = lanes[key]["configured"] and lanes[key]["enabled"]
            if live and not configured:
                checks[key] = {"state": "skipped", "configured": False, "ok": False,
                               "detail": lanes[key]["detail"]}
                continue
            try:
                with _claim(self.key_locks[key]):
                    check = runner.probe(key) if live else self._doctor_lane(key)
                ok = check.get("ok") is True
                checks[key] = {"state": "ok" if ok else "failed", "configured": configured,
                               "ok": ok, "error_code": dashboard_state.public_code(check.get("error_code")),
                               "detail": ("응답 확인" if ok else "응답 확인 실패") if live else check["detail"]}
            except (LaneError, _Problem) as exc:
                p = _lane_error(exc) if isinstance(exc, LaneError) else exc
                checks[key] = {"state": "failed", "configured": configured, "ok": False,
                               "error_code": p.code, "detail": p.message}
        tested = [v for v in checks.values() if v["state"] != "skipped"]
        return {"ok": bool(tested) and all(v["ok"] for v in tested), "live": live, "checks": checks}

    def _key(self, path, body):
        lane, suffix = _KEY_ACTIONS[path]
        with _claim(self.key_locks[lane]):
            if suffix == "/clear":
                _fields(body)
                removed = self.keys.clear_key(lane, home=self.home)
                return {"ok": True, "removed": removed, "lane": self._paid(lane)}
            elif suffix == "/enable":
                _fields(body, "enabled")
                self.keys.set_enabled(lane, _boolean(body, "enabled"), home=self.home)
            else:
                _fields(body, "api_key", "verify")
                if not isinstance(body.get("api_key"), str):
                    raise _invalid()
                key = self.keys.validate_key(body["api_key"])
                if _boolean(body, "verify", True):
                    probe = runner.probe(lane, api_key=key)
                    if probe.get("ok") is not True:
                        code = dashboard_state.public_code(probe.get("error_code")) or "invalid_response"
                        raise _Problem(422, code, "실응답 확인에 실패해 키를 저장하지 않았습니다.")
                self.keys.save_key(lane, key, enabled=True, home=self.home)
            return {"ok": True, "lane": self._paid(lane)}

    def _start(self, kind, reauth=False, open_browser=False):
        is_quota = kind == "quota-login"
        with self.lock:
            current = self._latest(kind)
            if current and current["state"] == "pending":
                raise _busy()
            if is_quota and not self.quota_lock.acquire(blocking=False):
                raise _busy()
            op_id = secrets.token_hex(16)
            operation = {"id": op_id, "kind": kind, "state": "pending",
                         "started_at": dashboard_state.utc_now()}
            self.operations[op_id] = operation
            if len(self.operations) > 32:
                stale = next(k for k, v in self.operations.items() if v["state"] != "pending")
                del self.operations[stale]

        def publish(**fields):
            with self.lock:
                operation.update(fields)

        def execute():
            final = {"state": "failed", "error_code": "worker_failed", "message": "승인을 완료하지 못했습니다."}
            try:
                _interactive(kind, runner.ensure_state_dir(), reauth, open_browser, publish)
                if is_quota:
                    with self.lock:
                        for field in ("device_url", "user_code"):
                            operation.pop(field, None)
                    try:
                        self._refresh_quota()
                    except Exception:
                        with self.lock:
                            self.bill = {"state": "error"}
                        message = "연결됐습니다. 한도 새로고침으로 잔량을 확인하세요."
                    else:
                        message = "워크스페이스를 연결했습니다."
                else:
                    with self.status_lock:
                        self.status_cache.pop("dot_astra", None)
                    message = "Dot 로그인을 완료했습니다."
                final = {"state": "succeeded", "message": message}
            except LaneError as exc:
                problem = _lane_error(exc)
                final = {"state": "failed", "error_code": problem.code, "message": problem.message}
            except Exception:
                pass
            finally:
                with self.lock:
                    for field in ("auth_url", "user_code", "device_url", "opened"):
                        operation.pop(field, None)
                    operation.update(final, finished_at=dashboard_state.utc_now())
                    if is_quota:
                        self.quota_lock.release()

        try:
            threading.Thread(name="dashboard-" + kind, target=execute, daemon=True).start()
        except RuntimeError:
            with self.lock:
                del self.operations[op_id]
                if is_quota:
                    self.quota_lock.release()
            raise _Problem(503, "worker_failed", "승인 작업을 시작하지 못했습니다.") from None
        return {"ok": True, "operation_id": op_id}

    def _apply(self):
        with _claim(self.apply_lock):
            before = self.registration()
            result = self.register.apply_registration(self.home, self.port)
            after = self.registration()
            if not all(after.get(k) is True for k in ("provider_registered", "mcp_registered")):
                raise _Problem(409, "config_conflict", "공급자와 MCP 등록 상태를 확인할 수 없습니다.")
            state = result.get("state") if isinstance(result, dict) else result
            if state not in ("applied", "already_registered", "upgraded"):
                if all(before.get(k) is True for k in ("provider_registered", "mcp_registered")):
                    state = "already_registered"
                elif before.get("mcp_registered") or before.get("provider_registered"):
                    state = "upgraded"
                else:
                    state = "applied"
            return {"ok": True, "state": state, "registration": after}

    def post(self, name, body):
        if name in _KEY_ACTIONS:
            return 200, self._key(name, body)
        if name == "deepseek/check":
            return 200, self._check(body)
        if name == "dot/login":
            _fields(body, "reauth", "browser")
            return 202, self._start("dot-login", _boolean(body, "reauth", False),
                                    _boolean(body, "browser", True))
        _fields(body)
        if name == _QUOTA_BASE + "quota-login":
            return 202, self._start("quota-login")
        if name == _QUOTA_BASE + "quota-refresh":
            with _claim(self.quota_lock):
                return 200, {"ok": True, "billing": self._refresh_quota()}
        if name == _QUOTA_BASE + "quota-disconnect":
            with _claim(self.quota_lock):
                runner.quota("quota-disconnect")
                with self.lock:
                    self.bill_stamp, self.bill = None, {"state": "unlinked"}
                return 200, {"ok": True}
        if name == "setup/apply":
            return 200, self._apply()
        raise _Problem(404, "not_found", "등록되지 않은 작업입니다.")

    def get(self, path, nonce):
        if path in ("/", "/dashboard"):
            return Response(render_page(nonce), media_type="text/html")
        asset = skin_asset(path)
        if asset is not None:
            media, content = asset
            return Response(content, media_type=media)
        name = path.removeprefix(_PREFIX)
        if name in _GET:
            getter = {"status": self.status, "models": self.models, "doctor": self.doctor,
                      "activity": dashboard_state.snapshot}[name]
            return JSONResponse(getter())
        if name.startswith("operations/"):
            with self.lock:
                item = self.operations.get(name.removeprefix("operations/"))
                if item:
                    return JSONResponse(dict(item))
        if name in _POST:
            raise _Problem(405, "method", "이 작업은 POST 요청이 필요합니다.")
        raise _Problem(404, "not_found", "등록되지 않은 경로입니다.")

    async def __call__(self, scope, receive, send):
        request = Request(scope, receive)
        nonce = secrets.token_urlsafe(18)
        binary = False
        try:
            _secure(request, self.port)
            path = scope["path"]
            if request.method in ("GET", "HEAD"):
                response = await run_in_threadpool(self.get, path, nonce)
                binary = path in SKIN_ASSET_PATHS
            elif request.method == "POST" and path.startswith(_PREFIX) and path[len(_PREFIX):] in _POST:
                body = await _body(request)
                status, value = await run_in_threadpool(self.post, path[len(_PREFIX):], body)
                response = JSONResponse(value, status_code=status)
            elif path.startswith(_PREFIX) and path[len(_PREFIX):] not in _GET | _POST and (
                    not path.startswith(_PREFIX + "operations/")):
                raise _Problem(404, "not_found", "등록되지 않은 경로입니다.")
            else:
                raise _Problem(405, "method", "이 경로에서 지원하지 않는 요청 방식입니다.")
        except Exception as exc:
            if isinstance(exc, LaneError):
                p = _lane_error(exc)
            elif isinstance(exc, _Problem):
                p = exc
            else:
                p = _Problem(500, "dashboard_error", "대시보드 요청을 처리하지 못했습니다.")
            response = JSONResponse({"ok": False, "error_code": p.code, "message": p.message},
                                    status_code=p.status)
        response.headers.update(_headers(nonce, binary))
        if request.method == "HEAD":
            response.body = b""
        await response(scope, receive, send)


def routes(home=None, port: int = 8766):
    """session_provider.build_app(..., dashboard_routes=routes(home, port))에 전달한다."""
    if type(home) is int and port == 8766:
        port, home = home, None
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("루프백 포트 번호를 확인하세요.")
    dashboard = Dashboard(home, port)
    paths = ("/", "/dashboard", *sorted(SKIN_ASSET_PATHS), "/api/dashboard", _PREFIX + "{rest:path}")
    methods = ["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"]
    return [Route(path, dashboard, methods=methods, name="dashboard-" + str(i)) for i, path in enumerate(paths)]
