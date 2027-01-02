"""One answer or tool plan in the isolated worker. Never enter the bridge's Auto router."""
import base64
from contextlib import contextmanager, suppress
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
import threading

from . import lane_keys, tls
from .errors import LaneError
from .effort import normalize


_FREE_MODEL = "deepseek-v4.1-flash-free"
_OPENCODE_GO_MODEL = "deepseek-v4.1-flash"
_OPENCODE_GO_URL = "https://opencode.ai/zen/go/v1"
_GO_MODEL = "deepseek-v4.1-flash-eco-1214"
_GO_MEDIA_MODEL = "deepseek-v4.1-flash-1214"
_GO_MODELS = (_GO_MODEL, _GO_MEDIA_MODEL)
_GO_URL = "https://amr-link.open-design.ai/v1"
_MANAGED = "관리형 OpenCode 설정이 감지되어 무료 레인을 비활성화했습니다."
_TIMEOUT = "DeepSeek 호출 대기 시간이 초과됐습니다."
_INCOMPLETE = "DeepSeek 응답이 비어 있거나 중단되었습니다."
_UPSTREAM = "DeepSeek 호출을 완료하지 못했습니다."
_LABELS = {"opendesign_go": "OpenDesign Go", "opencode_go": "OpenCode Go"}
_PROBE_MODELS = {"opencode_free": _FREE_MODEL, "opencode_go": _OPENCODE_GO_MODEL,
                 "opendesign_go": _GO_MODEL}
_PROBE_PROMPT = "What does this Python code print? print(6 * 7)\nReply with the number only."
_GO_WIRE_LOCK = threading.RLock()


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


def _home():
    raw = os.environ.get("BRIDGE_MCP_HOME")
    return Path(raw) if raw is not None else None


def _paid_detail(lane, allowed):
    label = _LABELS[lane]
    if allowed:
        return f"{label} 유료 호출 허용 · 키 설정됨"
    flag, _ = lane_keys.env_names(lane)
    if os.environ.get(flag) == "1":
        return f"{label} 전용 키 필요"
    return f"{label} 유료 호출 비활성화"


def status(lane: str) -> dict:
    if lane == "opencode_free":
        if _managed_opencode_config():
            return {"configured": False, "detail": _MANAGED}
        exe, _, detail = _resolve_cli()
        return {"configured": exe is not None, "detail": detail}
    if lane in _LABELS:
        _, allowed, _ = lane_keys.resolve_key(lane, _home())
        return {"configured": allowed, "detail": _paid_detail(lane, allowed)}
    raise LaneError("invalid_lane", "지원하지 않는 DeepSeek 경로입니다.")


def doctor(lane: str) -> dict:
    try:
        config = status(lane)
        if lane == "opencode_free" and not config["configured"]:
            return {"ok": False, "detail": config["detail"]}
        module = {"opencode_free": "opencode_cli", "opencode_go": "opencode",
                  "opendesign_go": "opendesign"}[lane]
        import_module("backends." + module)
        tls.context()
        return {"ok": True, "detail": config["detail"]}
    except LaneError as exc:
        return {"ok": False, "detail": exc.message}
    except Exception:
        return {"ok": False, "detail": "DeepSeek 모듈 설치를 확인해 주세요."}


class _GoAuth:
    def __init__(self, key):
        self._key = key

    def get(self):
        return {"api_key": self._key}


def _authorize(lane, candidate, home):
    flag, _ = lane_keys.env_names(lane)
    if candidate is not None:
        if os.environ.get(flag, "") not in ("", "1"):
            raise LaneError("not_configured", _paid_detail(lane, False))
        return lane_keys.validate_key(candidate), "candidate"
    key, allowed, source = lane_keys.resolve_key(lane, home)
    if not allowed:
        raise LaneError("not_configured", _paid_detail(lane, False))
    return key, source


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


class _GoWire:
    """Bind the explicit Go wire ID to MCP's image and effort contract for one turn."""

    def __init__(self, adapter, client, body):
        self.adapter = adapter
        self.client = client
        self.body = body
        self.thread = threading.get_ident()

    def __getattr__(self, name):
        return getattr(self.client, name)

    @contextmanager
    def stream(self, method, url, **options):
        if threading.get_ident() != self.thread:
            with self.client.stream(method, url, **options) as response:
                yield response
            return

        payload = options.get("json")
        if (method != "POST" or url != _OPENCODE_GO_URL + "/chat/completions"
                or not isinstance(payload, dict) or payload.get("model") != _OPENCODE_GO_MODEL):
            raise LaneError("model_mismatch", "OpenCode Go 대상이 변경되어 중단했습니다.")

        # The vendor registry enables vision for the internal alias deepseek-flash.
        # This lane passes the literal wire ID. Preserve images, historical tool
        # results and the original first user message (including any marker text).
        messages = self.adapter.messages_to_openai(self.body["messages"], vision=True)
        system = self.adapter.build_system_message(self.body.get("system"))
        if system:
            messages.insert(0, system)
        level = self.body["output_config"]["effort"]
        options["json"] = dict(payload, messages=messages, reasoning_effort=level,
                               thinking={"type": "disabled" if level == "low" else "enabled"})

        with self.client.stream(method, url, **options) as response:
            status_code = response.status_code
            if status_code == 200:
                yield response
                return
            # These codes are eligible only at the HTTP boundary. No parser
            # exception, socket abort or error in a 200 stream gets this code.
            if status_code in (401, 403):
                raise LaneError("go_access_denied", "OpenCode Go에서 전용 키를 거절했습니다.")
            if status_code == 402:
                raise LaneError("go_payment_required", "OpenCode Go 결제 상태를 확인하세요.")
            if status_code == 429:
                raise LaneError("go_quota", "OpenCode Go 사용 한도에 도달했습니다.")
            if status_code in (500, 502, 503, 504, 529):
                raise LaneError("go_outage", "OpenCode Go 서비스를 일시적으로 사용할 수 없습니다.")
            raise LaneError("upstream_error", _UPSTREAM)


def _opencode_go(body, auth, allowed):
    from backends import opencode

    # A worker owns one turn. Also restore the binding for direct library callers.
    with _GO_WIRE_LOCK:
        client = opencode.client
        opencode.client = _GoWire(opencode, client, body)
        try:
            events = opencode.iter_events(body, auth, attempts=1, base_url=_OPENCODE_GO_URL,
                                          wire_model=_OPENCODE_GO_MODEL)
            return _answer(events, allowed=allowed)
        finally:
            opencode.client = client


def generate(lane: str, prompt: str | list[dict] | dict, effort: str | None = None) -> str:
    return _turn(lane, prompt, effort, planning=False)


def plan(lane: str, request: dict, effort: str | None = None) -> dict:
    """Collect one complete model turn. Only the caller may execute its calls."""
    return _turn(lane, request, effort, planning=True)


def _turn(lane, prompt, effort, *, planning, auth=None, checking=False):
    if lane not in _PROBE_MODELS:
        raise LaneError("invalid_lane", "지원하지 않는 DeepSeek 경로입니다.")
    level = normalize(lane, effort)
    max_tokens = 256 if checking else 32000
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

            wire = opencode.messages_to_openai(messages, vision=True)
            tools = []
            if planning:
                system = opencode.build_system_message(prompt["system"])
                if system:
                    wire.insert(0, system)
                tools = opencode.convert_tools(prompt["tools"])
            return _free({"messages": wire, "tools": tools, "max_tokens": max_tokens,
                          "reasoning_effort": level}, exe, allowed=allowed)

        if auth is None:
            key, _ = _authorize(lane, None, _home())
            auth = _GoAuth(key)
        body = {"messages": messages, "model": _PROBE_MODELS[lane], "max_tokens": max_tokens,
                "output_config": {"effort": level}}
        if planning:
            body.update(system=prompt["system"], tools=prompt["tools"])
        if lane == "opencode_go":
            return _opencode_go(body, auth, allowed)

        from backends import opendesign

        if (opendesign.BASE_URL, opendesign.MODEL, getattr(opendesign, "MEDIA_MODEL", None)) != (
                _GO_URL, _GO_MODEL, _GO_MEDIA_MODEL):
            raise LaneError("model_mismatch", "OpenDesign 대상이 변경되어 중단했습니다.")
        target = opendesign.model_for_body(body)
        if target not in _GO_MODELS or (checking and target != _GO_MODEL):
            raise LaneError("model_mismatch", "OpenDesign 모델 선택을 확인하세요.")
        body["model"] = target
        return _answer(opendesign.events(body, auth, wire_model=target), allowed=allowed)
    except LaneError:
        raise
    except ImportError:
        raise LaneError("dependency_missing", "DeepSeek 모듈 설치를 확인해 주세요.") from None
    except Exception as exc:
        raise _provider_error(exc) from None


_PROBE_DETAILS = {
    None: "검증 응답 42를 확인했습니다.",
    "invalid_lane": "지원하지 않는 DeepSeek 경로입니다.",
    "invalid_key": "전용 키 형식을 확인하세요.",
    "not_configured": "레인 활성화 상태와 전용 설정을 확인하세요.",
    "configuration": "MCP 전용 상태 디렉터리를 확인하세요.",
    "managed_config": _MANAGED,
    "model_mismatch": "레인 모델 또는 대상 주소를 확인하세요.",
    "invalid_response": "완전한 검증 응답 42를 받지 못했습니다.",
    "answer_limit": "검증 응답 크기를 초과했습니다.",
    "timeout": _TIMEOUT,
    "tls_error": "TLS 인증서 검증에 실패했습니다.",
    "dependency_missing": "DeepSeek 모듈 설치를 확인해 주세요.",
    "access_denied": "DeepSeek 요청이 거부되었습니다.",
    "rate_limited": "DeepSeek 사용 한도에 도달했습니다.",
    "go_access_denied": "OpenCode Go에서 전용 키를 거절했습니다.",
    "go_payment_required": "OpenCode Go 결제 상태를 확인하세요.",
    "go_quota": "OpenCode Go 사용 한도에 도달했습니다.",
    "go_outage": "OpenCode Go 서비스를 일시적으로 사용할 수 없습니다.",
    "free_quota": "OpenCode 무료 사용 한도에 도달했습니다.",
    "free_context": "OpenCode 무료 모델의 입력 한도를 초과했습니다.",
    "free_outage": "OpenCode 무료 서비스를 일시적으로 사용할 수 없습니다.",
    "upstream_error": _UPSTREAM,
    "worker_failed": "독립 실행 환경 및 패키지 설치를 확인하세요.",
    "shutting_down": "서버가 종료 중입니다.",
    "probe_failed": "레인 검증을 완료하지 못했습니다.",
}


def _probe_result(lane, code):
    if not isinstance(lane, str) or lane not in _PROBE_MODELS:
        lane, code = "", "invalid_lane"
    if code is not None and (not isinstance(code, str) or code not in _PROBE_DETAILS):
        code = "probe_failed"
    return {"ok": code is None, "lane": lane, "model": _PROBE_MODELS.get(lane, ""),
            "error_code": code, "detail": _PROBE_DETAILS[code]}


def probe(lane: str, api_key: str | None = None) -> dict:
    if not isinstance(lane, str) or lane not in _PROBE_MODELS:
        return _probe_result("", "invalid_lane")
    home = _home()
    key, source = "", ""
    try:
        auth = None
        if lane != "opencode_free":
            key, source = _authorize(lane, api_key, home)
            auth = _GoAuth(key)
        elif api_key is not None:
            return _probe_result(lane, "invalid_key")
        answer = _turn(lane, _PROBE_PROMPT, "low", planning=False, auth=auth, checking=True)
        result = _probe_result(lane, None if answer.strip() == "42" else "invalid_response")
    except LaneError as exc:
        result = _probe_result(lane, exc.code)
    except Exception:
        result = _probe_result(lane, "probe_failed")
    if source == "store":
        try:
            lane_keys._record_check(lane, key, result, home)
        except LaneError:
            return _probe_result(lane, "configuration")
    return result
