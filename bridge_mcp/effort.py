"""One set of wire values for MCP schema, jobs, provider workers and status."""
from typing import Literal, get_args

from .errors import LaneError

DOT_MODEL = "gpt-6.2-astra"
DOT_DEFAULT = "middle"
DEEPSEEK_DEFAULT = "max"
DotEffort = Literal["low", "middle", "medium", "high", "xhigh", "max", "ultra"]
DeepSeekEffort = Literal["low", "high", "max"]


def normalize(lane: str, effort: str | None) -> str:
    dot = lane == "dot_astra"
    if effort is None:
        effort = DOT_DEFAULT if dot else DEEPSEEK_DEFAULT
    if isinstance(effort, str):
        effort = effort.strip().lower()
    if effort not in get_args(DotEffort if dot else DeepSeekEffort):
        raise LaneError("invalid_effort", "이 레인에서 지원하지 않는 추론 수준입니다.")
    return "medium" if effort == "middle" else effort


def choices():
    return {
        "deepseek": {"default": DEEPSEEK_DEFAULT, "values": list(get_args(DeepSeekEffort))},
        "dot_astra": {"model": DOT_MODEL, "default": DOT_DEFAULT,
                      "wire_default": normalize("dot_astra", DOT_DEFAULT),
                      "values": list(get_args(DotEffort))},
    }
