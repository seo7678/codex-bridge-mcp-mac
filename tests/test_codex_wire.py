"""Offline Codex Responses serialization, including a replayed second request."""
import base64
from copy import deepcopy
from io import BytesIO
import json
import unittest

from PIL import Image

from bridge_mcp.codex_wire import decode, encode
from bridge_mcp.errors import LaneError


def image(color):
    out = BytesIO()
    Image.new("RGB", (16, 16), color).save(out, format="PNG")
    data = base64.b64encode(out.getvalue()).decode("ascii")
    return ({"type": "input_image", "image_url": "data:image/png;base64," + data, "detail": "original"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}})


def message(role, text):
    return {"type": "message", "role": role, "content": [{"type": "input_text", "text": text}]}


def function(name):
    return {"type": "function", "name": name, "strict": False, "description": name,
            "parameters": {"type": "object", "properties": {}}}


def plan_call(name, args, cid="call_1"):
    return {"id": cid, "name": name, "input": args}


def history_call(cid="call_1", name="view_image", args='{"path":"a.png"}'):
    return {"type": "function_call", "call_id": cid, "name": name, "arguments": args}


def result(cid="call_1", output="ok"):
    return {"type": "function_call_output", "call_id": cid, "output": output}


class CodexWireTests(unittest.TestCase):
    def setUp(self):
        self.patch = {"type": "custom", "name": "apply_patch", "description": "Edit files",
                      "format": {"type": "grammar", "syntax": "lark", "definition": "patch grammar"}}
        self.body = {"model": "local-model", "stream": True, "tool_choice": "auto", "parallel_tool_calls": True,
                     "input": [message("developer", "rules"), message("user", "environment"), message("user", "ask")],
                     "tools": [function("exec_command"), function("write_stdin"), function("view_image"),
                               {"type": "namespace", "name": "goals", "description": "Goal tools",
                                "tools": [function("get_goal")]}, self.patch]}

    def stream(self, calls, text="", body=None):
        raw = encode(self.body if body is None else body, {"text": text, "calls": calls})
        self.assertIsInstance(raw, bytes)
        frames = raw.decode("utf-8").split("\n\n")
        self.assertEqual(frames.pop(), "")
        events = []
        for i, frame in enumerate(frames):
            header, line = frame.split("\n")
            self.assertTrue(line.startswith("data: "))
            event = json.loads(line[6:])
            self.assertEqual(header, "event: " + event["type"])
            self.assertEqual(event["sequence_number"], i)
            events.append(event)
        self.assertEqual((events[0]["type"], events[-1]["type"]), ("response.created", "response.completed"))
        first, last = events[0]["response"], events[-1]["response"]
        self.assertEqual((first["status"], first["output"]), ("in_progress", []))
        self.assertEqual((last["status"], last["id"]), ("completed", first["id"]))
        self.assertEqual(last["output"], [e["item"] for e in events if e["type"] == "response.output_item.done"])
        ids = set()
        for i, item in enumerate(last["output"]):
            group = [e for e in events if e.get("output_index") == i]
            self.assertEqual(group[0]["type"], "response.output_item.added")
            self.assertEqual(group[0]["item"]["status"], "in_progress")
            self.assertEqual(group[0]["item"]["id"], item["id"])
            self.assertNotIn(item["id"], ids)
            ids.add(item["id"])
            self.assertEqual(group[-1]["item"], item)
            self.assertEqual(item["status"], "completed")
            for event in group[1:-1]:
                self.assertEqual(event["item_id"], item["id"])
        return events, last["output"]

    def test_instructions_metadata_and_ordered_user_media(self):
        inline, expected = image("green")
        self.body.update(instructions="base", client_metadata={"private": "secret"}, reasoning={"summary": "auto"})
        self.body["input"].insert(0, {"role": "system", "content": "system"})
        self.body["input"][-1]["content"].append(inline)
        self.body["input"].append({"type": "reasoning", "encrypted_content": "secret", "summary": []})
        before = deepcopy(self.body)
        parsed = decode(json.loads(json.dumps(self.body)))
        self.assertEqual(parsed["system"], "base\n\nsystem\n\nrules")
        self.assertEqual(parsed["messages"], [{"role": "user", "content": [
            {"type": "text", "text": "environment"}, {"type": "text", "text": "ask"}, expected]}])
        self.assertNotIn("secret", json.dumps(parsed))
        self.assertEqual(self.body, before)

    def test_plain_text_final_answer_is_one_sse_item(self):
        body = {"model": "local", "input": "question"}
        self.assertEqual(decode(body)["messages"][0]["content"], [{"type": "text", "text": "question"}])
        text = '답변\r\n\nevent: response.completed\ndata: "quoted"'
        events, (item,) = self.stream([], text, body)
        self.assertEqual([e["type"] for e in events[1:-1]], ["response." + s for s in (
            "output_item.added", "content_part.added", "output_text.delta", "output_text.done",
            "content_part.done", "output_item.done")])
        self.assertEqual((item["role"], item["phase"]), ("assistant", "final_answer"))
        self.assertEqual(events[2]["part"]["text"], "")
        self.assertEqual(events[3]["delta"], text)
        self.assertEqual(events[4]["text"], text)
        self.assertEqual(events[5]["part"], item["content"][0])

    def test_parallel_calls_replay_results_in_call_order_with_images(self):
        inline, expected = image("red")
        calls = [plan_call("exec_command", {"cmd": "example"}),
                 plan_call("view_image", {"path": "그림.png"}, "call_2")]
        events, output = self.stream(calls, "checking")
        self.assertEqual(output[0]["phase"], "commentary")
        for i, call in enumerate(calls, 1):
            added, delta, done, final = [e for e in events if e.get("output_index") == i]
            item = final["item"]
            self.assertEqual(added["item"]["arguments"], "")
            self.assertEqual(delta["type"], "response.function_call_arguments.delta")
            self.assertEqual(done["type"], "response.function_call_arguments.done")
            self.assertEqual(delta["delta"], done["arguments"])
            self.assertEqual(item["arguments"], done["arguments"])
            self.assertEqual(json.loads(item["arguments"]), call["input"])
            self.assertEqual((item["type"], item["call_id"]), ("function_call", call["id"]))
            self.assertNotEqual(item["id"], item["call_id"])
        self.body["input"].extend([*output, {"type": "reasoning", "summary": []},
                                   result("call_2", [{"type": "input_text", "text": "see"}, inline]),
                                   result(output="session 1"), message("user", "continue")])
        _, assistant, user = decode(self.body)["messages"]
        self.assertEqual(assistant["content"][1:], [dict(c, type="tool_use") for c in calls])
        self.assertEqual(user["content"], [
            {"type": "tool_result", "tool_use_id": "call_1", "content": "session 1"},
            {"type": "tool_result", "tool_use_id": "call_2", "content": [{"type": "text", "text": "see"}, expected]},
            {"type": "text", "text": "continue"}])
        _, next_output = self.stream([plan_call("write_stdin", {"session_id": 1, "chars": ""}, "call_3")])
        self.body["input"].extend([*next_output, result("call_3", "")])
        self.assertEqual(decode(self.body)["messages"][-1]["content"][0]["content"], "")
        with self.assertRaises(LaneError):
            self.stream(calls)

    def test_custom_patch_is_raw_in_both_directions(self):
        patch = "*** Begin Patch\n*** Add File: x.txt\n+한글\n*** End Patch\n"
        tool = decode(self.body)["tools"][-1]
        self.assertEqual(tool["input_schema"]["properties"], {"input": {"type": "string"}})
        self.assertIn("patch grammar", tool["description"])
        call = plan_call("apply_patch", {"input": patch})
        events, (item,) = self.stream([call])
        self.assertEqual(item["type"], "custom_tool_call")
        self.assertNotIn("arguments", item)
        self.assertEqual(events[1]["item"]["input"], "")
        self.assertEqual(events[2]["type"], "response.custom_tool_call_input.delta")
        self.assertEqual(events[3]["type"], "response.custom_tool_call_input.done")
        self.assertEqual((events[2]["delta"], events[3]["input"], item["input"]), (patch,) * 3)
        self.body["input"].extend([item, {"type": "custom_tool_call_output", "call_id": call["id"], "output": "applied"}])
        _, assistant, user = decode(self.body)["messages"]
        self.assertEqual(assistant["content"], [dict(call, type="tool_use")])
        self.assertEqual(user["content"][0]["content"], "applied")
        _, (other,) = self.stream([call], body={"tools": [function("apply_patch")]})
        self.assertEqual(other["type"], "function_call")
        self.assertEqual(json.loads(other["arguments"]), call["input"])

    def test_namespaces_long_and_colliding_names_round_trip(self):
        names = ["goals__get_goal", "get_goal", "a.b", "a/b", "z" * 65, "z" * 66]
        self.body["tools"].extend(function(n) for n in names)
        tools = decode(self.body)["tools"]
        aliases = [t["name"] for t in tools]
        self.assertEqual(len(aliases), len(set(aliases)))
        for alias in aliases:
            self.assertRegex(alias, r"^[A-Za-z0-9_-]{1,64}$")
        calls = [plan_call(t["name"], {}, f"call-{i}") for i, t in enumerate([tools[3], *tools[5:]])]
        _, items = self.stream(calls)
        self.assertEqual([i["name"] for i in items], ["get_goal", *names])
        self.assertEqual(items[0]["namespace"], "goals")
        self.assertNotIn("namespace", items[1])
        self.body["input"].extend(items + [result(c["id"]) for c in calls])
        self.assertEqual(decode(self.body)["messages"][1]["content"], [dict(c, type="tool_use") for c in calls])

    def test_bad_image_in_prompt_or_result_never_becomes_text(self):
        inline, _ = image("blue")
        url = inline["image_url"]
        for part in [{"type": "input_image", "image_url": value} for value in (
                "https://example.invalid/secret", "file:///secret", "data:image/png;base64,secret!",
                "data:image/png;base64,YmFk", url.replace("image/png", "image/webp"), url[:-8])] + [
                {"type": "input_image", "file_id": "secret"}, {"type": "input_audio", "audio_url": "secret"}]:
            for items in [[{"role": "user", "content": [inline, part]}], [history_call(), result(output=[part])]]:
                with self.assertRaises(LaneError) as caught:
                    decode({"input": items})
                self.assertNotIn("secret", caught.exception.message)

    def test_history_correlations_and_json_validation(self):
        for items in [[result()], [history_call()], [history_call(), result("other")],
                      [history_call(), result(), result()], [history_call(), history_call(), result()],
                      [history_call(), dict(result(), name="different")],
                      [history_call(), dict(result(), type="custom_tool_call_output")],
                      [history_call("id\n"), result("id\n")]] + [
                [history_call(args=s), result()] for s in ('[]', 'not json', '{"x":0,"x":1}',
                                                          '{"x":NaN}', '{"x":1e999}', '{"x":"\\ud800"}')]:
            with self.assertRaises(LaneError):
                decode({"input": items})

    def test_allowlist_never_inferred_from_history_or_hosted_tool(self):
        self.body["tools"].extend([{"type": "web_search"}, function("request_permissions")])
        self.body["input"].extend([history_call(name="retired"), result()])
        names = [t["name"] for t in decode(self.body)["tools"]]
        for name in ("web_search", "request_permissions", "retired", "get_goal", "unknown-secret"):
            self.assertNotIn(name, names)
            with self.assertRaises(LaneError) as caught:
                self.stream([plan_call(name, {}, "call_2")])
            self.assertNotIn(name, caught.exception.message)
        self.body["tools"].append(function("apply_patch"))
        with self.assertRaises(LaneError):
            decode(self.body)

    def test_no_permission_overrides_or_disallowed_choices(self):
        props = self.body["tools"][0]["parameters"]["properties"]
        props.update(cmd={"type": "string"}, sandbox_permissions={"type": "string"}, prefix_rule={"type": "array"})
        self.assertEqual(set(decode(self.body)["tools"][0]["input_schema"]["properties"]), {"cmd"})
        self.assertIn("prefix_rule", props)
        for override in ({"sandbox_permissions": "require_escalated"}, {"additional_permissions": {}}, {"prefix_rule": []}):
            with self.assertRaises(LaneError):
                self.stream([plan_call("exec_command", dict(override, cmd="example"))])
        call = plan_call("exec_command", {"cmd": "example"})
        for choice in ("none", {"type": "function", "name": "view_image"}):
            with self.assertRaises(LaneError):
                self.stream([call], body=dict(self.body, tool_choice=choice))
        with self.assertRaises(LaneError):
            self.stream([], "no calls", dict(self.body, tool_choice="required"))
        with self.assertRaises(LaneError):
            self.stream([call, dict(call, id="another")], body=dict(self.body, parallel_tool_calls=False))

    def test_invalid_plan_is_rejected_before_any_stream(self):
        call = plan_call("view_image", {"path": "frame.png"})
        for calls in [[], [call, call], [call, dict(call, id="next", name="unlisted")],
                      [dict(call, namespace="goals")], [dict(call, input=[])], [dict(call, input={1: "x"})],
                      [dict(call, input={"x": float("inf")})], [dict(call, input={"x": "\ud800"})],
                      [plan_call("apply_patch", {"input": 3})], [plan_call("apply_patch", {"input": "", "extra": 1})]] + [
                [dict(call, id=bad)] for bad in ("", None, 123, "a b", "a\ndata: secret", "x" * 129)]:
            with self.assertRaises(LaneError) as caught:
                self.stream(calls)
            self.assertEqual(caught.exception.code, "invalid_response")
            self.assertNotIn("secret", caught.exception.message)
