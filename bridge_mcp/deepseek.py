"""One text turn in the isolated worker. Never enter the bridge's Auto router."""
import json
import os
from pathlib import Path
import re
import shutil

from .errors import LaneError
from .effort import normalize


_FREE_MODEL = "deepseek-v4.1-flash-free"
_GO_MODEL = "deepseek-v4.1-flash-1214"
_GO_URL = "https://amr-link.open-design.ai/v1"


def _cli_available():
    # Match the copied CLI's lookup without importing the HTTP stack on status.
    root = os.environ.get("BRIDGE_MCP_HOME")
    if not root or os.environ.get("CODEX_BRIDGE_HOME") != root:
        return False
    name = "opencode.exe" if os.name == "nt" else "opencode"
    exe = Path(root) / "bin" / name
    if not exe.is_file():
        found = shutil.which(name)
        if not found:
            return False
        exe = Path(found)
    return (exe.is_absolute() and os.access(exe, os.X_OK)
            and ".codex-bridge" not in exe.resolve().as_posix().lower().split("/"))


def _key():
    key = os.environ.get("BRIDGE_MCP_OPENDESIGN_KEY", "")
    return key if key.isascii() and key.isprintable() and not any(c.isspace() for c in key) else ""


def status(lane: str) -> dict:
    if lane == "opencode_free":
        if _cli_available():
            return {"configured": True, "detail": "OpenCode CLI 확인 · 무료 모델 고정"}
        return {"configured": False, "detail": "독립 OpenCode CLI 설치 필요"}
    if lane == "opendesign_go":
        if os.environ.get("BRIDGE_MCP_ALLOW_OPENDESIGN_GO") != "1":
            return {"configured": False, "detail": "OpenDesign Go 유료 호출 비활성화"}
        if not _key():
            return {"configured": False, "detail": "OpenDesign Go 전용 키 필요"}
        return {"configured": True, "detail": "OpenDesign Go 유료 호출 허용 · 키 설정됨"}
    raise LaneError("invalid_lane", "지원하지 않는 DeepSeek 경로입니다.")


class _GoAuth:
    def get(self):
        return {"api_key": _key()}


class _CliPipe:
    """Observe the copied _run's two stdout reads and its stderr iterator.

    _run buffers text until validation, while its stderr watcher turns *any*
    unknown stream error into 502. Neither a silent generator nor a generic
    502 alone is sufficient evidence to replay on another provider.
    """

    def __init__(self, pipe):
        self.pipe = pipe
        self.events = []
        self.reason = None

    @property
    def no_output(self):
        return self.events in ([], ["step_start"], ["error"], ["step_start", "error"])

    def close(self):
        self.pipe.close()

    def _observe(self, data):
        for line in data.splitlines():
            try:
                kind = json.loads(line).get("type")
            except (ValueError, AttributeError, RecursionError):
                kind = None
            self.events.append(kind)
            if not self.no_output:
                break
        return data

    def readline(self, size):
        return self._observe(self.pipe.readline(size))

    def read(self, size):
        return self._observe(self.pipe.read(size))

    def __iter__(self):
        for line in self.pipe:
            if b'message="stream error"' in line:
                self.reason = _refusal(line.lower())
            yield line


def _refusal(line):
    # Never keep upstream diagnostics or infer an outage from an arbitrary
    # CLI exit code. Require an explicit refusal, not just the word "context".
    codes = set(re.findall(
        rb'\b(?:http(?:/\S+)? |status(?:code|_code)?"?\s*[:=]\s*"?)([45]\d\d)\b', line))
    if len(codes) > 1 or re.search(
            rb'\b(?:401|402|403|unauthorized|forbidden|authentication|invalid api key|access denied)\b', line):
        return None
    if codes <= {b"429"} and (b"free usage limit" in line or b"freeusagelimiterror" in line):
        return "free_quota"
    if codes <= {b"400", b"413"} and (
            b"context_length_exceeded" in line or b"prompt is too long" in line
            or re.search(rb'context length.{0,80}(?:exceeded|too long|is \d+ tokens)', line)
            or re.search(rb'exceed\w* .{0,40}context length', line)):
        return "free_context"
    if codes & {b"500", b"502", b"503", b"504", b"529"} or (
            not codes and (b"service unavailable" in line or b"endpoint is unavailable" in line)):
        return "free_outage"
    return None


def _free(payload):
    from backends import opencode_cli, opencode_free

    if opencode_cli.MODEL != _FREE_MODEL:
        raise LaneError("model_mismatch", "무료 모델 설정이 변경되어 중단했습니다.")

    class Control(opencode_free._RelayControl):
        def attach(self, proc):
            self.out = proc.stdout = _CliPipe(proc.stdout)
            self.err = proc.stderr = _CliPipe(proc.stderr)
            super().attach(proc)

    control = Control()
    try:
        # A single run, no replan or relay. _run checks final cost == 0,
        # rejects local actions and strips inherited credentials.
        return _answer(opencode_cli._run(payload, control))
    except opencode_cli.oc.OpencodeError as exc:
        if exc.kind or not hasattr(control, "out") or not control.out.no_output:
            raise
        # Match the exact classification from the copied watcher as well.
        reason = control.err.reason
        if reason == "free_quota" and exc.status == 429:
            raise LaneError(reason, "OpenCode 무료 사용 한도에 도달했습니다.") from None
        if reason == "free_context" and exc.status == 400:
            raise LaneError(reason, "OpenCode 무료 모델의 입력 한도를 초과했습니다.") from None
        if reason == "free_outage" and exc.status == 502:
            raise LaneError(reason, "OpenCode 무료 서비스가 일시 중단되었습니다.") from None
        raise


def _answer(events):
    chunks = []
    done = False
    for kind, value in events:
        if done:
            raise LaneError("invalid_response", "종료 후 추가 응답을 받았습니다.")
        if kind == "text" and isinstance(value, str):
            chunks.append(value)
        elif kind == "done" and value.get("stop_reason") == "end_turn":
            done = True
        elif kind not in ("step_start", "ping", "thinking", "usage"):
            raise LaneError("invalid_response", "완전한 텍스트 응답만 지원합니다.")
    answer = "".join(chunks)
    if not done or not answer.strip():
        raise LaneError("invalid_response", "DeepSeek 응답이 비어 있거나 중단되었습니다.")
    return answer


def generate(lane: str, prompt: str, effort: str | None = None) -> str:
    level = normalize(lane, effort)
    if not isinstance(prompt, str) or not prompt.strip():
        raise LaneError("invalid_prompt", "질문을 입력해 주세요.")
    config = status(lane)
    if not config["configured"]:
        raise LaneError("not_configured", config["detail"])
    messages = [{"role": "user", "content": prompt}]
    try:
        if lane == "opencode_free":
            return _free({"messages": messages, "tools": [], "max_tokens": 32000,
                          "reasoning_effort": level})

        from backends import opendesign

        if (opendesign.BASE_URL, opendesign.MODEL) != (_GO_URL, _GO_MODEL):
            raise LaneError("model_mismatch", "OpenDesign 대상이 변경되어 중단했습니다.")
        body = {"messages": messages, "model": _GO_MODEL, "max_tokens": 32000,
                "output_config": {"effort": level}}
        return _answer(opendesign.events(body, _GoAuth()))
    except LaneError:
        raise
    except ImportError:
        raise LaneError("dependency_missing", "DeepSeek 모듈 설치를 확인해 주세요.") from None
    except Exception as exc:
        # Never relay stderr, a raw upstream error or a request body.
        code = getattr(exc, "status", None)
        if code == 429:
            raise LaneError("rate_limited", "DeepSeek 사용 한도에 도달했습니다.") from None
        if code in (401, 403):
            raise LaneError("access_denied", "DeepSeek 요청이 거부되었습니다.") from None
        raise LaneError("upstream_error", "DeepSeek 호출을 완료하지 못했습니다.") from None
