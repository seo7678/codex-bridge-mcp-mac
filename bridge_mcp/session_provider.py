"""ChatGPT 로컬 세션용 Responses 공급자."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
import hmac
import json
import logging
import os
from pathlib import Path
import signal
import sys
import threading
import time
from uuid import uuid4

from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.middleware import Middleware
from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Mount, Route

from . import codex_wire, dashboard_state, lane_keys, provider_daemon, runner
from .effort import normalize
from .errors import LaneError


_LIMIT = 48 * 1024 * 1024
_KEEPALIVE_SECONDS = 15.0
_PARALLEL = 8
_FREE = "opencode_free"
_AUTO = "deepseek_auto"
_PAID = ("opencode_go", "opendesign_go")
_ELIGIBLE = {"free_quota", "free_context", "free_outage"}
_HEADERS = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
_DOT_EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
_DEEPSEEK_EFFORTS = ("low", "high", "max")
_INSTRUCTIONS = (
    "You are a coding assistant in the user's Codex session. Follow the session instructions. "
    "Use the tools supplied by Codex for actions and use their returned results to continue."
)


def _models():
    rows = (
        ("bridge-dot-gpt-6.3-astra", "Dot GPT-6.3 Astra", "dot_astra", "gpt-6.3-astra"),
        ("bridge-dot-gpt-6.2-astra", "Dot GPT-6.2 Astra", "dot_astra", "gpt-6.2-astra"),
        ("bridge-dot-gpt-6-astra", "Dot GPT-6 Astra", "dot_astra", "gpt-6-astra"),
        ("bridge-dot-gpt-6.2-sol", "Dot GPT-6.2 Sol", "dot_astra", "gpt-6.2-sol"),
        ("bridge-deepseek-auto", "DeepSeek V4.1 Flash Auto", _AUTO, "deepseek-v4.1-flash-auto"),
        ("bridge-deepseek-free", "DeepSeek V4.1 Flash Free", _FREE, "deepseek-v4.1-flash-free"),
        ("bridge-opendesign-go", "OpenDesign Go · DeepSeek V4.1 Flash", "opendesign_go",
         "deepseek-v4.1-flash-eco-1214"),
        ("bridge-opencode-go", "OpenCode Go · DeepSeek V4.1 Flash", "opencode_go", "deepseek-v4.1-flash"),
    )
    models = {}
    for priority, (slug, name, lane, upstream) in enumerate(rows, 1):
        dot = lane == "dot_astra"
        context = 258400 if dot else (1000000 if lane == "opencode_go" else 384000)
        models[slug] = {
            "slug": slug, "display_name": name, "lane": lane, "upstream": upstream, "priority": priority,
            "efforts": _DOT_EFFORTS if dot else _DEEPSEEK_EFFORTS,
            "default_effort": "medium" if dot else "max", "context_window": context,
        }
    return models


SESSION_MODELS = _models()


def catalog_response(client_version: str | None = None) -> dict:
    models = []
    for row in SESSION_MODELS.values():
        models.append({
            "slug": row["slug"], "display_name": row["display_name"],
            "description": f'{row["display_name"]} via Codex Bridge',
            "default_reasoning_level": row["default_effort"],
            "supported_reasoning_levels": [{"effort": e, "description": f"{e} reasoning effort"}
                                           for e in row["efforts"]],
            "shell_type": "unified_exec", "visibility": "list", "supported_in_api": True,
            "priority": row["priority"], "apply_patch_tool_type": "freeform",
            "truncation_policy": {"mode": "tokens", "limit": 10000},
            "input_modalities": ["text", "image"], "context_window": row["context_window"],
            "supports_reasoning_summaries": False, "supports_reasoning_summary_parameter": False,
            "support_verbosity": False, "supports_reasoning_effort_updates": True,
            "experimental_supported_tools": [], "default_reasoning_summary": "none",
            "upgrade": None, "service_tiers": [], "additional_speed_tiers": [],
            "base_instructions": _INSTRUCTIONS,
        })
    return {"models": models}


def _error(code, message, status):
    kind = ("authentication_error" if status == 401 else
            "server_error" if status >= 500 else "invalid_request_error")
    headers = dict(_HEADERS)
    if status == 401:
        headers["WWW-Authenticate"] = "Bearer"
    return JSONResponse({"error": {"type": kind, "code": code, "message": message}},
                        status_code=status, headers=headers)


def _status(code):
    if code in {"model_not_found", "invalid_request", "invalid_effort", "invalid_prompt"}:
        return 400
    if code == "body_too_large":
        return 413
    if code == "unsupported_encoding":
        return 415
    if code in {"auth_required", "access_denied"}:
        return 401
    return 503


class _Loopback:
    def __init__(self, app, port, token):
        self.app = app
        self.hosts = {f"{host}:{port}".encode("ascii") for host in ("localhost", "127.0.0.1")}
        if port == 0:
            self.hosts.update((b"localhost", b"127.0.0.1"))
        self.authorization = b"Bearer " + token.encode("ascii")

    async def __call__(self, scope, receive, send):
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = [(k.lower(), v) for k, v in scope.get("headers", ())]
        hosts = [v.lower() for k, v in headers if k == b"host"]
        peer = scope.get("client")
        proxy = any(k == b"forwarded" or k.startswith(b"x-forwarded-") for k, _ in headers)
        if (len(hosts) != 1 or hosts[0] not in self.hosts or proxy or
                (peer is not None and (not peer or peer[0] not in ("127.0.0.1", "::1", "testclient")))):
            response = _error("forbidden", "로컬 공급자 주소로 직접 연결하세요.", 403)
        elif scope["path"].startswith("/v1/"):
            auth = [v for k, v in headers if k == b"authorization"]
            if any(k == b"origin" for k, _ in headers):
                response = _error("forbidden_origin", "이 경로는 로컬 앱 인증 요청 전용입니다.", 403)
            elif len(auth) != 1 or not hmac.compare_digest(auth[0], self.authorization):
                response = _error("unauthorized", "공급자 인증이 필요합니다.", 401)
            else:
                await self.app(scope, receive, send)
                return
        else:
            await self.app(scope, receive, send)
            return
        await response(scope, receive, send)


def _invalid():
    return LaneError("invalid_request", "Responses 요청 형식을 확인하세요.")


def _parse(raw):
    def reject_constant(_):
        raise ValueError

    try:
        value = json.loads(raw.decode("utf-8"), parse_constant=reject_constant)
        if isinstance(value, dict):
            return value
    except (ValueError, RecursionError):
        pass
    raise _invalid()


async def _body(request):
    if "content-encoding" in request.headers:
        raise LaneError("unsupported_encoding", "압축되지 않은 JSON을 보내세요.")
    lengths = request.headers.getlist("content-length")
    if lengths:
        if len(lengths) != 1 or not lengths[0].isascii() or not lengths[0].isdigit():
            raise _invalid()
        try:
            length = int(lengths[0])
        except ValueError:
            raise _invalid() from None
        if length > _LIMIT:
            raise LaneError("body_too_large", "요청 본문이 48 MiB를 초과했습니다.")
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > _LIMIT:
            raise LaneError("body_too_large", "요청 본문이 48 MiB를 초과했습니다.")
        raw.extend(chunk)
    if lengths and length != len(raw):
        raise _invalid()
    return await asyncio.to_thread(_parse, raw)


def _effort(body, model):
    reasoning = body.get("reasoning")
    if reasoning is None:
        return model["default_effort"]
    if not isinstance(reasoning, dict):
        raise _invalid()
    value = reasoning.get("effort")
    if value is None:
        return model["default_effort"]
    if not isinstance(value, str):
        raise _invalid()
    value = value.strip().lower()
    if model["lane"] != "dot_astra":
        value = {"medium": "high", "xhigh": "max", "ultra": "max"}.get(value, value)
    return normalize(model["lane"], value)


async def _record(fn, *args, **kwargs):
    try:
        await asyncio.to_thread(fn, *args, **kwargs)
    except Exception:
        # 원격 호출 성공 이후 관측 저장 오류가 재전송을 유발하지 않게 한다.
        logging.getLogger(__name__).warning("공급자 활동 메타데이터를 기록하지 못했습니다.")


async def _watch_disconnect(request, stop):
    try:
        if not await request.is_disconnected():
            while (await request.receive())["type"] != "http.disconnect":
                await asyncio.sleep(0)
    except (OSError, ClientDisconnect):
        pass
    stop.set()


class _Turn:
    def __init__(self, model):
        self.model = model
        self.effort = "unknown"
        self.id = "resp_" + uuid4().hex
        self.created_at = int(time.time())
        self.started = time.monotonic()
        self.stop = threading.Event()
        self.provider = None
        self.reason = None
        self.dispatched = False

    def check(self):
        if self.stop.is_set():
            raise LaneError("cancelled", "앱이 요청을 취소했습니다.")

    def paid_after(self, previous):
        start = 0 if previous == _FREE else _PAID.index(previous) + 1
        for provider in _PAID[start:]:
            self.check()
            try:
                if runner.invoke(provider, "status")["configured"]:
                    return provider
            except LaneError as exc:
                if exc.code in {"cancelled", "shutting_down"}:
                    raise
                continue
        raise LaneError("fallback_unavailable", "자동 전환에 사용할 Go 레인이 설정되어 있지 않습니다.")

    def prepare(self, body):
        self.check()
        decoded = codex_wire.decode(body, session_mode=True)
        lane = self.model["lane"]
        self.provider = _FREE if lane == _AUTO else lane
        if lane == _AUTO and lane_keys.free_cooldown_remaining() > 0:
            self.reason = "free_cooldown"
            self.provider = self.paid_after(_FREE)
        else:
            self.check()
            try:
                status = runner.invoke(self.provider, "status")
            except LaneError as exc:
                if lane == _AUTO and exc.code not in {"cancelled", "shutting_down"}:
                    status = {"configured": False, "detail": exc.message}
                else:
                    raise
            if not status["configured"]:
                if lane == _AUTO:
                    try:
                        self.provider = self.paid_after(_FREE)
                        self.reason = "free_unavailable"
                    except LaneError:
                        raise LaneError("not_configured", status["detail"]) from None
                else:
                    raise LaneError("not_configured", status["detail"])
        return decoded

    def render(self, body, decoded, stream):
        auto = self.model["lane"] == _AUTO
        if auto and self.provider == _FREE and lane_keys.free_cooldown_remaining() > 0:
            self.reason = "free_cooldown"
            self.provider = self.paid_after(_FREE)
        while True:
            self.check()
            kwargs = ({"model": self.model["upstream"], "direct_text": not decoded["tools"]}
                      if self.provider == "dot_astra" else {})
            try:
                plan = runner.plan(self.provider, decoded, self.effort, self.stop, **kwargs)
                break
            except LaneError as exc:
                self.check()
                if self.provider == _FREE and exc.code == "free_quota":
                    lane_keys.mark_free_cooldown(exc.code, seconds=300.0)
                eligible = exc.code in _ELIGIBLE or (
                    self.provider == "opencode_go" and exc.code in {
                        "not_configured", "go_quota", "go_outage",
                        "go_access_denied", "go_payment_required",
                    })
                if not auto or not eligible or self.provider == _PAID[-1]:
                    raise
                if self.reason is None:
                    self.reason = exc.code
                self.provider = self.paid_after(self.provider)
        self.check()
        if stream:
            return codex_wire.encode_completion_events(body, plan, self.id, self.created_at, session_mode=True)
        return codex_wire.encode_response_json(body, plan, self.id, self.created_at, session_mode=True)


class _Responses:
    """본문을 모두 받은 뒤 연결 해제 메시지를 읽는 코루틴은 하나만 둔다."""

    def __init__(self):
        self.slots = asyncio.Semaphore(_PARALLEL)
        self.preflight = asyncio.Semaphore(_PARALLEL)
        self.active = set()
        self.pool = None

    async def work(self, turn, body, decoded, stream):
        async with self.slots:
            turn.check()
            turn.dispatched = True
            return await asyncio.get_running_loop().run_in_executor(
                self.pool, turn.render, body, decoded, stream)

    async def __call__(self, scope, receive, send):
        request = Request(scope, receive)
        turn = watcher = work = None
        opened = False
        error_code = None
        try:
            body = await _body(request)
            slug = body.get("model")
            model = SESSION_MODELS.get(slug) if isinstance(slug, str) else None
            turn = _Turn(model)
            self.active.add(turn.stop)
            watcher = asyncio.create_task(_watch_disconnect(request, turn.stop))
            try:
                if model is None:
                    raise LaneError("model_not_found", "ChatGPT 설정에서 Codex Bridge 공급자로 전환한 뒤 "
                                    "새 대화의 모델 선택기에서 Dot 또는 DeepSeek 브리지 모델을 선택하세요.")
                turn.effort = _effort(body, model)
            finally:
                await _record(dashboard_state.record_start, turn.id, transport="session",
                              model_id=model["slug"] if model else "unknown",
                              lane=model["lane"] if model else "unknown", effort=turn.effort)

            stream = body.get("stream", False)
            if type(stream) is not bool or body.get("previous_response_id"):
                raise _invalid()
            async with self.preflight:
                decoded = await asyncio.to_thread(turn.prepare, body)
            turn.check()
            if stream:
                created = codex_wire.encode_created_event(body, turn.id, turn.created_at)
                await send({"type": "http.response.start", "status": 200, "headers": [
                    (b"content-type", b"text/event-stream; charset=utf-8"),
                    (b"cache-control", b"no-store"), (b"x-content-type-options", b"nosniff"),
                ]})
                opened = True
                await send({"type": "http.response.body", "body": created, "more_body": True})

            work = asyncio.create_task(self.work(turn, body, decoded, stream))
            while True:
                done, _ = await asyncio.wait(
                    (work, watcher), timeout=_KEEPALIVE_SECONDS if stream else None,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if watcher in done:
                    raise ClientDisconnect()
                if work in done:
                    payload = work.result()
                    break
                await send({"type": "http.response.body", "body": b": keepalive\n\n", "more_body": True})
            if stream:
                await send({"type": "http.response.body", "body": payload, "more_body": False})
            else:
                await JSONResponse(payload, headers=_HEADERS)(scope, receive, send)
        except asyncio.CancelledError:
            error_code = "cancelled"
            raise
        except ClientDisconnect:
            error_code = "cancelled"
        except Exception as exc:
            if turn is not None and turn.stop.is_set():
                error_code = "cancelled"
            else:
                failure = exc if isinstance(exc, LaneError) else LaneError(
                    "provider_failed", "로컬 공급자가 요청을 완료하지 못했습니다.")
                error_code = failure.code
                with suppress(OSError, ClientDisconnect):
                    if opened:
                        payload = codex_wire.encode_failed_events(body, turn.id, turn.created_at, failure)
                        await send({"type": "http.response.body", "body": payload, "more_body": False})
                    else:
                        await _error(failure.code, failure.message, _status(failure.code))(scope, receive, send)
        finally:
            if turn is not None:
                turn.stop.set()
                if watcher is not None:
                    watcher.cancel()
                if work is not None and not turn.dispatched:
                    work.cancel()
                # 실행 중이면 runner가 해당 프로세스 트리를 회수할 때까지 슬롯을 유지한다.
                await asyncio.gather(*(t for t in (watcher, work) if t is not None), return_exceptions=True)
                self.active.discard(turn.stop)
                state = "cancelled" if error_code == "cancelled" else ("error" if error_code else "done")
                await _record(dashboard_state.record_finish, turn.id, provider=turn.provider, state=state,
                              duration_ms=round((time.monotonic() - turn.started) * 1000),
                              fallback_reason=turn.reason, error_code=error_code)


def build_app(*, port: int, token: str, dashboard_routes=None):
    if type(port) is not int or not 0 <= port <= 65535 or not token or not token.isascii():
        raise ValueError("공급자 포트 또는 토큰 형식을 확인하세요.")
    started = time.monotonic()
    instance = provider_daemon.health_instance(token)
    responses = _Responses()

    @asynccontextmanager
    async def lifespan(app):
        runner.accept_workers()
        pool = ThreadPoolExecutor(max_workers=_PARALLEL, thread_name_prefix="session-plan")
        responses.pool = pool
        try:
            yield
        finally:
            for stop in tuple(responses.active):
                stop.set()
            responses.pool = None
            await asyncio.to_thread(pool.shutdown, wait=True, cancel_futures=True)

    async def health(request):
        return JSONResponse({"ok": True, "service": provider_daemon.SERVICE, "pid": os.getpid(),
                             "port": port, "instance": instance,
                             "uptime_s": round(time.monotonic() - started, 1)}, headers=_HEADERS)

    async def models(request):
        await _record(dashboard_state.record_catalog_served)
        return JSONResponse(catalog_response(request.query_params.get("client_version")), headers=_HEADERS)

    async def signal_self():
        signal.raise_signal(signal.SIGTERM)

    async def shutdown(request):
        tickets = request.headers.getlist("x-codex-bridge-stop")
        if ("origin" in request.headers or len(tickets) != 1 or
                not provider_daemon.valid_stop_ticket(tickets[0], token, port, os.getpid())):
            return _error("forbidden", "데몬 종료 요청을 확인할 수 없습니다.", 403)
        entry = Path(sys.argv[0]).resolve()
        if (sys.argv[1:2] != ["provider"] or threading.current_thread() is not threading.main_thread()
                or entry not in (runner.ROOT / "run_mcp.py", runner.ROOT / "bridge_mcp" / "__main__.py")):
            return _error("embedded_provider", "이 공급자는 실행한 호스트에서 종료하세요.", 409)
        return Response(status_code=202, headers=_HEADERS, background=BackgroundTask(signal_self))

    routes = [Route("/health", health), Route("/v1/models", models),
              Route("/v1/responses", responses, methods=["POST"]),
              Route(provider_daemon.STOP_PATH, shutdown, methods=["POST"])]
    if dashboard_routes is not None:
        if callable(dashboard_routes):
            routes.append(Mount("/", app=dashboard_routes))
        else:
            routes.extend(dashboard_routes)
    return Starlette(routes=routes, lifespan=lifespan,
                     middleware=[Middleware(_Loopback, port=port, token=token)])
