"""In-memory, all-or-error conversion for the isolated attachment worker."""
import base64
from contextlib import closing, contextmanager
import io
import json
import logging
import math
import re
import threading
import warnings

from .errors import LaneError

_MIB = 1024 * 1024
_MAX_RAW = 32 * _MIB
# 18 MiB becomes 24 MiB of base64, leaving room for escaped text and labels.
_MAX_IMAGES = 18 * _MIB
_MAX_PIXELS = 24_000_000
_MAX_TEXT = 200_000
_MAX_PAGES = 32
_PAGE_EDGE = 1568
_PDF_LOCK = threading.Lock()  # PDFium is not thread-safe.

_GENERIC = {"", "application/octet-stream"}
_BINARY = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
           "webp": "image/webp", "gif": "image/gif", "pdf": "application/pdf"}
_TEXT_EXT = frozenset((
    "txt md markdown rst log csv tsv json jsonl ndjson xml yaml yml toml ini cfg conf html htm css scss "
    "py pyw pyi js jsx mjs cjs ts tsx vue svelte sql java kt kts c cc cpp cxx h hpp m mm cs fs vb "
    "go rs swift sh bash zsh ps1 bat cmd rb php pl lua dart scala r tex diff patch ipynb"
).split())
_TEXT_MIME = {"application/json", "application/jsonl", "application/x-ndjson", "application/xml",
              "application/javascript", "application/typescript", "application/x-python", "application/x-sh",
              "application/yaml", "application/x-yaml", "application/toml", "application/sql", "application/csv"}


def _limit() -> LaneError:
    return LaneError("attachment_limit", "첨부의 크기, 해상도 또는 문서 변환 한도를 초과했습니다.")


def _image_block(data: bytes, mime: str) -> dict:
    return {"type": "image", "source": {"type": "base64", "media_type": mime,
                                         "data": base64.b64encode(data).decode("ascii")}}


def _check_size(width: int, height: int) -> None:
    if min(width, height) <= 0 or max(width, height) > 8000 or width * height > _MAX_PIXELS:
        raise _limit()


def _check_webp(data: bytes) -> None:
    # Pillow constructs libwebp's animation decoder (and canvas) during open().
    if int.from_bytes(data[4:8], "little") + 8 != len(data):
        raise ValueError
    chunk = data[12:16]
    if chunk == b"VP8X":
        _check_size(1 + int.from_bytes(data[24:27], "little"), 1 + int.from_bytes(data[27:30], "little"))
    elif chunk == b"VP8L":
        bits = int.from_bytes(data[21:25], "little")
        _check_size(1 + (bits & 0x3fff), 1 + ((bits >> 14) & 0x3fff))
    elif chunk == b"VP8 ":
        _check_size(int.from_bytes(data[26:28], "little") & 0x3fff, int.from_bytes(data[28:30], "little") & 0x3fff)
    else:
        raise ValueError


def _image(data: bytes, mime: str) -> dict:
    from PIL import Image

    if len(data) > _MAX_IMAGES:
        raise _limit()
    fmt = mime.split("/")[1].upper()
    if fmt == "WEBP":
        _check_webp(data)
    elif not data.endswith({"PNG": b"\x00\x00\x00\x00IEND\xaeB`\x82", "JPEG": b"\xff\xd9", "GIF": b";"}[fmt]):
        raise ValueError
    with warnings.catch_warnings():
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        with Image.open(io.BytesIO(data), formats=[fmt]) as image:
            _check_size(*image.size)
            if image.format != fmt or getattr(image, "is_animated", False):
                raise LaneError("unsupported_file", "움직이거나 여러 장이 들어 있는 이미지는 지원하지 않습니다.")
            image.verify()
        # verify() checks PNG CRCs but is not a substitute for decoding the pixels.
        with Image.open(io.BytesIO(data), formats=[fmt]) as image:
            image.load()
    return _image_block(data, mime)


def _render(page, pdfium) -> bytes:
    width, height = page.get_size()
    if not all(math.isfinite(n) and 0 < n <= 14400 for n in (width, height)):
        raise _limit()
    pixels = 0
    for index, obj in enumerate(page.get_objects(max_depth=16)):
        if index >= 50_000 or (obj.type == pdfium.raw.FPDF_PAGEOBJ_FORM and obj.level >= 15):
            raise _limit()
        if obj.type == pdfium.raw.FPDF_PAGEOBJ_IMAGE:
            w, h = obj.get_px_size()
            _check_size(w, h)
            pixels += w * h
            if pixels > 2 * _MAX_PIXELS:
                raise _limit()
    scale = min(_PAGE_EDGE / max(width, height), 8.0)
    out = io.BytesIO()
    with closing(page.render(scale=scale, draw_annots=True, limit_image_cache=True)) as bitmap:
        with bitmap.to_pil() as image:
            image.save(out, "JPEG", quality=85)
    return out.getvalue()


class _RejectRecovery(logging.Handler):
    # Even strict pypdf logs (including document data) and skips broken XObjects.
    def emit(self, record):
        raise ValueError


@contextmanager
def _strict_pdf():
    with _PDF_LOCK:
        logger = logging.getLogger("pypdf")
        handler = _RejectRecovery(logging.WARNING)
        logger.addHandler(handler)
        try:
            yield
        finally:
            logger.removeHandler(handler)
            handler.close()


def _pdf(data: bytes) -> list[dict]:
    from pypdf import PdfReader, apply_configuration
    import pypdfium2 as pdfium

    if not data.rstrip().endswith(b"%%EOF"):
        raise ValueError
    blocks = []
    chars, images = _MAX_TEXT, _MAX_IMAGES
    with _strict_pdf(), apply_configuration(
        jbig2dec_binary=None, page_tree_maximum_entries=4 * _MAX_PAGES,
        xform_maximum_invocations_per_extraction=256, array_based_stream_maximum_output_length=4 * _MIB,
        zlib_maximum_output_length=4 * _MIB, lzw_maximum_output_length=4 * _MIB,
        run_length_maximum_output_length=4 * _MIB,
    ), PdfReader(io.BytesIO(data), strict=True) as reader:
        if reader.is_encrypted:
            raise LaneError("unsupported_file", "암호화된 PDF는 지원하지 않습니다.")
        with pdfium.PdfDocument(data) as pdf:
            if not pdfium.raw.FPDF_DocumentHasValidCrossReferenceTable(pdf):
                raise ValueError
            if pdf.get_formtype() in (pdfium.raw.FORMTYPE_XFA_FULL, pdfium.raw.FORMTYPE_XFA_FOREGROUND):
                raise LaneError("unsupported_file", "XFA 양식 PDF는 지원하지 않습니다.")
            pdf.init_forms()
            if len(pdf) > _MAX_PAGES:
                raise _limit()
            if not len(pdf) or len(pdf) != len(reader.pages):
                raise ValueError
            for i, source in enumerate(reader.pages):
                content = source.get_contents()
                if content is not None and len(content.get_data()) > 4 * _MIB:
                    raise _limit()
                text = source.extract_text()
                chars -= len(text)
                if chars < 0:
                    raise _limit()
                text.encode("utf-8")  # Reject unpaired surrogates before the worker's JSON pipe.
                blocks.append({"type": "text", "text": f"[page {i + 1}]" + ("\n" + text if text else "")})
                with closing(pdf[i]) as page:
                    jpeg = _render(page, pdfium)
                images -= len(jpeg)
                if images < 0:
                    raise _limit()
                blocks.append(_image_block(jpeg, "image/jpeg"))
    return blocks


def _text(data: bytes, mime: str, ext: str) -> list[dict]:
    if not (mime.startswith("text/") or mime in _TEXT_MIME or
            (mime.startswith("application/") and mime.endswith(("+json", "+xml"))) or
            (mime in _GENERIC and (not ext or ext in _TEXT_EXT))):
        raise LaneError("unsupported_file", "지원하지 않는 첨부 파일 형식입니다.")
    if len(data) > 4 * _MAX_TEXT:
        raise _limit()
    text = data.decode("utf-8")
    if len(text) > _MAX_TEXT:
        raise _limit()
    if not text.strip() or re.search(r"[\x00-\x08\x0b\x0e-\x1f\x7f-\x9f]", text):
        raise ValueError
    if mime in ("application/json", "text/json") or mime.endswith("+json") or ext == "json":
        def reject_constant(_):
            raise ValueError  # JSON forbids NaN and infinities.

        json.loads(text.removeprefix("\ufeff"), parse_int=str, parse_constant=reject_constant)
    return [{"type": "text", "text": text}]


def convert(data: bytes, mime_type: str, name: str) -> list[dict]:
    """Return ordered Anthropic blocks. The name is a type hint, never a path."""
    try:
        if type(data) is not bytes or not data:
            raise ValueError
        if len(data) > _MAX_RAW:
            raise _limit()
        mime = mime_type.partition(";")[0].strip().lower()
        ext = name.rpartition(".")[2].lower() if "." in name else ""
        if ext in {"docx", "pptx", "xlsx", "doc", "ppt", "xls"} or data.startswith((b"PK\x03\x04", b"\xd0\xcf\x11\xe0")):
            raise LaneError("unsupported_file", "오피스 문서와 압축 파일은 지원하지 않습니다.")
        signatures = ((b"%PDF-", "application/pdf"), (b"\x89PNG\r\n\x1a\n", "image/png"),
                      (b"\xff\xd8\xff", "image/jpeg"), ((b"GIF87a", b"GIF89a"), "image/gif"))
        actual = next((kind for prefix, kind in signatures if data.startswith(prefix)), None)
        if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            actual = "image/webp"
        if (ext in _BINARY and _BINARY[ext] != actual) or (mime in _BINARY.values() and mime != actual):
            raise ValueError
        if actual is None:
            return _text(data, mime, ext)
        if (mime not in _GENERIC and mime != actual) or ext in _TEXT_EXT:
            raise ValueError
        return _pdf(data) if actual == "application/pdf" else [_image(data, actual)]
    except LaneError:
        raise
    except Exception:
        raise LaneError("invalid_file", "첨부 파일이 손상되었거나 형식이 일치하지 않습니다.") from None
