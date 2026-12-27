"""Capture actual CLI stdin/files and serialized Go HTTP bodies, without a provider."""
import base64
from copy import deepcopy
import io
import json
import os
from subprocess import Popen
import sys
from unittest.mock import patch

import httpx
from PIL import Image

from bridge_mcp import deepseek
from bridge_mcp.errors import LaneError

if __package__:
    from .test_deepseek import BackendTestCase, choice, sse
else:
    from test_deepseek import BackendTestCase, choice, sse


# Only substitute the executable. A real child must receive the files while the
# isolated turn directory exists, before _run removes it. Return the capture as
# the CLI's text event, so the normal completion and cost checks also run.
_CAPTURE = """
import base64, json, sys
from pathlib import Path
files = []
for i, arg in enumerate(sys.argv):
    if arg == '--file':
        path = Path(sys.argv[i + 1])
        assert path.resolve().parent == Path.cwd().resolve()
        files.append([path.name, base64.b64encode(path.read_bytes()).decode('ascii')])
text = json.dumps([json.load(sys.stdin), files])
print(json.dumps({'type': 'text', 'part': {'text': text}}))
print(json.dumps({'type': 'step_finish', 'part': {'reason': 'stop', 'cost': 0}}))
"""


def image(fmt="png", color="red", size=(20, 12)):
    data = io.BytesIO()
    Image.new("RGB", size, color).save(data, format=fmt.upper())
    return {"type": "image", "source": {"type": "base64", "media_type": "image/" + fmt,
                                         "data": base64.b64encode(data.getvalue()).decode("ascii")}}


def text(value):
    return {"type": "text", "text": value}


def inline(block):
    source = block["source"]
    return {"type": "image_url", "image_url": {"url": f"data:{source['media_type']};base64,{source['data']}"}}


class DeepSeekMediaTests(BackendTestCase):
    def capture(self, prompt):
        original = deepcopy(prompt)

        def launch(args, **kwargs):
            return Popen([sys.executable, "-B", "-X", "utf8", "-I", "-c", _CAPTURE, *args[1:]], **kwargs)

        self.spawn.side_effect = launch
        cli, files = json.loads(deepseek.generate("opencode_free", prompt, "low"))
        self.spawn.assert_called_once()
        args = self.spawn.call_args.args[0]
        self.assertIn("--pure", args)
        self.assertEqual(args[args.index("--variant") + 1], "low")
        self.assertEqual(cli["tools"], [])
        self.assertFalse(self.spawn.call_args.kwargs["cwd"].exists())
        self.assertEqual(prompt, original)

        received = []

        def respond(request):
            received.append(json.loads(request.content))
            return httpx.Response(200, content=sse(choice("정답", "stop")))

        with httpx.Client(transport=httpx.MockTransport(respond), trust_env=False) as client, \
                patch.object(self.oc, "client", client):
            self.assertEqual(deepseek.generate("opendesign_go", prompt, "low"), "정답")
        go, = received
        self.assertEqual(go["reasoning_effort"], "low")
        self.assertNotIn("tools", go)
        self.assertEqual(prompt, original)
        return cli["messages"], files, go["messages"]

    def test_original_bytes_on_both_wires_and_unambiguous_order(self):
        images = [image(), image(color="blue"), image("jpeg"), image("gif"), image("webp")]
        label, between = text("[Attachment: image-0.png]"), text("\n다음 그림")
        cli, files, go = self.capture([label, images[0], between, *images[1:]])
        self.assertEqual([data for _, data in files], [block["source"]["data"] for block in images])
        self.assertEqual([name for name, _ in files],
                         ["image-0.png", "image-1.png", "image-2.jpeg", "image-3.gif", "image-4.webp"])
        refs = [{"type": "image", "attachment": name} for name, _ in files]
        self.assertEqual(cli, [{"role": "user", "content": [label, refs[0], between, *refs[1:]]}])
        self.assertEqual(go, [{"role": "user", "content": [label, inline(images[0]), between,
                                                         *map(inline, images[1:])]}])

    def test_text_only_blocks_and_followup_need_no_files(self):
        blocks = [text("앞"), text("\n"), text("뒤")]
        messages = [{"role": "user", "content": blocks}, {"role": "assistant", "content": "답변"},
                    {"role": "user", "content": [text("다음")]}]
        cli, files, go = self.capture({"messages": messages})
        self.assertEqual(files, [])
        self.assertEqual(cli, [*messages[:2], {"role": "user", "content": "다음"}])
        self.assertEqual(cli, go)

    def test_followup_carries_every_prior_image_and_turn(self):
        first, second = image(), image(color="green")
        history = [{"role": "user", "content": [first]},
                   {"role": "assistant", "content": "첫 답변"},
                   {"role": "user", "content": [text("비교"), second, first]},
                   {"role": "assistant", "content": "두 번째 답변"},
                   {"role": "user", "content": "처음 그림은?"}]
        cli, files, go = self.capture({"messages": history})
        self.assertEqual([data for _, data in files], [b["source"]["data"] for b in (first, second, first)])
        self.assertEqual(len({name for name, _ in files}), 3)
        refs = [{"type": "image", "attachment": name} for name, _ in files]
        for wire, parts in [(cli, refs), (go, [inline(first), inline(second), inline(first)])]:
            self.assertEqual(wire, [{"role": "user", "content": [parts[0]]}, history[1],
                                    {"role": "user", "content": [text("비교"), *parts[1:]]}, *history[3:]])

    def test_invalid_inputs_fail_closed_before_either_submission(self):
        good = image()
        src = good["source"]
        malformed = [None, {}, {"type": "url", "url": "https://private.invalid/x.png"},
                     dict(src, type="file"), dict(src, url="file:///private"), dict(src, path="private.png"),
                     dict(src, media_type="image/jpeg"), dict(src, media_type="image/svg+xml"),
                     dict(src, data=123), dict(src, data=""), dict(src, data="bm90IGFuIGltYWdl"),
                     dict(src, data=src["data"] + "!private"), dict(src, data=src["data"][:-8]),
                     image(size=(1, 1))["source"]]
        user = {"role": "user", "content": "질문"}
        answer = {"role": "assistant", "content": "답변"}
        invalid = [None, [], [text("")], [text(" ")], [text("\ud800")], [text(42)], [good, None],
                   [inline(good)], [dict(good, path="private")], [good, {"type": "tool_use"}],
                   {"messages": []}, {"messages": [user], "tools": []}, {"messages": [answer]},
                   {"messages": [user, answer]}, {"messages": [user, user, user]},
                   {"messages": [user, dict(answer, content=[good]), user]},
                   {"messages": [dict(user, content=[text("ok"), {}]), answer, user]}]
        invalid.extend([good, {"type": "image", "source": source}] for source in malformed)
        with patch.object(self.cli, "_run") as run, patch.object(self.design, "events") as events:
            for index, prompt in enumerate(invalid):
                for lane in ("opencode_free", "opendesign_go"):
                    with self.subTest(case=index, lane=lane), self.assertRaises(LaneError) as caught:
                        deepseek.generate(lane, prompt)
                    self.assertEqual(caught.exception.code, "invalid_prompt")
                    self.assertEqual(str(caught.exception), "질문 또는 이미지 형식이 올바르지 않습니다.")
            run.assert_not_called()
            events.assert_not_called()
        self.spawn.assert_not_called()
        self.http.assert_not_called()

    def test_media_preserves_cost_action_and_paid_opt_in_guards(self):
        blocks = [image()]
        for cost, extra in [(1, ()), (0, [{"type": "tool_use", "part": {}}])]:
            self.fake_cli(cost, extra)
            with self.assertRaises(LaneError):
                deepseek.generate("opencode_free", blocks)
        self.assertEqual(self.spawn.call_count, 2)
        with patch.dict(os.environ, {"BRIDGE_MCP_ALLOW_OPENDESIGN_GO": "0"}), self.assertRaises(LaneError):
            deepseek.generate("opendesign_go", blocks)
        self.http.assert_not_called()
