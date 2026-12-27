"""One answer or tool plan in the isolated worker. Never enter the bridge's Auto router."""
import base64
from contextlib import suppress
from importlib import import_module
import json
import os
from pathlib import Path
import re
import shutil
import signal
import ssl
import stat
import subprocess
import sys

from . import tls
from .errors import LaneError
from .effort import normalize


_FREE_MODEL = "deepseek-v4.1-flash-free"
_GO_MODEL = "deepseek-v4.1-flash-1214"
_GO_URL = "https://amr-link.open-design.ai/v1"
_MANAGED = "관리형 OpenCode 설정이 감지되어 무료 레인을 비활성화했습니다."
_TIMEOUT = "DeepSeek 호출 대기 시간이 초과됐습니다."
_INCOMPLETE = "DeepSeek 응답이 비어 있거나 중단되었습니다."
_UPSTREAM = "DeepSeek 호출을 완료하지 못했습니다."


def _managed_opencode_config() -> bool:
    if sys.platform != "darwin":
        return False
    support = Path("/Library/Application Support/opencode")
    managed = Path("/Library/Managed Preferences")
    plist = "ai.opencode.managed.plist"
    files = [support / "opencode.json", support / "opencode.jsonc", managed / plist]
    try:
        import pwd

        user = pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, AttributeError, KeyError, OSError):
        user = os.environ.get("USER")
    if user and user != "." and not any(c in user for c in ("/", "\\", "..", ":")):
        files.append(managed / user / plist)
    return any(path.is_file() or path.is_symlink() for path in files)


def _resolve_cli() -> tuple[Path | None, bool, str]:
    """Use the same executable checks for status, doctor and the actual invocation."""
    missing = "독립 OpenCode CLI 설치 필요"
    if sys.platform == "darwin":
        missing += " (bash scripts/setup-mac.sh)"
    unsafe = (None, False, "독립 OpenCode CLI 경로 또는 권한을 확인하세요.")
    root = os.environ.get("BRIDGE_MCP_HOME")
    if not root or os.environ.get("CODEX_BRIDGE_HOME") != root or not Path(root).is_absolute():
        return unsafe
    name = "opencode.exe" if os.name == "nt" else "opencode"
    exe = Path(root) / "bin" / name
    try:
        if exe.is_symlink() or exe.parent.is_symlink():
            return unsafe
        via_path = not exe.exists()
        if via_path:
            if sys.platform == "darwin" and os.environ.get("BRIDGE_MCP_ALLOW_PATH_OPENCODE") != "1":
                return None, False, missing
            found = shutil.which("opencode" if sys.platform == "darwin" else name)
            if not found:
                return None, False, missing
            exe = Path(found)
        if (not exe.is_absolute() or not exe.is_file() or not os.access(exe, os.X_OK)
                or any(p.casefold() == ".codex-bridge" for path in (exe, exe.resolve()) for p in path.parts)):
            return unsafe
        if not via_path and os.name == "posix":
            geteuid = getattr(os, "geteuid", None)
            if geteuid is None:
                return unsafe
            owner = geteuid()
            file, folder = exe.lstat(), exe.parent.lstat()
            if (not stat.S_ISREG(file.st_mode) or file.st_nlink != 1 or not stat.S_ISDIR(folder.st_mode)
                    or any(st.st_mode & 0o022 or st.st_uid != owner for st in (file, folder))):
                return unsafe
    except (OSError, RuntimeError, ValueError):
        return unsafe
    detail = "미검증 PATH OpenCode 사용" if via_path and sys.platform == "darwin" else "OpenCode CLI 확인"
    return exe, via_path, detail + " · 무료 모델 고정"


def _key():
    key = os.environ.get("BRIDGE_MCP_OPENDESIGN_KEY", "")
    return key if key.isascii() and key.isprintable() and not any(c.isspace() for c in key) else ""


def status(lane: str) -> dict:
    if lane == "opencode_free":
        if _managed_opencode_config():
            return {"configured": False, "detail": _MANAGED}
        exe, _, detail = _resolve_cli()
        return {"configured": exe is not None, "detail": detail}
    if lane == "opendesign_go":
        if os.environ.get("BRIDGE_MCP_ALLOW_OPENDESIGN_GO") != "1":
            return {"configured": False, "detail": "OpenDesign Go 유료 호출 비활성화"}
        if not _key():
            return {"configured": False, "detail": "OpenDesign Go 전용 키 필요"}
        return {"configured": True, "detail": "OpenDesign Go 유료 호출 허용 · 키 설정됨"}
    raise LaneError("invalid_lane", "지원하지 않는 DeepSeek 경로입니다.")


def doctor(lane: str) -> dict:
    try:
        config = status(lane)
        if lane == "opencode_free" and not config["configured"]:
            return {"ok": False, "detail": config["detail"]}
        import_module("backends.opencode_cli" if lane == "opencode_free" else "backends.opendesign")
        tls.context()
        return {"ok": True, "detail": config["detail"]}
    except LaneError as exc:
        return {"ok": False, "detail": exc.message}
    except Exception:
        return {"ok": False, "detail": "DeepSeek 모듈 설치를 확인해 주세요."}


class _GoAuth:
    def get(self):
        return {"api_key": _key()}


_AUTH = re.compile(rb"\b(?:401|402|403)\b|unauthorized|forbidden|authentication|"
                   rb"auth[ _-]?(?:fail|error)|invalid[ _-]?api[ _-]?key|access[ _-]?denied")


class _FreeOut:
    """Track whether submitting the prompt again could duplicate a started turn."""

    def __init__(self, pipe):
        self.pipe = pipe
        self.events = []
        self.stdout_auth_error = False

    @property
    def pre_start(self):
        return self.events in ([], ["error"])

    @property
    def started_only(self):
        return self.events in (["step_start"], ["step_start", "error"])

    @property
    def no_output(self):
        return self.pre_start or self.started_only

    def close(self):
        self.pipe.close()

    def _observe(self, data):
        for line in data.splitlines():
            try:
                kind = json.loads(line).get("type")
            except (ValueError, AttributeError, RecursionError):
                kind = None
            if kind == "error" and _AUTH.search(line.lower()):
                self.stdout_auth_error = True
            if self.no_output:
                self.events.append(kind)
        return data

    def readline(self, size=-1):
        return self._observe(self.pipe.readline(size))

    def read(self, size=-1):
        return self._observe(self.pipe.read(size))

    def __iter__(self):
        for line in self.pipe:
            yield self._observe(line)


class _FreeErr:
    """A generic 502 from the CLI watcher is insufficient evidence for replay."""

    def __init__(self, pipe):
        self.pipe = pipe
        self.reason = None

    def close(self):
        self.pipe.close()

    def __iter__(self):
        seen = False
        for line in self.pipe:
            if b'message="stream error"' in line:
                reason = _refusal(line)
                self.reason = reason if not seen or reason == self.reason else None
                seen = True
            yield line


def _refusal(line: bytes) -> str | None:
    line = line.lower().replace(b'\\"', b'"')
    if _AUTH.search(line) or re.search(rb"timeout|timed out|abort|reset|socket|broken pipe", line):
        return None
    codes = set(re.findall(
        rb'\b(?:status(?:_?code)?|http(?:/[\d.]+)?|code)"?\s*[:=\s]\s*"?(\d{3})\b', line))
    if len(codes) > 1:
        return None
    for field, value in re.findall(rb'''\b(provider|model)["']?\s*[:=]\s*["']?([^"'\s,}]+)''', line):
        if field == b"provider" and value != b"opencode":
            return None
        if field == b"model" and _FREE_MODEL.encode() not in value:
            return None
    if codes <= {b"429"} and (b"free usage limit" in line or b"freeusagelimiterror" in line):
        return "free_quota"
    if codes <= {b"400", b"413", b"422"} and re.search(
            rb"context length.{0,80}(?:exceeded|too long)|maximum context length|"
            rb"context_length_exceeded|prompt is too long", line):
        return "free_context"
    if codes & {b"500", b"502", b"503", b"504", b"529"} or (
            not codes and (b"service unavailable" in line or b"endpoint is unavailable" in line)):
        return "free_outage"
    return None


def _provider_error(exc: Exception) -> LaneError:
    # Never relay stderr, an upstream error body or the request.
    kind = getattr(exc, "kind", None)
    if kind == "cli_timeout":
        return LaneError("timeout", _TIMEOUT)
    if kind == "incomplete":
        return LaneError("invalid_response", _INCOMPLETE)
    if kind == "cli_interrupted":
        return LaneError("upstream_error", _UPSTREAM)
    if isinstance(exc, ssl.SSLError):
        return LaneError("tls_error", "TLS 인증서 검증에 실패했습니다.")
    code = getattr(exc, "status", None)
    if code == 429:
        return LaneError("rate_limited", "DeepSeek 사용 한도에 도달했습니다.")
    if code in (401, 403):
        return LaneError("access_denied", "DeepSeek 요청이 거부되었습니다.")
    return LaneError("upstream_error", _UPSTREAM)


def _descendants(pid: int) -> list[int]:
    snapshot = subprocess.run(["/bin/ps", "-axo", "pid=,ppid="], capture_output=True,
                              text=True, timeout=2, check=True).stdout
    children: dict[int, list[int]] = {}
    for line in snapshot.splitlines():
        try:
            child, parent = map(int, line.split())
        except ValueError:
            continue
        if child > 0:
            children.setdefault(parent, []).append(child)

    seen = {pid}
    pending = [pid]
    descendants = []
    while pending:
        for child in children.get(pending.pop(), ()):
            if child not in seen:
                seen.add(child)
                descendants.append(child)
                pending.append(child)
    return descendants


def _free(payload, exe: Path, *, allowed: set[str] | None = None):
    from backends import opencode_cli, opencode_free

    if opencode_cli.MODEL != _FREE_MODEL:
        raise LaneError("model_mismatch", "무료 모델 설정이 변경되어 중단했습니다.")

    class Control(opencode_free._RelayControl):
        out = None

        def attach(self, proc):
            self.out = proc.stdout = _FreeOut(proc.stdout)
            self.err = proc.stderr = _FreeErr(proc.stderr)
            super().attach(proc)

        def _kill(self):
            proc = self._proc
            if os.name == "posix" and proc is not None and proc.poll() is None:
                with suppress(OSError, ValueError, subprocess.SubprocessError):
                    # Stop new forks before finding descendants that hold the CLI pipes open.
                    sigstop = getattr(signal, "SIGSTOP", None)
                    if sigstop is not None:
                        proc.send_signal(sigstop)
                    sigkill = getattr(signal, "SIGKILL", None)
                    if sigkill is not None:
                        for pid in _descendants(proc.pid):
                            with suppress(ProcessLookupError, PermissionError, OSError):
                                os.kill(pid, sigkill)
            super()._kill()

        def check_auth(self):
            if self.out and self.out.stdout_auth_error:
                raise LaneError("access_denied", "DeepSeek 요청이 거부되었습니다.") from None

    control = Control()
    try:
        # A single run, no replan or relay. _run checks final cost == 0,
        # rejects local actions and strips inherited credentials.
        events = opencode_cli._run(payload, control, exe=str(exe),
                                   temp_root=os.environ.get("BRIDGE_MCP_CLI_TMP") or None)
        answer = _answer(events, allowed=allowed)
    except (opencode_cli.oc.OpencodeError, LaneError) as exc:
        control.check_auth()
        if isinstance(exc, LaneError):
            raise
        out = control.out
        if getattr(exc, "kind", None) or not out or not (out.pre_start or out.started_only):
            raise _provider_error(exc) from None
        # Require agreement between the stream error and the CLI classification.
        reason = control.err.reason
        if reason == "free_quota" and exc.status == 429:
            raise LaneError(reason, "OpenCode 무료 사용 한도에 도달했습니다.") from None
        if reason == "free_context" and exc.status in (400, 413, 422):
            raise LaneError(reason, "OpenCode 무료 모델의 입력 한도를 초과했습니다.") from None
        if reason == "free_outage" and exc.status in (500, 502, 503, 504, 529):
            if not out.pre_start:
                raise LaneError("upstream_error", _UPSTREAM) from None
            raise LaneError(reason, "OpenCode 무료 서비스가 일시 중단되었습니다.") from None
        raise _provider_error(exc) from None
    control.check_auth()
    return answer


def _nonblank(value) -> bool:
    return isinstance(value, str) and bool(value.strip()) and not re.search(r"[\ud800-\udfff]", value)


def _answer(events, *, allowed: set[str] | None = None):
    # None is the text-only contract; an empty set is a plan with no tools.
    chunks, calls = [], []
    ids = set()
    done = False
    total = 0
    for kind, value in events:
        if done:
            raise LaneError("invalid_response", "종료 후 추가 응답을 받았습니다.")
        if kind == "text" and isinstance(value, str):
            total += len(value)
            if total > 256000:
                raise LaneError("answer_limit", "답변이 256,000자를 초과했습니다.")
            if value:
                chunks.append(value)
        elif kind == "tool_call" and allowed is not None:
            if (not isinstance(value, dict) or not _nonblank(value.get("id")) or value["id"] in ids
                    or not isinstance(value.get("name"), str) or value["name"] not in allowed
                    or not isinstance(value.get("input"), dict)):
                raise LaneError("invalid_response", "도구 호출 응답이 올바르지 않습니다.")
            ids.add(value["id"])
            calls.append({key: value[key] for key in ("id", "name", "input")})
        elif (kind == "done" and isinstance(value, dict)
              and value.get("stop_reason") == ("tool_use" if calls else "end_turn")):
            done = True
        elif kind not in ("step_start", "ping", "thinking", "usage"):
            if allowed is not None:
                raise LaneError("invalid_response", _INCOMPLETE)
            raise LaneError("invalid_response", "완전한 텍스트 응답만 지원합니다.")
    answer = "".join(chunks)
    if not done or not (calls or answer.strip()):
        raise LaneError("invalid_response", _INCOMPLETE)
    if allowed is not None:
        return {"text": answer, "calls": calls}
    return answer


def _valid_image(source) -> bool:
    if (not isinstance(source, dict) or source.keys() != {"type", "media_type", "data"}
            or source["type"] != "base64"
            or source["media_type"] not in ("image/png", "image/jpeg", "image/gif", "image/webp")
            or not isinstance(source["data"], str)):
        return False

    from backends import opencode
    from . import documents

    encoded = source["data"]
    # Both wire builders otherwise replace unsupported images (e.g. tiny PNGs)
    # with text. Their sniff only inspects the prefix, not the full input.
    if not opencode._upstream_readable_image(encoded):
        return False
    try:
        raw = base64.b64decode(encoded, validate=True)
        # Reuse the attachment decoder's MIME and integrity checks. Only an
        # exact round trip is valid; send the original, never a replacement.
        return documents.convert(raw, source["media_type"], "") == [{"type": "image", "source": source}]
    except (LaneError, ValueError):
        return False


def _valid_content(role: str, content) -> bool:
    if isinstance(content, str):
        return bool(content.strip()) and not re.search(r"[\ud800-\udfff]", content)
    if role != "user" or not isinstance(content, list):
        return False
    present = False
    for block in content:
        if not isinstance(block, dict):
            return False
        if block.get("type") == "text" and block.keys() == {"type", "text"}:
            text = block["text"]
            if not isinstance(text, str) or not text or re.search(r"[\ud800-\udfff]", text):
                return False
            present |= bool(text.strip())
        elif block.get("type") == "image" and block.keys() == {"type", "source"}:
            if not _valid_image(block["source"]):
                return False
            present = True
        else:
            return False
    return present


def _messages(prompt) -> list[dict]:
    if isinstance(prompt, str) and not prompt.strip():
        raise LaneError("invalid_prompt", "질문을 입력해 주세요.")
    if isinstance(prompt, dict):
        messages = prompt.get("messages") if prompt.keys() == {"messages"} else None
    else:
        messages = [{"role": "user", "content": prompt}]
    invalid = LaneError("invalid_prompt", "질문 또는 이미지 형식이 올바르지 않습니다.")
    if not isinstance(messages, list) or len(messages) % 2 != 1:
        raise invalid
    for index, message in enumerate(messages):
        role = "assistant" if index % 2 else "user"
        if (not isinstance(message, dict) or message.keys() != {"role", "content"}
                or message["role"] != role or not _valid_content(role, message["content"])):
            raise invalid
    return messages


def _plan_block(role, block) -> bool:
    if not isinstance(block, dict):
        return False
    kind = block.get("type")
    if kind == "text":
        return (block.keys() == {"type", "text"} and isinstance(block["text"], str)
                and (role == "result" or bool(block["text"])))
    if kind == "image":
        return role != "assistant" and block.keys() == {"type", "source"} and _valid_image(block["source"])
    if kind == "tool_use" and role == "assistant":
        return (block.keys() == {"type", "id", "name", "input"} and _nonblank(block["id"])
                and _nonblank(block["name"]) and isinstance(block["input"], dict))
    if kind == "tool_result" and role == "user":
        if block.keys() != {"type", "tool_use_id", "content"} or not _nonblank(block["tool_use_id"]):
            return False
        result = block["content"]
        return isinstance(result, str) or (isinstance(result, list) and all(_plan_block("result", b) for b in result))
    return False


def _plan_names(request) -> set[str]:
    # Check each block, not turn alternation or call/result pairing: a partial
    # history can begin with results or mention tools no longer on offer.
    invalid = LaneError("invalid_prompt", "도구 요청 또는 대화 기록의 형식이 올바르지 않습니다.")
    if (not isinstance(request, dict) or request.keys() != {"system", "messages", "tools"}
            or not isinstance(request["system"], str) or not isinstance(request["tools"], list)
            or not isinstance(request["messages"], list) or not request["messages"]):
        raise invalid
    names = set()
    for tool in request["tools"]:
        if (not isinstance(tool, dict) or tool.keys() != {"name", "description", "input_schema"}
                or not _nonblank(tool["name"]) or tool["name"] in names
                or not isinstance(tool["description"], str) or not isinstance(tool["input_schema"], dict)):
            raise invalid
        names.add(tool["name"])
    for message in request["messages"]:
        if (not isinstance(message, dict) or message.keys() != {"role", "content"}
                or message["role"] not in ("user", "assistant")):
            raise invalid
        content = message["content"]
        if _nonblank(content):
            continue
        if not isinstance(content, list) or not content or not all(_plan_block(message["role"], b) for b in content):
            raise invalid
    # The vendor otherwise silently substitutes {} for unserializable inputs.
    try:
        json.dumps(request, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise invalid from None
    return names


def generate(lane: str, prompt: str | list[dict] | dict, effort: str | None = None) -> str:
    return _turn(lane, prompt, effort, planning=False)


def plan(lane: str, request: dict, effort: str | None = None) -> dict:
    """Collect one complete model turn. Only the caller may execute its calls."""
    return _turn(lane, request, effort, planning=True)


def _turn(lane, prompt, effort, *, planning):
    level = normalize(lane, effort)
    try:
        allowed = _plan_names(prompt) if planning else None
        messages = prompt["messages"] if planning else _messages(prompt)
        if lane == "opencode_free":
            if _managed_opencode_config():
                raise LaneError("managed_config", _MANAGED)
            exe, _, detail = _resolve_cli()
            if exe is None:
                raise LaneError("not_configured", detail)
            from backends import opencode

            # The CLI takes OpenAI parts; Go's build_request converts the original
            # Anthropic messages itself with vision enabled for the pinned model.
            wire = opencode.messages_to_openai(messages, vision=True)
            tools = []
            if planning:
                system = opencode.build_system_message(prompt["system"])
                if system:
                    wire.insert(0, system)
                tools = opencode.convert_tools(prompt["tools"])
            return _free({"messages": wire, "tools": tools, "max_tokens": 32000,
                          "reasoning_effort": level}, exe, allowed=allowed)

        config = status(lane)
        if not config["configured"]:
            raise LaneError("not_configured", config["detail"])
        from backends import opendesign

        if (opendesign.BASE_URL, opendesign.MODEL) != (_GO_URL, _GO_MODEL):
            raise LaneError("model_mismatch", "OpenDesign 대상이 변경되어 중단했습니다.")
        body = {"messages": messages, "model": _GO_MODEL, "max_tokens": 32000,
                "output_config": {"effort": level}}
        if planning:
            body.update(system=prompt["system"], tools=prompt["tools"])
        return _answer(opendesign.events(body, _GoAuth()), allowed=allowed)
    except LaneError:
        raise
    except ImportError:
        raise LaneError("dependency_missing", "DeepSeek 모듈 설치를 확인해 주세요.") from None
    except Exception as exc:
        raise _provider_error(exc) from None
