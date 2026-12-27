"""Render a stored answer only. Resource URIs are identifiers, never read targets."""
import base64
import hashlib
import io
import json
import re

from mcp import types
from PIL import Image

from .errors import LaneError

# Same character ceiling as the worker. It also bounds *all* base64 together
# to less than 192,000 decoded bytes, before opening any image decoder.
_MAX_CHARS = 256_000
_MAX_ITEMS = 8
_MAX_PIXELS = 4096 * 4096
_IMAGES = {"image/png": "PNG", "image/jpeg": "JPEG", "image/webp": "WEBP"}
_FILES = {"text/plain": "txt", "text/markdown": "md"}
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_DATA_MIME = re.compile(r"\bdata:([\w.+-]+/[\w.+-]+)", re.IGNORECASE)
_RAW_HTML = re.compile(r"<(?:[!?/]|[A-Za-z][\w-]*(?=[\s/>]))")
# Only complete, unambiguous code delimiters suppress the HTML check. Never
# skip past a possible closing fence to find a more convenient match later.
_FENCED_CODE = re.compile(
    r"^ {0,3}(```|~~~)(?:[ \t]*[\w.+#-]+)?[ \t]*\n"
    r"(?:(?! {0,3}\1)[^\n]*\n)* {0,3}\1[ \t]*$", re.MULTILINE,
)
_INLINE_CODE = re.compile(r"(?<![\\`])(`{1,2})(?!`)[^`\r\n]+\1(?!`)")
# Type arguments attached to an identifier. Keep single-letter HTML tags
# such as <A> and <B> subject to the normal raw-markup check.
_TYPE_ARGS = re.compile(
    r"(?<=\w)<(?![ABIPQSU]>)(?:[A-Z]|String|Integer|int|float|bool|string)(?:[ \t]*,[ \t]*\w+)*>",
)
# Markdown link/image or a data URL alone on a line. The final alternative
# catches stray/malformed URLs so a partially valid set never silently wins.
_INLINE = re.compile(
    r"!?\[[^\[\]\r\n]{0,256}\]\((data:[^()\s]*)\)"
    r"|^(data:\S+)(?=\r?$)"
    r"|(?i:\bdata:(?=\S))", re.MULTILINE,
)


def _invalid() -> LaneError:
    return LaneError("invalid_artifact", "답변에서 지원되는 형식과 크기의 첨부물을 확인할 수 없습니다.")


def _check_text(text: str) -> None:
    if not text.strip() or _CONTROL.search(text) or text.lstrip("\ufeff \t\r\n").startswith("#!"):
        raise _invalid()
    # Code formatting never exempts a data URL from the media allowlist.
    if any(m[1] not in _IMAGES and m[1] not in _FILES for m in _DATA_MIME.finditer(text)):
        raise _invalid()
    if "<" in text:
        # Mask only for validation; preserve the original answer and offsets.
        prose = _FENCED_CODE.sub(" ", text.replace("\r\n", "\n").replace("\r", "\n"))
        prose = _INLINE_CODE.sub(" ", prose)
        if _RAW_HTML.search(_TYPE_ARGS.sub(" ", prose)):
            raise _invalid()


def _file(data: bytes, mime: str, name: str) -> types.EmbeddedResource:
    # Don't use provider labels, filenames, paths or URLs even for display.
    uri = f"bridge-result://generated/{hashlib.sha256(data).hexdigest()}/{name}.{_FILES[mime]}"
    return types.EmbeddedResource(resource=types.BlobResourceContents(
        uri=uri, mime_type=mime, blob=base64.b64encode(data).decode("ascii")))


def _check_image(data: bytes, fmt: str) -> None:
    # Pillow may tolerate a missing PNG IEND checksum or bytes after the image.
    if ((fmt == "PNG" and not data.endswith(b"\x00\x00\x00\x00IEND\xaeB`\x82"))
            or (fmt == "JPEG" and not data.endswith(b"\xff\xd9"))
            or (fmt == "WEBP" and int.from_bytes(data[4:8], "little") + 8 != len(data))):
        raise _invalid()
    try:
        if fmt == "WEBP":
            from .documents import _check_webp
            _check_webp(data)  # libwebp may allocate the canvas during Image.open.
        with Image.open(io.BytesIO(data), formats=[fmt]) as image:
            if (image.format != fmt or getattr(image, "n_frames", 1) != 1
                    or max(image.size) > 8192 or image.width * image.height > _MAX_PIXELS):
                raise _invalid()
            image.verify()
        # verify() checks container integrity but doesn't decode the pixels.
        with Image.open(io.BytesIO(data), formats=[fmt]) as image:
            image.load()
    except Exception:
        # Decoder exceptions can contain arbitrary private bytes from the image.
        raise _invalid() from None


def _decode(url: str, index: int) -> types.ImageContent | types.EmbeddedResource:
    mime, _, encoded = url.removeprefix("data:").partition(";base64,")
    if not encoded or (mime not in _IMAGES and mime not in _FILES):
        raise _invalid()
    data = base64.b64decode(encoded, validate=True)
    if base64.b64encode(data).decode("ascii") != encoded:
        raise _invalid()  # non-canonical padding or non-zero unused bits
    if mime in _IMAGES:
        _check_image(data, _IMAGES[mime])
        return types.ImageContent(data=encoded, mime_type=mime)
    _check_text(data.decode("utf-8"))
    return _file(data, mime, f"attachment-{index}")


def _media(info: dict, answer: str) -> tuple[dict, list[types.ContentBlock]]:
    page = info["text"]
    # Older Jobs.result pages carry only next_offset. Slice against the original
    # answer, not a regex over the page: either edge can cut through base64.
    start = info.get("offset", (info.get("next_offset") or len(answer)) - len(page))
    if start < 0 or not answer.startswith(page, start):
        start = answer.index(page)
    end = start + len(page)
    cursor = start
    parts = []
    blocks = []
    for i, match in enumerate(_INLINE.finditer(answer), 1):
        url = match[1] or match[2]
        if not url or i > _MAX_ITEMS:
            raise _invalid()
        blocks.append(_decode(url, i))
        if match.start() < end and match.end() > start:
            parts.extend((answer[cursor:match.start()], f"[첨부 {i}]"))
            cursor = match.end()
    if not blocks:
        raise _invalid()
    parts.append(answer[cursor:end])
    return {**info, "text": "".join(parts)}, blocks


def render_result(info: dict, answer: str, selection: str) -> types.CallToolResult:
    """Keep the Jobs.result JSON page alongside opt-in, full-answer artifacts."""
    if not isinstance(info, dict) or not isinstance(answer, str) or selection not in ("text", "markdown", "media"):
        raise _invalid()
    blocks = []
    try:
        if selection != "text":
            if len(answer) > _MAX_CHARS or not isinstance(info.get("text"), str):
                raise _invalid()
            _check_text(answer)
            data = answer.encode("utf-8")
            if selection == "markdown":
                blocks.append(_file(data, "text/markdown", "answer"))
            else:
                info, blocks = _media(info, answer)
        text = json.dumps(info, ensure_ascii=False, allow_nan=False, indent=2)
        text.encode("utf-8")  # reject lone surrogates before the SDK serializes
        # SDK 2.3.0 emits only a JSON text block for the existing bare -> dict tool.
        return types.CallToolResult(content=[types.TextContent(text=text), *blocks],
                                    structured_content=info if blocks else None)
    except (ValueError, TypeError, OverflowError):
        raise _invalid() from None
