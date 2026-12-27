"""Offline artifact tests. The stdio fixture uses no provider, job store or credentials."""
import base64
import io
import json
import os
from pathlib import Path
import sys
from typing import Literal
import unittest
import zlib

from mcp import types
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters
from mcp.server import MCPServer
from PIL import Image

from bridge_mcp.artifacts import render_result
from bridge_mcp.errors import LaneError


def page(answer, offset=0):
    end = offset + 12000
    return {"job_id": "j" * 32, "state": "done", "provider": "offline", "offset": offset,
            "text": answer[offset:end], "next_offset": end if end < len(answer) else None}


def url(mime, data):
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def raster(fmt="PNG", size=(7, 4), **options):
    output = io.BytesIO()
    Image.new("RGB", size, "blue").save(output, fmt, **options)
    return output.getvalue()


class ArtifactTests(unittest.TestCase):
    def invalid(self, answer, selection="media", info=None):
        with self.assertRaises(LaneError) as failure:
            render_result(page(answer) if info is None else info, answer, selection)
        self.assertEqual(failure.exception.code, "invalid_artifact")
        self.assertEqual(str(failure.exception), "답변에서 지원되는 형식과 크기의 첨부물을 확인할 수 없습니다.")

    def test_text_does_not_extract_or_inspect_media(self):
        answer = "![untrusted](data:image/png;base64,wrong)"
        for info in (page(answer), {"state": "running"}, {"state": "error", "message": "대기"}):
            result = render_result(info, answer, "text")
            self.assertEqual(len(result.content), 1)
            self.assertEqual(json.loads(result.content[0].text), info)
            self.assertIsNone(result.structured_content)
            self.assertFalse(result.is_error)

    def test_type_arguments_and_literal_code_preserve_markdown_and_png(self):
        png = raster()
        for code in ("List<T> and Map<K,V>", "List<String> / Map<K, List<T>>",
                     "literal `<tag>` and ``</tag>``", "```cpp\nList<T> items;\n```",
                     "```html\r\n<tag>예시</tag>\r\n```", "~~~xml\n<sample/>\n~~~"):
            with self.subTest(code=code):
                md = render_result(page(code), code, "markdown").content[1].resource
                self.assertEqual(base64.b64decode(md.blob, validate=True), code.encode("utf-8"))
                answer = f"{code}\n![ok]({url('image/png', png)})"
                result = render_result(page(answer), answer, "media")
                self.assertEqual(json.loads(result.content[0].text)["text"], code + "\n[첨부 1]")
                self.assertEqual(base64.b64decode(result.content[1].data, validate=True), png)

    def test_code_does_not_hide_raw_markup_or_unsafe_data(self):
        png = url("image/png", raster())
        for bad in ("<tag>", "List<script>", "List<T onclick=x>", "word<B>",
                    "`<tag>`<img src=x>", "`<iframe>", "\\`<script>`", "```html\n<div>",
                    "```html\n<p>example</p>\n```\n<script>bad</script>",
                    "~~~\n<sample/>\n~~~~\n<iframe>\n~~~", "`<tag>\x00`",
                    "`<img src='data:text/html;base64,YQ=='>`", "```js\ndata:application/javascript;base64,YQ==\n```"):
            with self.subTest(bad=bad):
                self.invalid(bad, "markdown")
                self.invalid(bad + "\n" + png)
                self.invalid(url("text/markdown", bad.encode("utf-8")))
                plain = render_result(page(bad), bad, "text")
                self.assertEqual(json.loads(plain.content[0].text), page(bad))

    def test_partial_pages_never_expose_even_a_fragment_of_base64(self):
        payload = ("문서" * 6000).encode("utf-8")
        answer = "앞 [../../private.exe](" + url("text/plain", payload) + ") 뒤"
        for offset, expected in ((0, "앞 [첨부 1]"), (12000, "[첨부 1]"), (len(answer) - 100, "[첨부 1] 뒤")):
            for legacy in (False, True):
                info = page(answer, offset)
                if legacy:
                    del info["offset"]
                original = info.copy()
                result = render_result(info, answer, "media")
                self.assertEqual(info, original)
                self.assertEqual(json.loads(result.content[0].text), {**info, "text": expected})
                self.assertEqual(result.structured_content, {**info, "text": expected})
                resource = result.content[1].resource
                self.assertNotIn("private", resource.uri)
                self.assertTrue(resource.uri.endswith("/attachment-1.txt"))
                self.assertEqual(base64.b64decode(resource.blob, validate=True), payload)

    def test_images_are_real_static_images_with_matching_mime(self):
        for fmt, mime in (("JPEG", "image/jpeg"), ("WEBP", "image/webp"), ("PNG", "image/png")):
            data = raster(fmt)
            answer = url(mime, data)
            block = render_result(page(answer), answer, "media").content[1]
            self.assertIsInstance(block, types.ImageContent)
            self.assertEqual(block.mime_type, mime)
            self.assertEqual(base64.b64decode(block.data, validate=True), data)
            self.invalid(url(mime, data[:-1]))
            self.invalid(url(mime, data + b"<script>"))
        self.invalid(url("image/png", raster("JPEG")))
        self.invalid(url("image/png", raster(size=(8193, 1))))
        animated = raster(save_all=True, append_images=[Image.new("RGB", (7, 4), "red")])
        self.invalid(url("image/png", animated))

    def test_png_checksum_and_pixel_decode_are_both_checked(self):
        data = raster()
        start = data.index(b"IDAT")
        end = start + 4 + int.from_bytes(data[start - 4:start], "big")
        corrupt = data[:start + 4] + b"\x00" + data[start + 5:]
        self.invalid(url("image/png", corrupt))
        # Fix the CRC, leaving the IDAT zlib stream itself invalid.
        crc = zlib.crc32(corrupt[start:end]).to_bytes(4, "big")
        self.invalid(url("image/png", corrupt[:end] + crc + corrupt[end + 4:]))

    def test_only_explicit_inline_artifacts_and_canonical_base64(self):
        valid = "[note](data:text/plain;base64,YQ==)"
        for bad in ("![bad](https://example.invalid/private)", "file:///not-a-file", "C:\\private.txt",
                    "<img src='data:text/plain;base64,YQ=='>", "[bad](data:text/plain,abc)",
                    "![bad](data:image/png;base64,YQ==", "data:text/plain;base64,",
                    "data:text/plain;base64,Y Q==", "data:text/plain;base64,YQ===",
                    "data:text/plain;base64,YR==", "data:text/plain;base64,YQ==!",
                    url("image/svg+xml", b"<svg/>"), url("text/html", b"private"),
                    url("application/octet-stream", b"MZ"), url("text/plain", b"\xff"),
                    url("text/plain", b"\x00MZ"), url("text/plain", b"#!/bin/sh"),
                    url("text/markdown", b"<SCRIPT>private</SCRIPT>")):
            with self.subTest(bad=bad):
                self.invalid(bad)
        for bad in ("data:text/plain;base64,bad!", "![bad](data:image/png;base64,YQ==",
                    "[bad](data:text/html;base64,YQ==)"):
            self.invalid(valid + "\n" + bad)
        self.invalid("plain answer", info=page(valid))  # metadata is never the source

    def test_invalid_inputs_and_bounds(self):
        self.invalid("answer", "html")
        self.invalid("answer", "media", {"text": 123})
        self.invalid(b"bytes", "markdown", {"text": "answer"})
        self.invalid("x", "text", {"text": "\ud800"})
        self.invalid("x", "text", {"offset": float("nan")})
        for text in (" ", "a\x00b", "\ud800", "<iframe src='private'>", "x" * 256001):
            self.invalid(text, "markdown")
        self.invalid("data:text/plain;base64," + "YWFh" * 64000)
        self.invalid("\n".join(["data:text/plain;base64,YQ=="] * 9))


def serve_fixture():
    server = MCPServer("artifact-fixture", log_level="WARNING")

    @server.tool()
    async def legacy(answer: str) -> dict:
        return page(answer)

    @server.tool()
    async def bridge_result(answer: str, selection: Literal["text", "markdown", "media"],
                            offset: int = 0) -> types.CallToolResult:
        try:
            return render_result(page(answer, offset), answer, selection)
        except LaneError as exc:
            return types.CallToolResult(is_error=True, content=[types.TextContent(text=exc.message)])

    server.run()


class ClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_json_markdown_multiple_images_files_and_safe_error(self):
        env = {k: os.environ[k] for k in ("TEMP", "TMP", "TMPDIR") if k in os.environ}
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
        target = StdioServerParameters(command=sys.executable, env=env,
                                       args=["-B", "-X", "utf8", str(Path(__file__).resolve()), "--serve"])
        async with Client(target) as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            self.assertIsNone(tools["bridge_result"].output_schema)
            answer = "# 결과\r\n" + "긴 답변\n" * 3000 + "마지막 줄\n"
            legacy = await client.call_tool("legacy", {"answer": answer})
            plain = await client.call_tool("bridge_result", {"answer": answer, "selection": "text"})
            self.assertEqual(plain.content, legacy.content)
            self.assertEqual(plain.structured_content, legacy.structured_content)
            result = await client.call_tool("bridge_result", {"answer": answer, "selection": "markdown",
                                                               "offset": 12000})
            self.assertFalse(result.is_error)
            self.assertEqual(json.loads(result.content[0].text), page(answer, 12000))
            self.assertEqual(result.structured_content, page(answer, 12000))
            self.assertIsInstance(result.content[1], types.EmbeddedResource)
            md = result.content[1].resource
            self.assertEqual(md.mime_type, "text/markdown")
            self.assertTrue(md.uri.startswith("bridge-result://") and md.uri.endswith("/answer.md"))
            self.assertEqual(base64.b64decode(md.blob, validate=True), answer.encode("utf-8"))

            png, jpg, note = raster(), raster("JPEG"), "# 자료\n".encode("utf-8")
            code = "List<T> / Map<K,V> / `<tag>`\n```xml\n<tag>literal</tag>\n```"
            answer = code + "\n" + url("image/png", png)
            result = await client.call_tool("bridge_result", {"answer": answer, "selection": "media"})
            self.assertFalse(result.is_error)
            self.assertEqual(json.loads(result.content[0].text)["text"], code + "\n[첨부 1]")
            self.assertEqual(base64.b64decode(result.content[1].data, validate=True), png)

            mixed = (f"앞 ![a]({url('image/png', png)}) [b]({url('text/markdown', note)})\r\n"
                     f"{url('image/jpeg', jpg)}\r\n끝")
            result = await client.call_tool("bridge_result", {"answer": mixed, "selection": "media"})
            self.assertFalse(result.is_error)
            self.assertEqual([b.type for b in result.content], ["text", "image", "resource", "image"])
            text, image, file, second = result.content
            self.assertEqual(json.loads(text.text), {**page(mixed), "text": "앞 [첨부 1] [첨부 2]\r\n[첨부 3]\r\n끝"})
            self.assertEqual(result.structured_content, json.loads(text.text))
            self.assertEqual((image.mime_type, second.mime_type), ("image/png", "image/jpeg"))
            self.assertEqual(base64.b64decode(image.data, validate=True), png)
            self.assertEqual(base64.b64decode(second.data, validate=True), jpg)
            self.assertEqual(base64.b64decode(file.resource.blob, validate=True), note)
            bad = await client.call_tool("bridge_result", {"answer": mixed + "\ndata:image/png;base64,PRIVATE!",
                                                            "selection": "media"})
            self.assertTrue(bad.is_error)
            self.assertEqual(len(bad.content), 1)
            self.assertNotIn("PRIVATE", bad.content[0].text)
            self.assertIn("첨부물", bad.content[0].text)


if __name__ == "__main__" and sys.argv[1:] == ["--serve"]:
    serve_fixture()
