"""One model turn, over real Free CLI and Go HTTP serializers, offline."""
from copy import deepcopy
import json
import os
from subprocess import Popen
import sys
from unittest.mock import patch

import httpx

from bridge_mcp import deepseek
from bridge_mcp.errors import LaneError

if __package__:
    from .test_deepseek import BackendTestCase, choice, sse
    from .test_deepseek_media import image, inline, text
else:
    from test_deepseek import BackendTestCase, choice, sse
    from test_deepseek_media import image, inline, text


# Replace only the executable. Read --file bytes before _run removes the turn
# directory. Echo the capture as the plan's text, not as an extra CLI event.
_CAPTURE = r"""
import base64, json, os, sys
from pathlib import Path
assert not any(k in os.environ for k in ('BRIDGE_MCP_OPENDESIGN_KEY', 'OPENCODE_API_KEY'))
assert Path(os.environ['HOME']).resolve() == Path.cwd().resolve()
files = []
for i, arg in enumerate(sys.argv):
    if arg == '--file':
        file = Path(sys.argv[i + 1])
        assert file.resolve().parent == Path.cwd().resolve()
        files.append([file.name, base64.b64encode(file.read_bytes()).decode('ascii')])
lines = sys.stdin.read().split('\n')
payload = json.loads(lines[1] if len(lines) == 3 else lines[0])
answer = json.dumps([payload, files])
if payload['tools']:
    assert 'payload.tools' in lines[-1]
    answer = json.dumps({'text': answer, 'calls': json.loads(sys.argv[1])})
print(json.dumps({'type': 'step_start'}))
print(json.dumps({'type': 'text', 'part': {'text': answer}}))
print(json.dumps({'type': 'step_finish', 'part': {'reason': 'stop', 'cost': 0}}))
"""


def request(*messages):
    return {"system": "작업 규칙\n두 번째 줄", "messages": list(messages) or [{"role": "user", "content": "질문"}],
            "tools": [{"name": "Read", "description": "Read a file", "input_schema": {
                "type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}},
                {"name": "Test", "description": "Run tests", "input_schema": {"type": "object"}}]}


def tool_frame(*calls, reason=None):
    return {"choices": [{"delta": {"tool_calls": list(calls)}, "finish_reason": reason}]}


def call(index, name, args, ident):
    return {"index": index, "id": ident, "type": "function", "function": {"name": name, "arguments": args}}


class DeepSeekPlanTests(BackendTestCase):
    def capture(self, body, actions, frames):
        original = deepcopy(body)

        def launch(args, **kwargs):
            return Popen([sys.executable, "-B", "-X", "utf8", "-I", "-c", _CAPTURE,
                          json.dumps(actions), *args[1:]], **kwargs)

        self.spawn.side_effect = launch
        free = deepseek.plan("opencode_free", body, " LoW ")
        self.spawn.assert_called_once()
        self.http.assert_not_called()
        argv = self.spawn.call_args.args[0]
        self.assertIn("--pure", argv)
        self.assertEqual(argv[argv.index("--model") + 1], "opencode/deepseek-v4.1-flash-free")
        self.assertEqual(argv[argv.index("--variant") + 1], "low")
        self.assertNotIn(body["system"], argv)
        options = self.spawn.call_args.kwargs
        self.assertFalse(options["cwd"].exists())
        self.assertNotIn("allow", json.loads(options["env"]["OPENCODE_CONFIG_CONTENT"])["permission"].values())
        self.assertEqual(body, original)
        self.assertEqual(set(free), {"text", "calls"})
        cli, files = json.loads(free["text"])
        self.assertEqual(len(free["calls"]), len(actions))
        for actual, expected in zip(free["calls"], actions):
            self.assertIsInstance(actual["id"], str)
            self.assertTrue(actual["id"].strip())
            self.assertEqual(actual, dict(expected, id=actual["id"]))
        self.assertEqual(len({c["id"] for c in free["calls"]}), len(actions))

        received = []

        def respond(req):
            self.assertEqual((req.method, str(req.url)), ("POST", "https://amr-link.open-design.ai/v1/chat/completions"))
            self.assertEqual(req.headers["Authorization"], "Bearer test-secret")
            received.append(json.loads(req.content))
            return httpx.Response(200, content=sse(*frames))

        with httpx.Client(transport=httpx.MockTransport(respond), trust_env=False) as client, \
                patch.object(self.oc, "client", client):
            answer = deepseek.plan("opendesign_go", body, "low")
        go, = received
        self.spawn.assert_called_once()
        self.assertEqual(body, original)
        self.assertEqual(go["model"], "deepseek-v4.1-flash-1214")
        tools = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                 "parameters": t["input_schema"]}} for t in body["tools"]]
        for wire in (cli, go):
            self.assertEqual(wire["reasoning_effort"], "low")
            self.assertEqual(wire.get("tools", []), tools)
        return cli["messages"], files, go["messages"], answer

    def test_cli_child_and_go_http_preserve_history_images_and_parallel_calls(self):
        first, capture, other = image(), image("jpeg"), image(color="green")
        body = request(
            {"role": "user", "content": [text("화면"), first]},
            {"role": "assistant", "content": "첫 답변"},
            {"role": "user", "content": "변경점?"},
            {"role": "assistant", "content": [text("확인"), text(" 중"),
             {"type": "tool_use", "id": "a", "name": "Screenshot", "input": {"page": 2}},
             {"type": "tool_use", "id": "b", "name": "Read", "input": {"path": "파일"}}]},
            {"role": "user", "content": [
             {"type": "tool_result", "tool_use_id": "b", "content": "줄 1\n줄 2"},
             {"type": "tool_result", "tool_use_id": "a", "content": [text("앞"), capture, text("뒤"), other]},
             text("다시 확인")]})
        actions = [{"name": "Read", "input": {"path": "가.py"}}, {"name": "Test", "input": {}}]
        cli, files, go, answer = self.capture(body, actions, [
            {"choices": [{"delta": {"reasoning_content": "not part of the plan"}}]}, choice("다음"),
            tool_frame(call(0, "Re", '{"path":', "x"), call(1, "Test", "{}", "y")),
            tool_frame({"index": 0, "function": {"name": "ad", "arguments": '"가.py"}'}}),
            choice(" 단계", "stop"), {"choices": [], "usage": {"completion_tokens": 8}}])
        self.assertEqual(answer, {"text": "다음 단계", "calls": [dict(actions[0], id="x"), dict(actions[1], id="y")]})
        self.assertEqual([data for _, data in files], [b["source"]["data"] for b in (first, capture, other)])
        refs = [{"type": "image", "attachment": name} for name, _ in files]
        for wire, parts in [(cli, refs), (go, list(map(inline, (first, capture, other))))]:
            self.assertEqual(wire[:4], [{"role": "system", "content": body["system"]},
                                       {"role": "user", "content": [text("화면"), parts[0]]}, *body["messages"][1:3]])
            self.assertEqual((wire[4]["role"], wire[4]["content"]), ("assistant", "확인 중"))
            self.assertEqual([(c["id"], c["function"]["name"], json.loads(c["function"]["arguments"]))
                              for c in wire[4]["tool_calls"]], [("a", "Screenshot", {"page": 2}), ("b", "Read", {"path": "파일"})])
            self.assertEqual(wire[5:], [{"role": "tool", "tool_call_id": "a", "content": "앞\n[image]\n뒤\n[image]"},
                                       {"role": "tool", "tool_call_id": "b", "content": "줄 1\n줄 2"},
                                       {"role": "user", "content": [*parts[1:], text("다시 확인")]}])

    def test_partial_history_image_only_result_and_empty_tool_list(self):
        picture = image()
        body = request({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "old", "content": [picture]}]},
                       {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "empty", "content": ""}]},
                       {"role": "assistant", "content": [text("이전 답")]}, {"role": "user", "content": "다음"})
        body.update(system="", tools=[])
        cli, files, go, answer = self.capture(body, [], [choice("끝", "stop")])
        self.assertEqual(answer, {"text": "끝", "calls": []})
        self.assertEqual(files, [["image-0.png", picture["source"]["data"]]])
        for wire, part in ((cli, {"type": "image", "attachment": "image-0.png"}), (go, inline(picture))):
            self.assertEqual(wire, [{"role": "tool", "tool_call_id": "old", "content": "[image]"},
                                    {"role": "user", "content": [part]},
                                    {"role": "tool", "tool_call_id": "empty", "content": ""},
                                    {"role": "assistant", "content": "이전 답"}, {"role": "user", "content": "다음"}])

    def cli_reply(self, answer, cost=0, extra=()):
        rows = [{"type": "step_start"}, {"type": "text", "part": {"text": json.dumps(answer)}}, *extra,
                {"type": "step_finish", "part": {"reason": "stop", "cost": cost}}]
        self.spawn.return_value = self.cli_process(b"\n".join(json.dumps(r).encode() for r in rows))
        self.spawn.side_effect = None  # planner stdin includes instructions around the JSON

    def test_calls_without_text_and_text_without_calls(self):
        action = {"name": "Test", "input": {}}
        self.cli_reply({"text": "", "calls": [action]})
        self.go_response(sse(tool_frame(call(0, "Test", "{}", "id"), reason="stop")))
        for lane in ("opencode_free", "opendesign_go"):
            answer = deepseek.plan(lane, request())
            self.assertEqual(answer, {"text": "", "calls": [dict(action, id=answer["calls"][0]["id"])]})
        final = {"text": "결과", "calls": []}
        self.cli_reply(final)
        self.go_response(sse(choice("결과", "stop")))
        for lane in ("opencode_free", "opendesign_go"):
            self.assertEqual(deepseek.plan(lane, request()), final)
        self.assertEqual((self.spawn.call_count, self.http.call_count), (2, 2))

    def test_free_rejects_unlisted_invalid_local_and_paid_actions_without_replay(self):
        valid = {"name": "Test", "input": {}}
        cases = [({"text": " ", "calls": []}, 0, []),
                 ({"text": "partial", "calls": [valid, dict(valid, name="test")]}, 0, []),
                 ({"calls": [dict(valid, input=[])]}, 0, []),
                 ({"calls": [valid]}, 1, []),
                 ({"calls": [valid]}, 0, [{"type": "tool_use", "part": {"tool": "read"}}])]
        for answer, cost, extra in cases:
            self.cli_reply(answer, cost, extra)
            with self.assertRaises(LaneError):
                deepseek.plan("opencode_free", request())
        self.assertEqual(self.spawn.call_count, len(cases))
        self.http.assert_not_called()

    def test_large_rotated_jpeg_tool_result_keeps_bytes(self):
        import base64
        import io
        from PIL import Image
        data = io.BytesIO()
        exif = Image.Exif()
        exif[274] = 6
        Image.effect_noise((1200, 840), 75).convert('RGB').save(data, 'JPEG', quality=92, exif=exif)
        self.assertGreater(data.tell(), 192000)
        src = {'type': 'base64', 'media_type': 'image/jpeg', 'data': base64.b64encode(data.getvalue()).decode()}
        body = request({'role': 'user', 'content': [{'type': 'tool_result', 'tool_use_id': 'c',
                        'content': [{'type': 'image', 'source': src}]}]})
        self.assertEqual(deepseek._plan_names(body), {'Read', 'Test'})
        self.assertEqual(base64.b64decode(src['data']), data.getvalue())

    def test_go_explicit_terminal_tool_calls_requires_a_complete_plan(self):
        action = call(0, "Test", "{}", "id")
        self.go_response(sse(tool_frame(action, reason="tool_calls")))
        self.assertEqual(deepseek.plan("opendesign_go", request())["calls"],
                         [{"name": "Test", "input": {}, "id": "id"}])
        for frame in (tool_frame(reason="tool_calls"),
                      tool_frame(call(0, "Test", "{", "id"), reason="tool_calls")):
            self.go_response(sse(frame))
            with self.assertRaises(LaneError):
                deepseek.plan("opendesign_go", request())
        self.assertEqual(self.http.call_count, 3)

    def test_go_rejects_bad_batches_truncation_and_empty_completion_without_replay(self):
        valid = call(0, "Test", "{}", "a")
        cases = [choice(" ", "stop"), tool_frame(valid), tool_frame(valid, reason="length"),
                 tool_frame(valid, call(1, "Other", "{}", "b"), reason="stop"),
                 tool_frame(valid, call(1, "Read", "{}", "a"), reason="stop"),
                 tool_frame(call(0, "Test", "[]", "a"), reason="stop")]
        for frame in cases:
            self.go_response(sse(frame))
            with self.assertRaises(LaneError):
                deepseek.plan("opendesign_go", request())
        self.go_response(b"test-secret", status=429)
        with self.assertRaises(LaneError) as caught:
            deepseek.plan("opendesign_go", request())
        self.assertEqual(caught.exception.code, "rate_limited")
        self.assertNotIn("test-secret", str(caught.exception))
        self.assertEqual(self.http.call_count, len(cases) + 1)
        self.spawn.assert_not_called()

    def test_input_and_lane_guards_run_before_submission(self):
        remote = {"type": "image", "source": {"type": "url", "url": "https://example.invalid/file.png"}}
        invalid = [None, dict(request(), tools=[{}]), dict(request(), messages=[]),
                   request({"role": "assistant", "content": [image()]}),
                   request({"role": "assistant", "content": [{"type": "tool_use", "id": "a", "name": "Test", "input": []}]}),
                   request({"role": "user", "content": [text("keep"), {"type": "unknown"}]}),
                   request({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": [remote]}]})]
        for lane in ("opencode_free", "opendesign_go"):
            for body in invalid:
                with self.assertRaises(LaneError) as caught:
                    deepseek.plan(lane, body)
                self.assertEqual(caught.exception.code, "invalid_prompt")
            with self.assertRaises(LaneError):
                deepseek.plan(lane, request(), "ultra")
        for env in ({"BRIDGE_MCP_ALLOW_OPENDESIGN_GO": "0"}, {"BRIDGE_MCP_OPENDESIGN_KEY": ""}):
            with patch.dict(os.environ, env), self.assertRaises(LaneError):
                deepseek.plan("opendesign_go", request())
        with patch.object(self.design, "BASE_URL", "https://example.invalid"), self.assertRaises(LaneError):
            deepseek.plan("opendesign_go", request())
        with patch.object(deepseek, "_managed_opencode_config", return_value=True), self.assertRaises(LaneError):
            deepseek.plan("opencode_free", request())
        with patch.object(self.cli, "MODEL", "other"), self.assertRaises(LaneError):
            deepseek.plan("opencode_free", request())
        self.http.assert_not_called()
        self.spawn.assert_not_called()
