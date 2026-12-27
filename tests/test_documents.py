"""Offline fixtures: no user files, URL fetching or provider calls."""
import base64
import io
import unittest
from unittest.mock import patch
import zlib

from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from bridge_mcp import documents
from bridge_mcp.errors import LaneError


def _picture(fmt, **options):
    out = io.BytesIO()
    with Image.new("RGB", (96, 48), "red") as picture:
        picture.paste("blue", (48, 0, 96, 48))
        picture.save(out, fmt, **options)
    return out.getvalue()


def _mixed_pdf(encrypted=False):
    writer = PdfWriter()
    page = writer.add_blank_page(width=300, height=300)
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica")})
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
    stream = DecodedStreamObject()
    stream.set_data(b"BT /F1 24 Tf 10 200 Td (first) Tj ET")
    page.replace_contents(stream)
    writer.add_page(PdfReader(io.BytesIO(_picture("PDF"))).pages[0])
    if encrypted:
        writer.encrypt("")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _jpeg(block):
    raw = base64.b64decode(block["source"]["data"], validate=True)
    return Image.open(io.BytesIO(raw), formats=["JPEG"])


class DocumentTests(unittest.TestCase):
    def reject(self, data, mime="", name="private-marker", code=None):
        with self.assertRaises(LaneError) as caught:
            documents.convert(data, mime, name)
        err = caught.exception
        self.assertRegex(err.message, "[가-힣]")
        self.assertNotIn("private-marker", str(err))
        if code:
            self.assertEqual(err.code, code)

    def test_original_image_bytes_and_canonical_mime(self):
        for fmt, options in (("PNG", {"dpi": (90, 90)}), ("JPEG", {"progressive": True}), ("GIF", {}),
                             ("WEBP", {}), ("WEBP", {"lossless": True}), ("WEBP", {"xmp": b"metadata"})):
            data = _picture(fmt, **options)
            mime = "image/" + fmt.lower()
            for declared in (mime, "", "application/octet-stream"):
                with self.subTest(fmt=fmt, options=options, mime=declared):
                    self.assertEqual(documents.convert(data, declared, "file-0"), [
                        {"type": "image", "source": {"type": "base64", "media_type": mime,
                                                     "data": base64.b64encode(data).decode("ascii")}}])

    def test_animated_images_are_never_flattened(self):
        with Image.new("RGB", (96, 48), "green") as extra:
            for fmt in ("GIF", "WEBP", "PNG"):
                with self.subTest(fmt=fmt):
                    data = _picture(fmt, save_all=True, append_images=[extra], duration=50)
                    self.reject(data, code="unsupported_file")

    def test_corrupt_images_and_bombs(self):
        for fmt in ("GIF", "PNG", "JPEG", "WEBP"):
            self.reject(_picture(fmt)[:-1])
        png = bytearray(_picture("PNG"))
        png[png.index(b"IDAT") + 4] ^= 1
        self.reject(bytes(png))
        png = bytearray(_picture("PNG"))
        png[16:24] = (6000).to_bytes(4, "big") * 2
        png[29:33] = zlib.crc32(png[12:29]).to_bytes(4, "big")
        self.reject(bytes(png), code="attachment_limit")

    def test_visual_only_pdf_has_real_pixels_and_page_marker(self):
        blocks = documents.convert(_picture("PDF"), "application/octet-stream", "scan.pdf")
        self.assertEqual(len(blocks), 2)
        self.assertEqual(blocks[0], {"type": "text", "text": "[page 1]"})
        self.assertEqual(blocks[1]["source"]["media_type"], "image/jpeg")
        with _jpeg(blocks[1]) as page:
            self.assertEqual(page.size, (768, 384))
            self.assertGreater(page.getpixel((190, 190))[0], 220)
            self.assertGreater(page.getpixel((570, 190))[2], 220)
            self.assertLess(page.getpixel((190, 190))[2], 30)

    def test_mixed_pdf_preserves_order_text_and_both_renders(self):
        blocks = documents.convert(_mixed_pdf(), "application/pdf", "private-marker.pdf")
        self.assertEqual([b["type"] for b in blocks], ["text", "image", "text", "image"])
        self.assertEqual([b["text"] for b in blocks[::2]], ["[page 1]\nfirst", "[page 2]"])
        with _jpeg(blocks[1]) as first, _jpeg(blocks[3]) as second:
            self.assertEqual(first.size, (1568, 1568))
            self.assertLess(first.getextrema()[0][0], 40)
            self.assertGreater(second.getpixel((570, 190))[2], 220)

    def test_no_text_only_fallback_or_leaked_renderer_error(self):
        data = _mixed_pdf()
        with patch("pypdfium2.PdfPage.render", side_effect=RuntimeError("private-marker")):
            self.reject(data, "application/pdf")
        with patch.dict("sys.modules", {"pypdfium2": None}):
            self.reject(data)
        self.reject(data[:-8])
        self.reject(b"%PDF-1.7\nprivate-marker\n%%EOF")
        self.reject(_mixed_pdf(encrypted=True), code="unsupported_file")

    def test_missing_xobject_is_not_logged_or_silently_skipped(self):
        writer = PdfWriter()
        page = writer.add_blank_page(width=96, height=48)
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/XObject"): DictionaryObject()})
        stream = DecodedStreamObject()
        stream.set_data(b"/private-marker Do")
        page.replace_contents(stream)
        out = io.BytesIO()
        writer.write(out)
        with self.assertNoLogs(level="WARNING"):
            self.reject(out.getvalue(), code="invalid_file")

    def test_no_partial_results_at_any_budget(self):
        data = _mixed_pdf()
        first = documents.convert(data, "", "file-0")[1]
        size = len(base64.b64decode(first["source"]["data"]))
        for setting, cap in (("_MAX_TEXT", 4), ("_MAX_PAGES", 1), ("_MAX_IMAGES", size), ("_MAX_RAW", len(data) - 1)):
            with self.subTest(setting=setting), patch.object(documents, setting, cap):
                self.reject(data, code="attachment_limit")
        with patch.object(documents, "_MAX_TEXT", 2):
            self.reject(b"abc", "text/plain", code="attachment_limit")

    def test_text_is_not_reformatted(self):
        for mime, name, text in (("text/plain; charset=utf-8", "file", "  한글\r\n"),
                                 ("application/octet-stream", "table.CSV", 'x,"a,b"\n'),
                                 ("", "main.py", "print('☃')\n"), ("text/x-rust", "main.rs", "fn main() {}"),
                                 ("application/json", "data.json", '\ufeff{ "x": [1, 2] }\n')):
            with self.subTest(mime=mime):
                self.assertEqual(documents.convert(text.encode(), mime, name), [{"type": "text", "text": text}])

    def test_reject_types_and_mime_disagreement(self):
        for data, mime, name in ((b"", "text/plain", "file"), (b"\xff", "text/plain", "file.txt"),
                                 (b"x\0x", "", "file.txt"), (b"{", "application/json", "data.json"),
                                 (b'{"x": Infinity}', "", "data.json"), (b"NaN", "application/json", "file"),
                                 (b"private-marker", "image/png", "x.png"), (b"plain", "", "x.pdf"),
                                 (_picture("PNG"), "image/jpeg", "x.jpg"), (_picture("JPEG"), "", "x.gif"),
                                 (_picture("PDF"), "text/plain", "x.txt"), (b"plain", "image/bmp", "x.bmp"),
                                 (b"plain", "application/zip", "x.zip"), (b"PK\x03\x04", "", "file")):
            with self.subTest(mime=mime, name=name):
                self.reject(data, mime, name)
        for suffix in ("docx", "pptx", "xlsx"):
            self.reject(b"private-marker", "application/octet-stream", "file." + suffix, "unsupported_file")


if __name__ == "__main__":
    unittest.main()
