"""Resolve a batch once. Only normalized content (no file IDs, URLs or paths) enters a lane."""
from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import json
import re
import unicodedata
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from . import runner
from .errors import LaneError

MAX_FILES = 16
MAX_BYTES = 32 * 1024 * 1024
MAX_PACKED = 32 * 1024 * 1024


class ChatFile(BaseModel):
    # ChatGPT resolves top-level file parameters; all four properties must be declared.
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    file_id: str = Field(min_length=1, max_length=512)
    download_url: str = Field(min_length=1, max_length=16384, repr=False)
    mime_type: str = Field(default="", max_length=256)
    file_name: str = Field(default="", max_length=512)


class InlineFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)
    name: str = Field(min_length=1, max_length=256)
    mime_type: str = Field(max_length=256)
    data: str = Field(min_length=1, max_length=4 * ((MAX_BYTES + 2) // 3), repr=False)


Files = Annotated[list[ChatFile], Field(max_length=MAX_FILES)]
InlineFiles = Annotated[list[InlineFile], Field(max_length=MAX_FILES)]
Indices = Annotated[list[Annotated[list[StrictInt], Field(max_length=MAX_FILES)]], Field(max_length=4)]


def distribution(count: int, n: int, indices: list[list[int]] | None) -> list[list[int]]:
    if not 0 <= count <= MAX_FILES:
        raise LaneError("attachment_limit", f"첨부는 한 번에 {MAX_FILES}개까지 가능합니다.")
    if indices is None:
        return [list(range(count)) for _ in range(n)]
    if (len(indices) != n or any(len(set(row)) != len(row) for row in indices)
            or any(type(i) is not int for row in indices for i in row)
            or {i for row in indices for i in row} != set(range(count))):
        raise LaneError("invalid_file_indices", "질문별 첨부 번호를 0부터 지정하고 모든 첨부를 배정하세요.")
    return indices


def _display_name(name: str, number: int) -> str:
    leaf = re.split(r"[/\\]", name)[-1]
    leaf = ''.join(c for c in leaf if not unicodedata.category(c).startswith('C')).strip()
    if len(leaf) > 256:
        raise LaneError("invalid_file", "첨부 파일 이름이 너무 깁니다.")
    return leaf or f"file-{number}"


@dataclass(frozen=True)
class Attachment:
    blocks: list[dict]
    size: int
    mode: str
    images: int


def _normalize(data: bytes, mime: str, name: str, number: int) -> Attachment:
    if not data:
        raise LaneError("invalid_file", "빈 첨부는 보낼 수 없습니다.")
    label = _display_name(name, number)
    result = runner.convert_attachment({"data": base64.b64encode(data).decode("ascii"),
                                        "mime_type": mime.split(';')[0].strip().lower(), "name": label})
    blocks = result["blocks"]
    images = sum(b["type"] == "image" for b in blocks)
    if result["mode"] != "image":
        blocks.insert(0, {"type": "text", "text": f"[Attachment: {label}]"})
    size = len(json.dumps(blocks, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return Attachment(blocks, size, result["mode"], images)


def _load(files: list[ChatFile], inline: list[InlineFile]) -> list[Attachment]:
    from .file_transport import fetch

    if len({f.file_id for f in files}) != len(files):
        raise LaneError("duplicate_file", "같은 파일은 한 번만 첨부하고 번호로 공유하세요.")
    raw_budget, packed_budget = MAX_BYTES, MAX_PACKED
    loaded = []
    for number, item in enumerate([*files, *inline]):
        if isinstance(item, ChatFile):
            data, mime, name = fetch(item.model_dump(), raw_budget)
        else:
            try:
                if len(item.data) > 4 * ((raw_budget + 2) // 3):
                    raise LaneError("attachment_limit", "첨부 원본 합계가 32 MiB를 초과했습니다.")
                data = base64.b64decode(item.data, validate=True)
                if base64.b64encode(data).decode("ascii") != item.data:
                    raise ValueError
            except ValueError:
                raise LaneError("invalid_file", "첨부의 base64 형식이 잘못되었습니다.") from None
            mime, name = item.mime_type, item.name
        raw_budget -= len(data)
        if raw_budget < 0:
            raise LaneError("attachment_limit", "첨부 원본 합계가 32 MiB를 초과했습니다.")
        file = _normalize(data, mime, name, number)
        packed_budget -= file.size
        if packed_budget < 0:
            raise LaneError("attachment_limit", "변환한 첨부 합계가 32 MiB를 초과했습니다.")
        loaded.append(file)
    return loaded


async def prepare(files: list[ChatFile], inline: list[InlineFile]) -> list[Attachment]:
    if not files and not inline:
        return []
    try:
        return await asyncio.to_thread(_load, files, inline)
    except LaneError:
        raise
    except Exception:
        raise LaneError("invalid_file", "첨부 파일을 확인할 수 없습니다. 작업은 전송되지 않았습니다.") from None


def content(prompt: str, selected: list[Attachment]) -> str | list[dict]:
    if not selected:
        return prompt
    return [block for item in selected for block in item.blocks] + [{"type": "text", "text": prompt}]
