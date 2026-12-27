"""A private, single-turn Responses endpoint. It never executes a model call itself."""
import asyncio
from contextlib import suppress
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import threading

import h11
from jsonschema import Draft202012Validator
from referencing import Registry

from . import codex_wire, runner
from .errors import LaneError

_LIMIT = 48 * 1024 * 1024
_TOOLS = {"exec_command": "function", "write_stdin": "function", "view_image": "function",
          "apply_patch": "custom"}
_DENIED = re.compile(r"blocked by policy|rejected by user approval|writing outside of the project|"
                     r"failed to prepare (?:fs |Windows )?sandbox|refusing to run unsandboxed", re.I)
_FAILED = re.compile(r"^(?:patch rejected:|apply_patch (?:verification )?failed|exec_command failed:|"
                     r"write_stdin failed:|unable to (?:open|locate) image|view_image failed:)", re.I)


def _invalid():
    return LaneError("invalid_request", "Codex 요청이나 도구 계약이 올바르지 않습니다.")


def _local(root: Path, raw: str, scratch: Path | None = None) -> Path:
    path = Path(raw)
    path = path if path.is_absolute() else root / path
    # A not-yet-created path is a recoverable tool result, not a protocol error.
    resolved = path.resolve(strict=False)
    if not resolved.is_relative_to(root) and not (scratch and resolved.is_relative_to(scratch)):
        raise _invalid()
    return path


def _tools(body, write):
    # Only actual Codex built-ins. Never import other MCPs, namespaces, approval
    # tools, subagents or network tools that may have been advertised by the CLI.
    allowed = {k: v for k, v in _TOOLS.items() if write or k != "apply_patch"}
    tools = [t for t in body["tools"] if not t.get("namespace") and t.get("name") in allowed
             and t.get("type") == allowed[t["name"]]]
    if {t["name"] for t in tools} != allowed.keys():
        raise LaneError("incompatible_codex", "Codex CLI가 필요한 로컬 도구를 제공하지 않았습니다.")
    return tools


def _guard(root, calls, tools, scratch=None):
    schemas = {t["name"]: t["input_schema"] for t in tools}
    for call in calls:
        name, args = call["name"], call["input"]
        Draft202012Validator(schemas[name], registry=Registry()).validate(args)
        if name == "exec_command":
            if args.get("workdir"):
                _local(root, args["workdir"], scratch)
            if args.get("shell") or args.get("login") is True:
                raise _invalid()
            args["login"] = False
        elif name == "view_image":
            # The native tool, subject to the sandbox, will read the file.
            path = _local(root, args["path"], scratch)
            if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1)):
                raise _invalid()


class Turn:
    """One nonce, one endpoint, one in-flight model step, one pinned account lane."""
    def __init__(self, root: Path, lane: str, effort: str, write: bool):
        self.root, self.lane, self.effort, self.write = root, lane, effort, write
        self.model = 'bridge-' + lane.replace('_', '-')
        self.token = secrets.token_urlsafe(32)
        self.stop = threading.Event()
        self.error = None
        self.events = []
        self.steps = 0
        self.final = None
        self.scratch: Path | None = None
        self.saved_thread: str | None = None
        self._pending = {}
        self._seen = set()
        self._tasks = set()
        self._busy = False

    async def __aenter__(self):
        self.server = await asyncio.start_server(self._serve, '127.0.0.1', 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc):
        self.stop.set()
        self.server.close()
        await self.server.wait_closed()
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def _results(self, messages):
        if not self._pending:
            return
        # Codex replays history on each POST. Attribute only this step's calls.
        blocked = False
        for msg in messages:
            # The wire groups parallel tool results first, followed by optional
            # labels and detached pixels. Count each pixel only in its own group.
            detached = []
            pixels = 0
            for item in msg["content"]:
                if item["type"] == "image" and detached:
                    pixels += 1
                if item["type"] != "tool_result" or item["tool_use_id"] not in self._pending:
                    continue
                event = self._pending.pop(item["tool_use_id"])
                content = item["content"]
                if isinstance(content, str):
                    text = content
                else:
                    text = '\n'.join(p["text"] for p in content if p["type"] == "text")
                    event["images"] = sum(p["type"] == "image" for p in content)
                event.update(state="returned", output=text[-1800:], truncated=len(text) > 1800)
                if match := re.search(r"^Process exited with code (-?\d+)\s*$", text, re.M):
                    event["exit_code"] = int(match[1])
                # Missing files and invalid patch contexts are recoverable. An
                # explicit error must never consume a sibling's detached image.
                if _FAILED.search(text) or (event['tool'] == 'view_image' and _DENIED.search(text)):
                    event['state'] = 'failed'
                    blocked |= bool(_DENIED.search(text))
                elif event['tool'] == 'view_image' and not event.get('images'):
                    detached.append(event)
            for event in detached:
                if pixels == len(detached):
                    event['images'] = 1
                else:
                    # Without IDs we can't tell which result lost its image.
                    event['state'] = 'failed'
        if blocked:
            raise LaneError("tool_failed", "Codex가 도구 실행에 실패하거나 권한을 거부했습니다. actions를 확인하세요.")
        if self._pending:
            raise LaneError("missing_result", "Codex 실행 결과가 누락되었습니다. 다시 전송하지 않습니다.")

    async def step(self, body):
        if (body.get("model") != self.model or body.get("stream") is not True
                or body.get("previous_response_id") or self.final is not None):
            raise _invalid()
        digest = hashlib.sha256(json.dumps(body["input"], sort_keys=True).encode()).digest()
        if digest in self._seen:
            raise LaneError("replay", "이미 처리한 모델 요청을 다시 전송하지 않습니다.")
        self._seen.add(digest)
        body["tools"] = _tools(body, self.write)
        # Codex can discover host-level skills even with an isolated CODEX_HOME.
        # They are not part of the worker's tools or of the delegated project.
        for item in body["input"]:
            if item.get("role") == "developer" and isinstance(item.get("content"), list):
                item["content"] = [part for part in item["content"]
                                   if not part.get("text", "").lstrip().startswith("<skills_instructions>")]
        request = await asyncio.to_thread(codex_wire.decode, body)
        self._results(request["messages"])
        if self.steps >= 64:
            raise LaneError('step_limit', '한 지시의 모델 호출 한도(64회)에 도달했습니다. 실행 기록을 확인하세요.')
        for tool in request["tools"]:
            if tool["name"] == "exec_command":
                props = tool["input_schema"]["properties"]
                for key in ("shell", "login"):
                    props.pop(key, None)
        self.steps += 1
        plan = await asyncio.to_thread(runner.plan, self.lane, request, self.effort, self.stop)
        if self.stop.is_set():
            raise LaneError("cancelled", "작업을 중단했습니다.")
        if len(plan["calls"]) + len(self.events) > 128:
            raise LaneError("tool_limit", "도구 호출 수가 한도를 넘었습니다.")
        try:
            _guard(self.root, plan["calls"], request["tools"], self.scratch)
        except Exception:
            raise LaneError('invalid_tool', '허용되지 않은 도구 또는 잘못된 인수입니다.') from None
        # A stateless provider can reuse short IDs in later steps or return IDs
        # outside the Responses alphabet. Correlate with Codex-owned IDs instead.
        used = {row.get('call_id') for row in body['input']}
        for call in plan['calls']:
            if call['id'] in used or not re.fullmatch(r'[a-zA-Z0-9_-]{1,128}', call['id']):
                call['id'] = 'call_' + secrets.token_hex(16)
            used.add(call['id'])
        stream = codex_wire.encode(body, plan)
        for call in plan["calls"]:
            args = call["input"]
            event = {"tool": call["name"], "state": "requested", "step": self.steps}
            for key in ("cmd", "workdir", "path"):
                if isinstance(args.get(key), str):
                    event[key] = args[key][:1200]
            self.events.append(event)
            self._pending[call["id"]] = event
        if not plan["calls"]:
            self.final = plan["text"]
        return stream

    async def _read(self, reader):
        conn = h11.Connection(h11.SERVER)
        raw, size = bytearray(), None
        while True:
            event = conn.next_event()
            if event is h11.NEED_DATA:
                data = await reader.read(65536)
                if not data:
                    raise _invalid()
                conn.receive_data(data)
            elif isinstance(event, h11.Request):
                headers = dict(event.headers)
                if (event.method != b'POST' or event.target != b'/v1/responses'
                        or headers.get(b'host') != f'127.0.0.1:{self.port}'.encode()
                        or b'origin' in headers or b'transfer-encoding' in headers
                        or b'content-encoding' in headers
                        or not hmac.compare_digest(headers.get(b'authorization', b''),
                                                   b'Bearer ' + self.token.encode())):
                    raise _invalid()
                size = int(headers[b'content-length'])
                if not 0 < size <= _LIMIT:
                    raise _invalid()
            elif isinstance(event, h11.Data) and size is not None and len(raw) + len(event.data) <= size:
                raw.extend(event.data)
            elif isinstance(event, h11.EndOfMessage) and len(raw) == size:
                return json.loads(raw)
            else:
                raise _invalid()

    async def _serve(self, reader, writer):
        task = asyncio.current_task()
        self._tasks.add(task)
        try:
            try:
                body = await asyncio.wait_for(self._read(reader), 20)
            except Exception:
                body = None
            payload = b''
            if (body and not self._busy and not self.stop.is_set() and not self.error):
                self._busy = True
                try:
                    payload = await self.step(body)
                except LaneError as exc:
                    self.error = exc
                except Exception:
                    self.error = _invalid()
                finally:
                    self._busy = False
            if payload:
                header = b'200 OK\r\nContent-Type: text/event-stream'
            else:
                header = b'400 Bad Request\r\nContent-Type: application/json'
                payload = b'{"error":{"message":"Local worker request stopped."}}'
            writer.write(b'HTTP/1.1 ' + header + b'\r\nConnection: close\r\nContent-Length: '
                         + str(len(payload)).encode() + b'\r\n\r\n' + payload)
            await writer.drain()
        except OSError:
            pass
        finally:
            self._tasks.discard(task)
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()
