"""One MCP process, one owner, at most four independent provider requests."""
import asyncio
from dataclasses import dataclass, field
import secrets
import time

from . import attachments, lane_keys
from .errors import LaneError
from .effort import normalize, normalize_dot_model, DOT_MODEL
from .runner import invoke, LANES
from .sessions import Sessions, Session, ANSWER_RESERVE

PARALLEL = 4
TTL = 1800
KEEP = 64
assert KEEP >= PARALLEL
PAGE = 12000
INPUT = 32000
AUTO = "deepseek_auto"
FALLBACK = {"free_quota", "free_outage", "free_context"}
_GO_FALLBACK = {"not_configured", "go_quota", "go_access_denied", "go_payment_required", "go_outage"}


def error(code: str, message: str) -> dict:
    return {"state": "error", "code": code, "message": message}


@dataclass
class Job:
    lane: str
    effort: str
    via: str = ""
    fallback_reason: str | None = None
    task: asyncio.Task | None = None
    finished: float | None = None
    answer: str = ""
    failure: dict | None = None
    session: Session | None = None
    end_session: bool = False
    image_tool: bool = False
    media: list[dict] = field(default_factory=list)
    model: str | None = None
    free_unavailable: str | None = None


class Jobs:
    """All mutations happen on the single server event loop."""

    def __init__(self):
        self._jobs: dict[str, Job] = {}
        self._reserved = 0
        self.sessions = Sessions(TTL, lambda *args: invoke(*args))

    @property
    def running(self):
        return self._reserved + sum(j.finished is None for j in self._jobs.values())

    def prune(self):
        self.sessions.prune()
        now = time.monotonic()
        for key, job in list(self._jobs.items()):
            if job.finished is not None and now - job.finished >= TTL:
                del self._jobs[key]

    def _finish(self, job: Job):
        job.finished = time.monotonic()
        if job.session:
            self.sessions.release(job.session, discard=bool(job.failure) or job.end_session)
        asyncio.get_running_loop().call_later(TTL, self.prune)

    def _cancelled_before_start(self, task: asyncio.Task, job: Job):
        if task.cancelled() and job.finished is None:
            job.failure = error("cancelled", "작업이 취소되었습니다.")
            self._finish(job)

    async def _send(self, job: Job, prompt: str | list):
        session = job.session
        options = {"model": job.model} if job.model and job.model != DOT_MODEL else {}
        if session and job.lane == "dot_astra":
            request = {"thread_id": session.thread_id, "content": prompt}
            if job.image_tool:
                request["image_tool"] = True
            reply = await asyncio.to_thread(invoke, job.via, "session", request, job.effort, **options)
            if session.thread_id and session.thread_id != reply["thread_id"]:
                raise LaneError("invalid_session", "응답 스레드가 기존 세션과 일치하지 않습니다.")
            session.thread_id = reply["thread_id"]
            job.answer = reply["text"]
        else:
            user = {"role": "user", "content": prompt}
            request = {"messages": [*session.history, user]} if session and session.history else prompt
            if job.image_tool:
                request = {"content": prompt, "image_tool": True}
            job.answer = await asyncio.to_thread(invoke, job.via, "generate", request, job.effort, **options)
            if session and not job.end_session:
                session.has_files |= bool(job.media)
                session.history.extend([user, {"role": "assistant", "content": job.answer}])
                session.size += session.pending - ANSWER_RESERVE + len(job.answer.encode("utf-8"))
        if session:
            session.via = job.via

    async def _has_paid_fallback(self) -> bool:
        try:
            if (await asyncio.to_thread(lane_keys.read_lane, "opencode_go"))["configured"]:
                return True
        except LaneError as exc:
            if exc.code in {"cancelled", "shutting_down"}:
                raise
        try:
            return bool((await asyncio.to_thread(invoke, "opendesign_go", "status"))["configured"])
        except LaneError as exc:
            if exc.code in {"cancelled", "shutting_down"}:
                raise
            return False

    async def _paid(self, job, prompt, free_failure):
        job.fallback_reason = free_failure.code
        go_failure = None
        # Avoid launching an extra interpreter for an unconfigured optional leg.
        # The chosen worker resolves authorization again immediately before use.
        try:
            go = await asyncio.to_thread(lane_keys.read_lane, "opencode_go")
        except LaneError as exc:
            if exc.code in {"cancelled", "shutting_down"}:
                raise
            go = {"configured": False}
        if go["configured"]:
            job.via = "opencode_go"
            try:
                await self._send(job, prompt)
                return
            except LaneError as exc:
                if exc.code not in _GO_FALLBACK:
                    raise
                go_failure = exc

        try:
            design = await asyncio.to_thread(invoke, "opendesign_go", "status")
        except LaneError as exc:
            if exc.code in {"cancelled", "shutting_down"}:
                raise
            design = {"configured": False, "detail": exc.message}
        if not design["configured"]:
            if go_failure is not None:
                raise go_failure
            raise LaneError("fallback_unavailable", f"{free_failure.message} {design['detail']}") from None
        job.via = "opendesign_go"
        await self._send(job, prompt)

    async def _run(self, job: Job, prompt: str | list, allow_paid_files: bool):
        try:
            pinned = job.session and job.session.via
            job.via = pinned or ("opencode_free" if job.lane == AUTO else job.lane)
            try:
                if job.lane == AUTO and not pinned:
                    if job.free_unavailable:
                        raise LaneError("free_outage", job.free_unavailable)
                    remaining = await asyncio.to_thread(lane_keys.free_cooldown_remaining)
                    if remaining > 0:
                        raise LaneError("free_quota", "OpenCode 무료 사용 한도 대기 중입니다.")
                await self._send(job, prompt)
            except LaneError as exc:
                if job.lane != AUTO or pinned or exc.code not in FALLBACK:
                    raise
                if (job.media or (job.session and job.session.has_files)) and not allow_paid_files:
                    raise LaneError(exc.code, f"{exc.message} 첨부의 유료 전환은 승인되지 않았습니다.") from None
                await self._paid(job, prompt, exc)
        except asyncio.CancelledError:
            job.failure = error("cancelled", "작업이 취소되었습니다.")
            raise
        except LaneError as exc:
            job.failure = error(exc.code, exc.message)
        except Exception:
            job.failure = error("worker_failed", "레인 호출 중 오류가 발생했습니다.")
        finally:
            self._finish(job)

    async def start(self, lane: str, prompts: list[str], effort: str | list[str] | None = None, *,
                    files=(), inline_files=(), file_indices=None, keep_session=False,
                    session_ids=None, end_session=False, allow_paid_files=False, image_tool=False,
                    model: str | None = None) -> dict:
        n = len(prompts)
        if lane not in (*LANES, AUTO) or not 1 <= n <= PARALLEL:
            return error("invalid_request", "레인 또는 요청 개수를 확인하세요.")
        if any(not isinstance(p, str) or not p.strip() or len(p) > INPUT for p in prompts):
            return error("invalid_prompt", "질문은 각 1~32,000자로 입력하세요.")
        if lane != "dot_astra" and n > 1:
            return error("invalid_request", "DeepSeek 요청은 한 번에 한 건만 가능합니다.")
        if isinstance(effort, list) and (lane != "dot_astra" or len(effort) != n):
            return error("invalid_effort", "추론 수준의 개수와 질문 개수가 일치해야 합니다.")
        self.prune()
        if self.running + n > PARALLEL:
            return error("busy", "동시 실행 한도는 4건입니다. 이번 요청은 전송되지 않았습니다.")
        try:
            if model is not None:
                if lane != "dot_astra":
                    raise LaneError("invalid_model", "Dot 레인에서만 모델을 선택할 수 있습니다.")
                model = normalize_dot_model(model)
            levels = [normalize(lane, item) for item in (
                effort if isinstance(effort, list) else [effort] * n)]
            indices = attachments.distribution(len(files) + len(inline_files), n, file_indices)
            sessions = self.sessions.reserve(lane, n, session_ids, keep_session, end_session,
                                             image_tool, model=model)
        except LaneError as exc:
            return error(exc.code, exc.message)

        self._reserved += n
        ready = False
        free_unavailable = None
        try:
            first = "opencode_free" if lane == AUTO else lane
            for provider in {s.via if s and s.via else first for s in sessions}:
                if (lane == AUTO and provider in lane_keys.PAID_LANES and not allow_paid_files
                        and (files or inline_files or any(s and s.has_files for s in sessions))):
                    return error("confirmation_required", "유료 세션에 첨부를 보내려면 이번 요청에 동의가 필요합니다.")
                try:
                    config = await asyncio.to_thread(invoke, provider, "status")
                except LaneError as exc:
                    if lane == AUTO and provider == "opencode_free" and exc.code not in {"cancelled", "shutting_down"}:
                        config = {"configured": False, "detail": exc.message}
                    else:
                        raise
                if not config["configured"]:
                    if lane == AUTO and provider == "opencode_free" and await self._has_paid_fallback():
                        if (files or inline_files or any(s and s.has_files for s in sessions)) and not allow_paid_files:
                            return error("confirmation_required", "무료 레인을 사용할 수 없어 유료 전환이 필요하지만 첨부 전송이 승인되지 않았습니다.")
                        free_unavailable = config["detail"]
                        continue
                    return error("not_configured", config["detail"])
            loaded = await attachments.prepare(files, inline_files)
            for session, question, row in zip(sessions, prompts, indices):
                if session:
                    self.sessions.budget(session, len(question.encode("utf-8")) + sum(loaded[i].size for i in row))
            ready = True
        except LaneError as exc:
            return error(exc.code, exc.message)
        finally:
            self._reserved -= n
            if not ready:
                for session in sessions:
                    if session:
                        self.sessions.release(session)
        while len(self._jobs) + n > KEEP:
            oldest = min((j.finished, k) for k, j in self._jobs.items() if j.finished is not None)
            del self._jobs[oldest[1]]
        ids = []
        for question, level, row, session in zip(prompts, levels, indices, sessions):
            key = secrets.token_urlsafe(24)
            selected = [loaded[i] for i in row]
            target = None
            if lane == "dot_astra":
                target = normalize_dot_model(session.model if session else model)
            job = self._jobs[key] = Job(lane, level, session=session, end_session=end_session,
                                        image_tool=session.image_tool if session else image_tool,
                                        model=target, free_unavailable=free_unavailable)
            job.media = [{"index": i, "mode": loaded[i].mode, "images": loaded[i].images} for i in row]
            prompt = attachments.content(question, selected)
            job.task = asyncio.create_task(self._run(job, prompt, allow_paid_files))
            job.task.add_done_callback(lambda task, j=job: self._cancelled_before_start(task, j))
            ids.append(key)
        response = {"state": "running", "lane": lane, "job_ids": ids, "efforts": levels,
                    "next": "각 ID로 bridge_result를 호출하세요. 같은 질문을 다시 제출하지 마세요."}
        if sessions[0]:
            response["session_ids"] = [s.key for s in sessions]
        if loaded:
            response["file_indices"] = indices
        return response

    async def result(self, job_id: str, offset: int, wait_seconds: int, *, output="text"):
        self.prune()
        job = self._jobs.get(job_id)
        if not job:
            return error("unknown_job", "작업 ID를 확인하세요. 서버 재시작 또는 보관 기간 경과 시 만료됩니다.")
        if not 0 <= wait_seconds <= 15 or offset < 0 or (output != "text" and offset):
            return error("invalid_range", "대기 시간은 0~15초입니다. 파일은 시작 위치 0에서 조회하세요.")
        if job.finished is None and wait_seconds:
            await asyncio.wait([job.task], timeout=wait_seconds)
        info = {"lane": job.lane, "job_id": job_id, "effort": job.effort}
        if job.lane == "dot_astra":
            info["model"] = job.model or DOT_MODEL
        if job.via:
            info["provider"] = job.via
        if job.fallback_reason:
            info["fallback_reason"] = job.fallback_reason
        if job.media:
            info["attachments"] = job.media
        if job.image_tool:
            info["image_tool"] = True
        if job.session:
            if job.session.key in self.sessions.items:
                info["session_id"] = job.session.key
            else:
                info["session_closed"] = True
        if job.finished is None:
            return {**info, "state": "running", "next": "같은 ID로 bridge_result를 다시 호출하세요."}
        if job.failure:
            return {**info, **job.failure}
        if offset >= len(job.answer):
            return error("invalid_range", "답변 길이를 벗어났습니다.")
        end = offset + PAGE
        result = {**info, "state": "done", "text": job.answer[offset:end],
                  "next_offset": end if end < len(job.answer) else None}
        if output == "text":
            return result
        from .artifacts import render_result
        try:
            return await asyncio.to_thread(render_result, result, job.answer, output)
        except LaneError as exc:
            return error(exc.code, exc.message)
