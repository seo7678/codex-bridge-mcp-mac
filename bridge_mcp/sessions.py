"""Per-server capability handles, never caller-selected remote thread IDs."""
import asyncio
from contextlib import suppress
from dataclasses import dataclass, field
import secrets
import time

from .effort import DOT_MODEL
from .errors import LaneError

MAX_SESSIONS = 16
MAX_HISTORY = 40 * 1024 * 1024
MAX_TOTAL = 128 * 1024 * 1024
ANSWER_RESERVE = 4 * 256000


@dataclass
class Session:
    lane: str
    key: str = field(default_factory=lambda: secrets.token_urlsafe(24))
    thread_id: str | None = None
    via: str = ""
    image_tool: bool = False
    has_files: bool = False
    history: list[dict] = field(default_factory=list)
    size: int = 0
    pending: int = 0
    active: bool = False
    used: float = field(default_factory=time.monotonic)
    model: str | None = None


class Sessions:
    def __init__(self, ttl: int, invoke):
        self.ttl = ttl
        self.invoke = invoke
        self.items: dict[str, Session] = {}
        self.cleaning = set()
        self.archive_slots = asyncio.Semaphore(2)

    def reserve(self, lane: str, n: int, keys: list[str] | None, keep: bool,
                end: bool, image_tool: bool = False, *, model: str | None = None) -> list[Session | None]:
        if image_tool and lane != "dot_astra":
            raise LaneError("invalid_request", "이미지 재조회는 Dot에서만 사용할 수 있습니다.")
        if keys is None:
            if end:
                raise LaneError("invalid_session", "종료할 세션을 지정하세요.")
            if not keep:
                return [None] * n
            if len(self.items) + n > MAX_SESSIONS:
                raise LaneError("session_limit", "보관 중인 세션이 많습니다. 사용 중인 세션을 먼저 종료하세요.")
            selected = [Session(lane, image_tool=bool(image_tool),
                                model=(model or DOT_MODEL) if lane == "dot_astra" else None)
                        for _ in range(n)]
        else:
            if len(keys) != n or len(set(keys)) != n or (keep and end):
                raise LaneError("invalid_session", "각 질문에 서로 다른 세션을 하나씩 지정하세요.")
            selected = []
            for key in keys:
                session = self.items.get(key)
                if session is None or session.lane != lane:
                    raise LaneError("unknown_session", "세션이 만료되었거나 이 도구의 세션이 아닙니다.")
                if model is not None and model != (session.model or DOT_MODEL):
                    raise LaneError("invalid_session", "기존 Dot 세션의 모델과 일치하지 않습니다.")
                if image_tool and not session.image_tool:
                    raise LaneError("invalid_session", "기존 세션에는 이미지 재조회 도구를 추가할 수 없습니다.")
                if session.active:
                    raise LaneError("session_busy", "해당 세션의 앞선 요청이 아직 실행 중입니다.")
                selected.append(session)
        for session in selected:
            self.items[session.key] = session
            session.active = True
        return selected

    def budget(self, session: Session, size: int):
        if session.lane == "dot_astra":
            return
        projected = size + ANSWER_RESERVE
        total = sum(s.size + s.pending for s in self.items.values())
        if session.size + projected > MAX_HISTORY or total + projected > MAX_TOTAL:
            raise LaneError("session_limit", "이력 보관 용량을 초과했습니다. 새 세션으로 시작하세요.")
        session.pending = projected

    def release(self, session: Session, *, discard=False):
        session.pending = 0
        session.active = False
        if discard or not session.via:
            self._drop(session)
        else:
            session.used = time.monotonic()
            asyncio.get_running_loop().call_later(self.ttl, self.prune)

    def prune(self):
        now = time.monotonic()
        for session in tuple(self.items.values()):
            if not session.active and now - session.used >= self.ttl:
                self._drop(session)

    def _drop(self, session: Session):
        if not self.items.pop(session.key, None):
            return
        session.history.clear()
        if session.thread_id:
            task = asyncio.create_task(self._archive(session.thread_id))
            self.cleaning.add(task)
            task.add_done_callback(self.cleaning.discard)

    async def _archive(self, thread_id: str):
        async with self.archive_slots:
            with suppress(Exception):
                await asyncio.to_thread(self.invoke, "dot_astra", "archive", thread_id)

    async def shutdown(self, *, archive_grace: float = 2.0):
        for session in tuple(self.items.values()):
            if not session.active:
                self._drop(session)
        if self.cleaning:
            _, pending = await asyncio.wait(tuple(self.cleaning), timeout=archive_grace)
            for task in pending:
                task.cancel()
