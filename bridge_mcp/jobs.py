"""One MCP process, one owner, at most four independent text requests."""
import asyncio
from dataclasses import dataclass
import secrets
import time

from .errors import LaneError
from .effort import normalize, DOT_MODEL
from .runner import invoke, LANES

PARALLEL = 4
TTL = 1800
KEEP = 64
assert KEEP >= PARALLEL
PAGE = 12000
INPUT = 32000
AUTO = "deepseek_auto"
FALLBACK = {"free_quota", "free_outage", "free_context"}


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


class Jobs:
    """All mutations happen on the single server event loop."""

    def __init__(self):
        self._jobs: dict[str, Job] = {}
        self._reserved = 0

    @property
    def running(self):
        return self._reserved + sum(j.finished is None for j in self._jobs.values())

    def prune(self):
        now = time.monotonic()
        for key, job in list(self._jobs.items()):
            if job.finished is not None and now - job.finished >= TTL:
                del self._jobs[key]

    def _finish(self, job: Job):
        job.finished = time.monotonic()
        asyncio.get_running_loop().call_later(TTL, self.prune)

    def _cancelled_before_start(self, task: asyncio.Task, job: Job):
        if task.cancelled() and job.finished is None:
            job.failure = error("cancelled", "작업이 취소되었습니다.")
            self._finish(job)

    async def _run(self, job: Job, prompt: str):
        try:
            job.via = "opencode_free" if job.lane == AUTO else job.lane
            try:
                job.answer = await asyncio.to_thread(invoke, job.via, "generate", prompt, job.effort)
            except LaneError as exc:
                # The operator opts into automatic forwarding once, at startup. The free
                # process never sees the paid key. No retry loop or OpenCode Go hop.
                if job.lane != AUTO or exc.code not in FALLBACK:
                    raise
                job.fallback_reason = exc.code
                paid = await asyncio.to_thread(invoke, "opendesign_go", "status")
                if not paid["configured"]:
                    raise LaneError("fallback_unavailable", f"{exc.message} {paid['detail']}") from None
                job.via = "opendesign_go"
                job.answer = await asyncio.to_thread(invoke, job.via, "generate", prompt, job.effort)
        except asyncio.CancelledError:
            job.failure = error("cancelled", "작업이 취소되었습니다.")
            raise
        except LaneError as exc:
            job.failure = error(exc.code, exc.message)
        except Exception:
            job.failure = error("worker_failed", "레인 호출 중 오류가 발생했습니다.")
        finally:
            self._finish(job)

    async def start(self, lane: str, prompts: list[str], effort: str | list[str] | None = None) -> dict:
        if lane not in (*LANES, AUTO) or not 1 <= len(prompts) <= PARALLEL:
            return error("invalid_request", "레인 또는 요청 개수를 확인하세요.")
        if any(not isinstance(p, str) or not p.strip() or len(p) > INPUT for p in prompts):
            return error("invalid_prompt", "질문은 각 1~32,000자로 입력하세요.")
        if lane != "dot_astra" and len(prompts) > 1:
            return error("invalid_request", "DeepSeek 요청은 한 번에 한 건만 가능합니다.")
        if isinstance(effort, list) and (lane != "dot_astra" or len(effort) != len(prompts)):
            return error("invalid_effort", "추론 수준의 개수와 질문 개수가 일치해야 합니다.")
        try:
            levels = [normalize(lane, item) for item in (
                effort if isinstance(effort, list) else [effort] * len(prompts))]
        except LaneError as exc:
            return error(exc.code, exc.message)
        self.prune()
        n = len(prompts)
        if self.running + n > PARALLEL:
            return error("busy", "동시 실행 한도는 4건입니다. 이번 요청은 전송되지 않았습니다.")
        # Reserve the entire batch before yielding, so two calls cannot oversubscribe.
        self._reserved += n
        try:
            first = "opencode_free" if lane == AUTO else lane
            config = await asyncio.to_thread(invoke, first, "status")
            if not config["configured"]:
                return error("not_configured", config["detail"])
        except LaneError as exc:
            return error(exc.code, exc.message)
        finally:
            self._reserved -= n
        while len(self._jobs) + n > KEEP:
            oldest = min((j.finished, k) for k, j in self._jobs.items() if j.finished is not None)
            del self._jobs[oldest[1]]
        ids = []
        for prompt, level in zip(prompts, levels):
            key = secrets.token_urlsafe(24)
            job = self._jobs[key] = Job(lane, level)
            job.task = asyncio.create_task(self._run(job, prompt))
            job.task.add_done_callback(lambda task, j=job: self._cancelled_before_start(task, j))
            ids.append(key)
        return {"state": "running", "lane": lane, "job_ids": ids, "efforts": levels,
                "next": "각 ID로 bridge_result를 호출하세요. 같은 질문을 다시 제출하지 마세요."}

    async def result(self, job_id: str, offset: int, wait_seconds: int) -> dict:
        self.prune()
        job = self._jobs.get(job_id)
        if not job:
            return error("unknown_job", "작업 ID를 확인하세요. 서버 재시작 또는 보관 기간 경과 시 만료됩니다.")
        if not 0 <= wait_seconds <= 15 or offset < 0:
            return error("invalid_range", "대기 시간은 0~15초, 시작 위치는 0 이상이어야 합니다.")
        if job.finished is None and wait_seconds:
            # A cancelled poll must never cancel or resubmit the underlying provider call.
            await asyncio.wait([job.task], timeout=wait_seconds)
        info = {"lane": job.lane, "job_id": job_id, "effort": job.effort}
        if job.lane == "dot_astra":
            info["model"] = DOT_MODEL
        if job.via:
            info["provider"] = job.via
        if job.fallback_reason:
            info["fallback_reason"] = job.fallback_reason
        if job.finished is None:
            return {**info, "state": "running", "next": "같은 ID로 bridge_result를 다시 호출하세요."}
        if job.failure:
            return {**info, **job.failure}
        if offset >= len(job.answer):
            return error("invalid_range", "답변 길이를 벗어났습니다.")
        end = offset + PAGE
        return {**info, "state": "done", "text": job.answer[offset:end],
                "next_offset": end if end < len(job.answer) else None}
