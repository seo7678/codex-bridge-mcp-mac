#!/usr/bin/env python3
"""codex-bridge backend: OpenCode Zen / Go gateway leg.

Translates the Anthropic Messages API to the OpenAI **chat/completions** wire
spoken by the OpenCode Go gateway (``https://opencode.ai/zen/go/v1``) and back —
including live Anthropic Messages SSE streaming, Claude Code tool loops
(tool_use / tool_result), and usage accounting.

Module shape, public interface, event vocabulary and the ``stream_to_anthropic``
seam mirror ``backends/antigravity.py`` so the proxy's two direct legs stay
symmetric. The wire conversion itself is new: no other leg in this repo speaks
OpenAI chat/completions (the codex leg speaks the Responses API).

Interface for proxy.py
----------------------
  PICKER_MODELS                       full registry as [(picker id, display), ...]
                                      (alias + Claude Code's [1m] window marker)
  enabled_picker_models()             the same, filtered to enabled models
  is_opencode_model(model)            router predicate
  resolve_model(alias, oc_effort)     -> (wire_model, effective_effort_label)
  wire_effort(wire_model, effort)     the tier the upstream body actually
                                      carries (stats/log display)
  build_request(body, auth_info)      -> {url, headers, payload, context}
  iter_events(body, auth_provider)    generator of normalized event tuples:
                                        ("ping", None)
                                        ("thinking", str)
                                        ("text", str)
                                        ("tool_call", {"id","name","input"})
                                        ("usage", usage_dict)
                                        ("done", {"stop_reason", "usage"})
                                      Raises OpencodeError before the first
                                      yield on upstream failure, so callers can
                                      prime with next() to pick the HTTP status.
  collect_response(events, model)     buffered Anthropic message dict
  stream_to_anthropic(wfile, events, model)   live Anthropic Messages SSE
  count_tokens_estimate(body)         conservative token estimate (the gateway
                                      publishes no token-count endpoint)
  OpencodeError(status, message)      classified upstream error

Model registry (for the dashboard)
----------------------------------
  list_models()                       every model + exposure flag + BOTH
                                      disclosure layers (see list_models)
  set_model_enabled(model_id, bool)   persist one toggle, returns list_models()
  probe_model_gate(id, auth, http=)   observe whether a model is reachable and
                                      record the upstream's own words
  gate_observation(model_id)          read back that observation
  refresh_discovery(auth, http=)      re-read GET /models and cache the ids, so
                                      a new gateway model appears in the
                                      dashboard with no code change
  discovery_status()                  {"count", "observed_at", "stale"}
  models_state_path()                 where toggles + observations + the
                                      discovery cache live

Disclosure is two layers that never merge: what the upstream says right now
(``gate_*``, written by the probe) and what we concluded on a date
(``advisory_note`` + ``checked_at`` / ``review_by`` / ``is_stale``). The
dashboard renders them separately; enforcing ``requires_ack`` is the UI's job.

Exposure is not routing: disabling a model only removes it from ``/v1/models``.
``resolve_model`` never consults the enable state, so unchecking a model can
never break a spawn that already names it.

Auth provider contract: an object whose ``get()`` returns a dict with an
``api_key``. The key is read per request (see ``opencode_auth``), so replacing
it from the dashboard takes effect without a proxy restart.

Security: no keys, headers, or request/response bodies are ever logged, and
upstream error text is redacted before it can reach a client or a log line.
"""
import base64
import binascii
import copy
import hashlib
import json
import os
import random
import re
import socket
import struct
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from .opencode_auth import OpencodeAuthError, auth_header_name, auth_headers
# The Responses-API wire (reasoning-steerable models). Its module imports
# this one lazily inside functions, so the top-level import here is acyclic.
from . import opencode_responses, opendesign
from . import prompt_ledger
from . import tool_search
from .tcp_keepalive import Client as KeepaliveClient
from .tool_result_order import order_tool_results

# ---------------------------------------------------------------------------
# Constants / env knobs
# ---------------------------------------------------------------------------

# OpenCode Go base (docs checked 2026-08-07). Zen (pay-as-you-go) uses
# ".../zen/v1"; the Go subscription is served from ".../zen/go/v1".
GO_BASE_URL = "https://opencode.ai/zen/go/v1"
OPENCODE_BASE_URL = os.environ.get("OPENCODE_BASE_URL", GO_BASE_URL)


def is_go_endpoint():
    """A named Go wallet must not follow a lane-wide override to another gateway."""
    return OPENCODE_BASE_URL.rstrip('/') == GO_BASE_URL


def model_base_url(model_id, record=None):
    """The account-keyed (Go) destination; drafts need not be registered."""
    if record is None:
        import model_registry
        record = model_registry.model("opencode", model_id) or {}
    if record.get("opencode_endpoint", "go") != "go":
        # Free rows are served only by backends.opencode_free; an account-keyed
        # builder must never address them (or be redirected away silently).
        raise ValueError("free-tier OpenCode rows are served by the relay")
    return OPENCODE_BASE_URL


def upstream_model_id(model_id):
    """The name the Go gateway knows a registered id by.

    Go renamed its DeepSeek row on 2026-11-01 (``deepseek-flash`` -> 400
    "Invalid Model Name"; the catalog lists ``deepseek-ai/deepseek-v4.1-flash-1017``).
    The registered id stays the bridge's identity (pricing, ledger, Auto's paid
    route, pickers); only the outgoing ``model`` field changes."""
    try:
        import model_registry
        record = model_registry.model("opencode", model_id) or {}
    except Exception:
        return model_id
    upstream = record.get("upstream_id")
    return upstream if isinstance(upstream, str) and upstream.strip() else model_id


CHAT_COMPLETIONS_PATH = "/chat/completions"
MODELS_PATH = "/models"
DEFAULT_EFFORT = os.environ.get("OPENCODE_DEFAULT_EFFORT", "medium")

# MEASURED 2026-08-07, and load-bearing: the gateway sits behind Cloudflare,
# which blocks the default Python/httpx user agent outright with
# ``HTTP 403 - error code: 1010``. That failure reads exactly like a rejected
# API key, so it would be misdiagnosed for hours. Setting any explicit,
# non-default UA turns the same request into a 200. Every request must carry
# it, so it lives in BASE_HEADERS rather than at a call site.
REQUEST_UA = os.environ.get("OPENCODE_USER_AGENT", "codex-bridge/1.0")

BASE_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "text/event-stream",
    "User-Agent": REQUEST_UA,
}

HTTPX_TIMEOUT = httpx.Timeout(connect=30.0, read=None, write=120.0, pool=30.0)
client = KeepaliveClient(timeout=HTTPX_TIMEOUT, follow_redirects=False)

# Same patience budget as the codex leg (proxy.py CODEX_RETRY_*, commits
# d4c325d/7c2178a): a long-running worker is far more expensive to reconstruct
# than a repeated identical request. The concrete trigger here is the muse
# lane's queue congestion — 503 refusals measured to persist ~2 minutes
# (2026-08-20) while the old 3-attempt/2s budget gave up in ~4 seconds.
# Retries stay PRE-OUTPUT only, and a 429 whose body means the subscription's
# dollar cap is spent is never retried (it cannot clear within a request's
# lifetime — see _attempt_stream).
RETRY_ATTEMPTS = 20
RETRY_BASE_S = 0.5
RETRY_MAX_S = 30.0
RETRYABLE_STATUSES = frozenset((429, 500, 502, 503, 504))


def _retry_enabled():
    """On by default; OPENCODE_RETRY=0/off/false/disable turns the bounded
    transient retry off (single attempt). Mirrors the codex leg's kill switch
    so a misbehaving upstream can be fenced without a code change."""
    raw = (os.environ.get("OPENCODE_RETRY") or "").strip().lower()
    return raw not in ("0", "off", "false", "disable", "disabled", "no")

ZERO_USAGE = {
    "input_tokens": 0,
    "output_tokens": 0,
    "cache_read_input_tokens": 0,
    "cache_creation_input_tokens": 0,
}

_LABEL = "OpenCode"


# The shared failure vocabulary now has exactly one definition, in the pool
# module. It was defined locally here while that module was still being written;
# two live classes with the same name is a quiet trap, because the `str` mix-in
# makes `==` and set membership succeed across both while `isinstance` does not.
# Classification LOGIC stays here — only the vocabulary is shared.
from .opencode_pool import FailureKind  # noqa: F401  (re-exported for callers)


class OpencodeError(Exception):
    """Final upstream failure.

    ``kind`` / ``retry_after_s`` / ``rule`` / ``excerpt`` are keyword-only and
    default to empty so every existing two-positional raiser keeps working
    untouched; the HTTP boundary (``_attempt_stream``) is the one place that
    fills them in, classifying once from raw status/headers/body rather than
    re-parsing the cooked text of ``safe_error_message``.

    ``rule`` says WHICH rule decided ``kind`` and ``excerpt`` is a short
    redacted snippet of the body it decided from. Nobody in this repo has ever
    seen a real OpenCode cap refusal (producing one costs real spend), so a
    body whose wording matches neither vocabulary falls to ``rate_limited`` and
    the account never switches — safe, but silent. These two fields are what
    turn that silence into a one-line whitelist fix.
    """

    def __init__(self, status, message, *, kind=None, retry_after_s=None,
                 rule="", excerpt=""):
        super().__init__(message)
        self.status = status
        self.message = message
        self.kind = kind
        self.retry_after_s = retry_after_s
        self.rule = rule
        self.excerpt = excerpt


# ---------------------------------------------------------------------------
# Model registry
# ---------------------------------------------------------------------------
#
# One row per registered model; adding or removing one is a single line here.
# ``context_window`` is propagated to /v1/models so Claude Code's discovery
# cache uses the real denominator instead of its internal 200k default.

ALIAS_PREFIXES = ("claude-opencode-", "opencode-")

DEFAULT_REGION = "global"

# --- disclosure, in two layers ----------------------------------------------
#
# The gateway exposes no machine-readable jurisdiction or retention metadata:
# /models returns only id/object/created/owned_by, and /models/<id> and /usage
# are both 404 (measured 2026-08-07). The only always-current machine-readable
# source is the upstream's own 403 RegionError body. So disclosure is split:
#
#   OBSERVED  -- gate_status / gate_message_upstream / gate_url / observed_at,
#                written by probe_model_gate() from a live response. Model
#                agnostic: a restriction that appears on some OTHER model later
#                is caught with no code or table change.
#   ANNOTATED -- advisory_note (our sentence), checked_at, review_by, and the
#                derived is_stale. Retention terms are not exposed upstream in
#                any machine-readable form, so this is a human reading with an
#                expiry date attached, NOT scraped documentation. Scraping the
#                docs page would break silently on a layout change, and a
#                silently-broken disclosure keeps showing false reassurance —
#                strictly worse than none.
#
# The two never merge. The observed field is always current; the annotated one
# is a dated interpretation, and the UI renders them as separate things.
# ``region_hint`` is only a starting guess for a model never probed; the
# observation wins wherever both exist.

# Days after ``checked_at`` beyond which an annotation is stale even if its
# review date has not arrived.
ADVISORY_MAX_AGE_DAYS = 30

_CN_ADVISORY_NOTE = (
    "이 모델의 최신판은 중국 호스팅 인프라에서 추론을 처리합니다. "
    "이 레인으로 보내는 프롬프트에는 소스 코드 본문이 그대로 포함됩니다. "
    "무보존(ZDR)은 기술적 보장이 아니라 계약적 보호이며 월 단위로 갱신됩니다. "
    "전송된 데이터에는 중국 관할권이 적용됩니다."
)
# The hedged twin, for when the annotation has gone stale. Same facts, but it
# stops asserting a contract term nobody has re-checked.
_CN_ADVISORY_NOTE_STALE = (
    "이 모델의 최신판은 중국 호스팅 인프라에서 추론을 처리하며, "
    "이 레인으로 보내는 프롬프트에는 소스 코드 본문이 그대로 포함됩니다. "
    "무보존(ZDR) 협약과 중국 관할권에 대한 아래 내용은 마지막 확인 시점 기준이며 "
    "이후 재검증되지 않았습니다 — 현재도 유효한지는 확인되지 않았습니다."
)

# Muse Spark contributor lane (opened 2026-08-20, HANDOFF-muse-spark.md).
# Prompts train Meta's models — the price of the discount, one step past the
# DeepSeek CN+ZDR boundary, owner-accepted 2026-08-20. The upstream's
# per-request country gate was LIFTED (owner report 2026-08-21; the VPN
# split-tunnel requirement is gone and the lane serves from normal egress).
# ``volatile_gate`` stays anyway: availability still flips with no config
# change on this lane (503 queue-congestion storms of 2–7+ minutes, measured
# 2026-08-20), and the 5-minute background probe + live-traffic folding is
# what keeps the dashboard LED and the production-position guard honest.
_MUSE_ADVISORY_NOTE = (
    "이 레인으로 보내는 프롬프트와 응답은 Meta AI 모델 학습에 사용됩니다"
    "(할인 단가의 대가 — ZDR 아님). "
    "이미지 입력은 받지 않는 텍스트 전용 레인입니다. "
    "(요청 IP 국가 게이트는 2026-08-21 업스트림에서 해제됨 — VPN 불요.)"
)
_MUSE_ADVISORY_NOTE_STALE = (
    "이 레인으로 보내는 프롬프트와 응답은 Meta AI 모델 학습에 사용되며"
    "(ZDR 아님), 이미지 입력은 받지 않는 텍스트 전용입니다. "
    "학습 사용 조건과 국가 게이트 해제에 대한 이 설명은 마지막 확인 시점 "
    "기준이며 이후 재검증되지 않았습니다."
)

# Ox Alpha free lane (intake 2026-08-21). A stealth alpha the gateway serves
# with no provider identity, no published jurisdiction/retention/training
# terms, and a one-week unlimited free promo (owner report 2026-08-21; the
# gateway's own accounting answered "cost":"0" on every live probe, so the
# free part is the upstream's ledger, not our guess). The image-input
# rejection comes back in Chinese ("[1210] 图片输入格式/解析错误") — a CN-infra
# hint the advisory discloses as a hint, never as a verified fact.
_OX_ADVISORY_NOTE = (
    "제공사 미공개 스텔스 알파 모델입니다. 호스팅 관할·데이터 보존·학습 사용 "
    "조건이 공표되지 않았으며(무료 스텔스 알파는 통상 프롬프트가 제공사 "
    "평가·학습에 쓰입니다), 이 레인으로 보내는 프롬프트에는 소스 코드 본문이 "
    "그대로 포함됩니다. 이미지 거부 응답이 중국어로 반환되는 점은 CN 인프라 "
    "신호일 수 있으나 확인된 사실은 아닙니다. 2026-08-28경까지 1주 무제한 무료 "
    "프로모션(게이트웨이 정산 cost 0 실측 2026-08-21) — 종료 후 단가·존속은 "
    "미정입니다. 이미지 입력은 받지 않는 텍스트 전용 레인입니다."
)
_OX_ADVISORY_NOTE_STALE = (
    "제공사 미공개 스텔스 알파 모델로, 호스팅 관할·데이터 보존·학습 사용 "
    "조건이 공표되지 않았고 프롬프트에는 소스 코드 본문이 그대로 포함됩니다. "
    "아래 무료 프로모션 내용은 마지막 확인 시점 기준이며 이후 재검증되지 "
    "않았습니다 — 프로모션이 끝났다면 과금되거나 서빙이 중단됐을 수 있습니다. "
    "텍스트 전용 레인입니다."
)

# --- discovery-only rows -----------------------------------------------------
#
# A model the gateway lists but this file has never annotated. It ships OFF and
# behind the acknowledgement, because nothing about its jurisdiction or its
# retention terms has been read by anyone. The SAME sentence fills both
# ``advisory_note`` and ``advisory_note_stale`` on purpose: an undated
# annotation is computed as stale (advisory_is_stale("", "") is True) and the UI
# renders the stale twin, so leaving the twin blank would make the disclosure
# disappear exactly where it is least verified.
_DISCOVERED_ADVISORY_NOTE = (
    "게이트웨이가 노출하는 미검증 모델입니다. "
    "호스팅 관할·데이터 보존 조건은 확인되지 않았으며, "
    "이 레인으로 보내는 프롬프트에는 소스 코드 본문이 그대로 포함됩니다."
)
# Deliberately conservative: over-declaring a context window makes Claude Code
# pack a prompt the upstream then 400s, which is worse than under-using a model.
DISCOVERED_CONTEXT_WINDOW = 128_000

SOURCE_CURATED = "curated"
SOURCE_DISCOVERED = "discovered"

_MODEL_ROWS = [
    {
        # Go catalog 2026-12-16: Flash 1214 declares a decimal 1M window.
        # The disclosure's review date is independent of model availability.
        #
        # IMAGE INPUT: yes, since 2026-09-18 (see VISION_MODELS). The 09-10
        # intake's image_input=false was its 1x1 transparent RGBA canary being
        # refused, not the lane: a real PNG is read correctly.
        "id": "deepseek-flash",
        "display_name": "OpenCode DeepSeek V4.1 Flash 1214 Go",
        "context_window": 1_000_000,
        "region_hint": "cn",
        "advisory_note": _CN_ADVISORY_NOTE,
        "advisory_note_stale": _CN_ADVISORY_NOTE_STALE,
        "checked_at": "2026-09-10",
        "review_by": "2026-09-30",
        "requires_ack": True,
        "default_enabled": False,
    },
    {
        # deepseek-v4-flash stays registered even though the account's probe
        # (2026-08-07) answered 403 RegionError: registration and availability
        # are separate, and the workspace opt-in that unlocks it must not also
        # require a code change. It ships OFF, carrying the annotation that lets
        # the operator make that call knowingly.
        "id": "deepseek-v4-flash",
        "display_name": "OpenCode DeepSeek V4 Flash",
        "context_window": 1_000_000,
        "region_hint": "cn",
        "advisory_note": _CN_ADVISORY_NOTE,
        "advisory_note_stale": _CN_ADVISORY_NOTE_STALE,
        "checked_at": "2026-08-07",
        # The stated expiry of the current zero-retention agreement.
        "review_by": "2026-08-31",
        "requires_ack": True,
        "default_enabled": False,
    },
    {
        # Intake probe 2026-08-20 (tools/probe_muse_spark.py, Go gateway):
        # tool-calling PASS / streaming PASS / image-input 400 (text-only, same
        # spawn fence as the DeepSeek lane). Context window per the upstream
        # catalog (1e6). Cheapest model on the plan ($0.10/$0.20/1M) — the
        # ledger carries the row. Country gate lifted 2026-08-21 (owner
        # report); volatile_gate stays for the congestion-storm demotion.
        "id": "muse-spark-1.2-contributor",
        "display_name": "OpenCode Muse Spark 1.2 Contributor",
        "context_window": 1_000_000,
        "region_hint": "global",
        "advisory_note": _MUSE_ADVISORY_NOTE,
        "advisory_note_stale": _MUSE_ADVISORY_NOTE_STALE,
        "checked_at": "2026-08-21",
        # Rides the same monthly disclosure recheck as the DeepSeek ZDR review.
        "review_by": "2026-08-31",
        "requires_ack": True,
        "default_enabled": False,
        "volatile_gate": True,
    },
    {
        # Intake probe 2026-08-21 (tools/probe_muse_spark.py PROBE_MODEL=
        # ox-alpha-free + oversized-prompt context probes): tool-calling PASS /
        # streaming PASS (reasoning_content stream) / image-input 400
        # "[1210] 图片输入格式/解析错误" (text-only — same spawn fence as the
        # DeepSeek lane). Context measured live, not read off a catalog:
        # 1,040,023 prompt tokens answered 200 (prompt caching worked at that
        # size), a ~1.65M-token body got a 503, so the deepseek-class 1M
        # window is declared from observation. Every probe returned
        # "cost":"0" from the gateway's own accounting — the free-week promo
        # is upstream fact, not promo copy.
        "id": "ox-alpha-free",
        "display_name": "OpenCode Ox Alpha Free",
        "context_window": 1_000_000,
        "region_hint": "unknown",
        "advisory_note": _OX_ADVISORY_NOTE,
        "advisory_note_stale": _OX_ADVISORY_NOTE_STALE,
        "checked_at": "2026-08-21",
        # Promo-window end: re-judge price, terms, and whether the id survives.
        "review_by": "2026-08-28",
        "requires_ack": True,
        "default_enabled": False,
        # Promo lane: serving can end or be repriced without notice, so the
        # 5-minute probe + live-traffic folding keep watching while enabled.
        "volatile_gate": True,
    },
    {"id": "deepseek-v4-pro", "display_name": "OpenCode DeepSeek V4 Pro",
     "context_window": 200_000, "default_enabled": False},
    {"id": "glm-5.2", "display_name": "OpenCode GLM 5.2",
     "context_window": 200_000},
    {"id": "kimi-k3", "display_name": "OpenCode Kimi K3",
     "context_window": 200_000},
    {"id": "qwen3.8-max", "display_name": "OpenCode Qwen3.8 Max",
     "context_window": 200_000},
    {"id": "minimax-m3", "display_name": "OpenCode MiniMax M3",
     "context_window": 200_000},
    {"id": "mimo-v2.5-pro", "display_name": "OpenCode MiMo V2.5 Pro",
     "context_window": 200_000},
]

_REGISTRY_DEFAULTS = {
    "region_hint": DEFAULT_REGION,
    "advisory_note": "",
    "advisory_note_stale": "",
    "checked_at": "",
    "review_by": "",
    "requires_ack": False,
    "default_enabled": True,
    # True = the upstream re-decides this model's gate per request (e.g. a
    # request-IP geo check), so a recorded observation can be wrong minutes
    # later. These rows get live-traffic gate folding and the background
    # re-probe; everything else keeps probe-only observations.
    "volatile_gate": False,
    # The lane's compact point when no slider override is set, in tokens
    # (owner 2026-09-05: a per-model default fixed at registration time). None
    # means the whole declared window minus the reserve. A curated row sets it
    # here; a discovered model gets it from the dashboard meta editor (or,
    # when left empty, from the intake-measured window). The dashboard
    # slider starts here and may move either way, up to the declared window.
    "compact_default": None,
    # Tokens held back below the declared window, in place of the lane-wide
    # reserve (context_limits.OPENCODE_OUTPUT_RESERVE, which assumes the
    # upstream counts max_tokens against the window). None = that default.
    "context_reserve": None,
    "source": SOURCE_CURATED,
}


def _registry_entry(row):
    entry = dict(_REGISTRY_DEFAULTS)
    entry.update(row)
    return entry


def _registered_extra_entries():
    """Registered rows the Go catalog does not list (the free-tier ids)."""
    import model_registry
    curated = {row["id"] for row in _MODEL_ROWS}
    return [_registry_entry({
        **(row.get("disclosure") or {}),
        "id": row["id"], "display_name": row["display_name"],
        "context_window": (row.get("context") or {}).get("window") or DISCOVERED_CONTEXT_WINDOW,
        "context_reserve": (row.get("context") or {}).get("reserve"),
        "compact_default": (row.get("context") or {}).get("compact_default"),
        "default_enabled": False,
    }) for row in model_registry.models("opencode") if row["id"] not in curated]


MODEL_REGISTRY = [_registry_entry(row) for row in _MODEL_ROWS] + _registered_extra_entries()
_MODEL_BY_ID = {entry["id"]: entry for entry in MODEL_REGISTRY}


def _late_registered():
    """Registry rows added after import (``model-onboard apply``), so a fresh
    registration is listed, toggled and routed without a bridge restart. The
    import-time table stays the fast path; this is only consulted for ids it
    does not know."""
    try:
        return {entry["id"]: entry for entry in _registered_extra_entries()
                if entry["id"] not in _MODEL_BY_ID}
    except Exception:
        return {}


def _known_entry(model_id):
    return _MODEL_BY_ID.get(model_id) or _late_registered().get(model_id)


def _discovered_entry(model_id, override=None):
    """A registry row for an id the gateway lists but we have never annotated.
    Capability facts an operator (or the intake probe) recorded — context
    window, display name, volatile flag — are folded in; the disclosure
    fields are NOT overridable, because "미검증" stays true until a human
    writes a curated row."""
    override = override if isinstance(override, dict) else {}
    return _registry_entry({
        "id": model_id,
        "display_name": override.get("display_name")
        or "OpenCode %s" % model_id,
        "context_window": override.get("context_window")
        or DISCOVERED_CONTEXT_WINDOW,
        "region_hint": "unknown",
        "advisory_note": _DISCOVERED_ADVISORY_NOTE,
        "advisory_note_stale": _DISCOVERED_ADVISORY_NOTE,
        "checked_at": "",
        "review_by": "",
        "requires_ack": True,
        "default_enabled": False,
        "volatile_gate": bool(override.get("volatile_gate")),
        "compact_default": override.get("compact_default"),
        "source": SOURCE_DISCOVERED,
    })


def model_alias(model_id):
    """Registry id -> the alias clients name. The ``claude-`` prefix is what
    lets the entry through Claude Code's gateway model-discovery filter."""
    return "claude-opencode-%s" % model_id


# Claude Code decides a model's MAXIMUM context window from the id string
# alone: /\[1m\]/i -> 1,000,000, anything else -> its internal 200,000 default.
# The ``context_window`` this leg puts on /v1/models is picker-label metadata
# only and never a limit input (claude.exe 2.1.252, REPO-FACTS), so without
# the marker Claude Code auto-compacted a 1M DeepSeek session at 167,000
# (200,000 - 33,000; measured 2026-09-05). Owner rule (2026-09-05): EVERY
# bridge id carries the marker. Claude Code's own trigger then sits at its 1M
# point (967,000) for every lane, and the bridge guard -- this lane's declared
# window minus the reserve, capped at that same 967,000 -- is the trigger that
# fires, per model. A lane declared at or under 200k loses nothing: Claude
# Code's 200k backstop only ever fired at 167,000, at or past such a lane's
# real window. The marker is stripped in ``resolve_model`` and never reaches
# the gateway.
CONTEXT_1M_MARKER = "[1m]"
_1M_MARKER_RE = re.compile(r"\[1m\]", re.IGNORECASE)


def picker_alias(model_id):
    """The id advertised to Claude Code for ``model_id``: the routing alias
    plus the ``[1m]`` window marker -- for every lane, whatever its window."""
    return model_alias(model_id) + CONTEXT_1M_MARKER


PICKER_MODELS = [(picker_alias(entry["id"]), entry["display_name"])
                 for entry in MODEL_REGISTRY]


def context_window(model_id):
    return context_window_source(model_id)[0]


def context_window_source(model_id):
    """``(window, source)`` for a known id -- ``"curated"`` for a code row,
    ``"override"`` for a dashboard/intake-recorded window on a discovered id,
    ``"discovered_default"`` for the conservative default -- or ``(None, None)``
    for an id this backend does not know. The source is the provenance the
    context guard's live lane entry reports."""
    entry = _known_entry(model_id)
    if entry:
        return entry["context_window"], "curated"
    raw = _read_raw()
    if model_id in _read_discovery(raw)["ids"]:
        recorded = _read_overrides(raw).get(model_id, {}).get("context_window")
        if recorded:
            return recorded, "override"
        return DISCOVERED_CONTEXT_WINDOW, "discovered_default"
    return None, None


def compact_default(model_id):
    """The registration-time compact default for a known id (curated row
    field, or the dashboard-recorded override on a discovered id), or None
    when the lane runs its whole declared window minus the reserve."""
    entry = _known_entry(model_id)
    if entry:
        return entry.get("compact_default")
    raw = _read_raw()
    if model_id in _read_discovery(raw)["ids"]:
        return _read_overrides(raw).get(model_id, {}).get("compact_default")
    return None


def context_reserve(model_id):
    """The row's own reserve below the window (registry ``context.reserve``),
    or None for the lane-wide default."""
    entry = _known_entry(model_id)
    return entry.get("context_reserve") if entry else None


def model_display_name(model_id):
    """Human label for a known id (the curated row, or the discovered row with
    any recorded display-name override folded in), else ``None``."""
    entry = _known_entry(model_id)
    if entry:
        return entry["display_name"]
    raw = _read_raw()
    if model_id in _read_discovery(raw)["ids"]:
        return _discovered_entry(
            model_id, _read_overrides(raw).get(model_id))["display_name"]
    return None


def default_enabled(model_id):
    entry = _known_entry(model_id)
    if entry:
        return bool(entry["default_enabled"])
    if model_id in _read_discovery()["ids"]:
        return False  # unvetted: never exposed until the operator says so
    return True


# -- enable/disable state ----------------------------------------------------

MODELS_STATE_TYPE = "opencode-models"
MODELS_STATE_VERSION = 1
_STATE_LOCK = threading.Lock()


def models_state_path():
    """Where the dashboard's exposure checklist is persisted. Read per call so
    a test (or the operator) can redirect it without reimporting."""
    override = os.environ.get("OPENCODE_MODELS_FILE")
    if override:
        return Path(override)
    home = os.environ.get("CODEX_BRIDGE_HOME")
    base = Path(home) if home else Path.home() / ".codex-bridge"
    return base / "opencode-models.json"


def _read_raw():
    """The whole persisted state, or {} when missing / corrupt / foreign. Both
    the exposure toggles and the gate observations live in this one file, so
    writing either must never drop the other."""
    try:
        with open(models_state_path(), encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError, UnicodeDecodeError):
        return {}
    if not isinstance(data, dict):
        return {}
    declared = data.get("type")
    if declared is not None and declared != MODELS_STATE_TYPE:
        return {}
    return data


def _read_discovery(raw=None):
    """The cached ``GET /models`` id list: {"ids": [...], "observed_at": float}.

    This is a cache, never a source of truth about exposure. It is read on the
    dashboard path and by ``resolve_model`` for names outside the curated table;
    refreshing it is an explicit dashboard action, never a request-path call.
    """
    raw = _read_raw() if raw is None else raw
    section = raw.get("discovery")
    ids, observed_at = [], 0.0
    if isinstance(section, dict):
        listed = section.get("ids")
        if isinstance(listed, list):
            ids = sorted({item.strip() for item in listed
                          if isinstance(item, str) and item.strip()})
        at = section.get("observed_at")
        if isinstance(at, (int, float)) and not isinstance(at, bool) and at >= 0:
            observed_at = float(at)
    return {"ids": ids, "observed_at": observed_at}


def _valid_ids(raw=None):
    """Every id this backend will accept: the curated table plus whatever the
    gateway last said it serves."""
    return set(_MODEL_BY_ID) | set(_late_registered()) | set(_read_discovery(raw)["ids"])


def _effective_registry(discovery_ids=None, overrides=None):
    """Curated rows first (their annotations are the point), then the
    discovery-only ids in sorted order with their recorded overrides folded
    in. An id that vanished from the gateway simply stops being listed."""
    if discovery_ids is None:
        raw = _read_raw()
        discovery_ids = _read_discovery(raw)["ids"]
        overrides = _read_overrides(raw)
    overrides = overrides if isinstance(overrides, dict) else {}
    late = _late_registered()
    extra = sorted(set(discovery_ids) - set(_MODEL_BY_ID) - set(late))
    return MODEL_REGISTRY + [late[model_id] for model_id in sorted(late)] + [
        _discovered_entry(model_id, overrides.get(model_id))
        for model_id in extra]


def _read_state(raw=None):
    """{model_id: bool} of explicitly-recorded toggles. Nothing recorded means
    every model keeps its shipped default — the exposure list fails open to the
    registry, never to a blank picker."""
    raw = _read_raw() if raw is None else raw
    models = raw.get("models")
    if not isinstance(models, dict):
        return {}
    valid = _valid_ids(raw)
    out = {}
    for model_id, entry in models.items():
        if model_id not in valid:
            continue  # a removed registry row must not resurrect
        if isinstance(entry, dict) and isinstance(entry.get("enabled"), bool):
            out[model_id] = entry["enabled"]
        elif isinstance(entry, bool):
            out[model_id] = entry
    return out


def _read_gates(raw=None):
    """{model_id: observation} recorded by probe_model_gate. Deliberately NOT
    filtered against the registry: an observation about a model we have not
    registered yet is still a true observation."""
    raw = _read_raw() if raw is None else raw
    gates = raw.get("gates")
    if not isinstance(gates, dict):
        return {}
    return {mid: entry for mid, entry in gates.items() if isinstance(entry, dict)}


def _write_raw(record):
    target = models_state_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".opencode-models.", suffix=".tmp",
                               dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(record, stream, indent=2, ensure_ascii=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_positions(raw=None):
    """{position: model_id} the dashboard has seated. Filtered to ids this
    backend still accepts (curated or currently-discovered): a seat naming a
    model that vanished falls back silently to the position's canonical model
    rather than resurrecting a removed row."""
    raw = _read_raw() if raw is None else raw
    section = raw.get("positions")
    if not isinstance(section, dict):
        return {}
    valid = _valid_ids(raw)
    return {name: mid for name, mid in section.items()
            if isinstance(name, str) and isinstance(mid, str)
            and mid in valid}


# -- per-model metadata overrides (dashboard/intake-written) ------------------
#
# The zero-code onboarding path: a DISCOVERED model's capability facts —
# context window, display name, volatile-gate flag, unit prices — live here in
# the state file instead of a code row, entered from the dashboard or written
# by the intake probe. Read per call like every other section, so a change is
# live on the next request with no proxy restart. Curated ids are deliberately
# excluded: their rows are hand-annotated code, and two sources of truth for
# the same fact is how disclosures rot.

# Bounds for an operator-entered context window. The floor rejects obvious
# typos; the ceiling stops an over-declaration Claude Code would pack into
# upstream 400s (no gateway model has shown >1.05M measured).
OVERRIDE_CONTEXT_MIN = 8_000
OVERRIDE_CONTEXT_MAX = 2_000_000
# Floor for an operator-entered compact default; mirrors the per-lane slider
# floor (context_limits.LANE_BUDGET_MIN -- a test pins them equal). The
# ceiling is the declared window, enforced at read time by the registry entry.
OVERRIDE_COMPACT_MIN = 50_000

_INTAKE_REPORT_FIELDS = {
    "probed_at": float,
    "reachable": bool,
    "tool_calling": bool,
    "streaming": bool,
    "image_input": bool,
    "context_window_measured": int,
    "context_source": str,
    "tokens_spent": int,
    "error": str,
}


def _clean_intake_report(report):
    """A probe report reduced to the fields the UI renders, types enforced.
    Anything unrecognized is dropped rather than persisted blindly."""
    if not isinstance(report, dict):
        return None
    out = {}
    for field, kind in _INTAKE_REPORT_FIELDS.items():
        value = report.get(field)
        if kind is float and isinstance(value, (int, float)) \
                and not isinstance(value, bool) and value >= 0:
            out[field] = float(value)
        elif kind is int and isinstance(value, int) \
                and not isinstance(value, bool) and value >= 0:
            out[field] = value
        elif kind is bool and isinstance(value, bool):
            out[field] = value
        elif kind is str and isinstance(value, str):
            out[field] = redact_secrets_only(value)[:300]
    return out or None


def _clean_override(entry):
    """One persisted override row, validated field by field. Unknown or
    malformed fields vanish on read — fail-open to the shipped defaults,
    never to a corrupted value."""
    if not isinstance(entry, dict):
        return {}
    out = {}
    cw = entry.get("context_window")
    if isinstance(cw, int) and not isinstance(cw, bool) \
            and OVERRIDE_CONTEXT_MIN <= cw <= OVERRIDE_CONTEXT_MAX:
        out["context_window"] = cw
    cd = entry.get("compact_default")
    if isinstance(cd, int) and not isinstance(cd, bool) \
            and OVERRIDE_COMPACT_MIN <= cd <= OVERRIDE_CONTEXT_MAX:
        out["compact_default"] = cd
    if isinstance(entry.get("volatile_gate"), bool):
        out["volatile_gate"] = entry["volatile_gate"]
    name = entry.get("display_name")
    if isinstance(name, str):
        name = name.strip()
        if name and len(name) <= 128 and not any(ord(c) < 32 for c in name):
            out["display_name"] = name
    pricing = entry.get("pricing")
    if isinstance(pricing, dict):
        row = {}
        for field in ("input", "output", "cached_read"):
            value = pricing.get(field)
            if isinstance(value, (int, float)) and not isinstance(value, bool) \
                    and 0 <= value <= 1000:
                row[field] = float(value)
        if len(row) == 3:  # all-or-nothing: a partial price is a wrong price
            out["pricing"] = row
    intake = _clean_intake_report(entry.get("intake"))
    if intake:
        out["intake"] = intake
    return out


def _read_overrides(raw=None):
    """{model_id: override} recorded by the dashboard or the intake probe.
    Not filtered against discovery here (an override for a model that briefly
    left the list must survive its return); resolution paths only consult
    overrides for ids they already accept."""
    raw = _read_raw() if raw is None else raw
    section = raw.get("overrides")
    if not isinstance(section, dict):
        return {}
    out = {}
    for model_id, entry in section.items():
        if not isinstance(model_id, str) or not model_id:
            continue
        cleaned = _clean_override(entry)
        if cleaned:
            out[model_id] = cleaned
    return out


def _write_state(toggles, gates=None, discovery=None, positions=None,
                 overrides=None):
    """One file holds the toggles, the gate observations, the discovery cache,
    the position seats AND the metadata overrides, so every writer must carry
    the others forward untouched."""
    if gates is None:
        gates = _read_gates()
    if discovery is None:
        discovery = _read_discovery()
    if positions is None:
        positions = _read_positions()
    if overrides is None:
        overrides = _read_overrides()
    _write_raw({
        "type": MODELS_STATE_TYPE,
        "version": MODELS_STATE_VERSION,
        "models": {mid: {"enabled": bool(toggles[mid])} for mid in sorted(toggles)},
        "gates": {mid: gates[mid] for mid in sorted(gates)},
        "discovery": {"ids": list(discovery.get("ids") or []),
                      "observed_at": float(discovery.get("observed_at") or 0.0)},
        "positions": {name: positions[name] for name in sorted(positions)},
        "overrides": {mid: overrides[mid] for mid in sorted(overrides)},
    })


GATE_UNKNOWN = "unknown"
GATE_GATED = "gated"
GATE_CLEAR = "clear"

_EMPTY_GATE = {
    "gate_status": GATE_UNKNOWN,
    "gate_message_upstream": "",
    "gate_url": "",
    "observed_at": 0.0,
}


def _parse_date(value):
    """'YYYY-MM-DD' -> aware datetime at UTC midnight, or None."""
    try:
        return datetime.strptime(str(value), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def gate_observation(model_id, gates=None):
    """The recorded gate observation for one model, normalized. A model that
    has never been probed reads as ``unknown`` — never as ``clear``, because
    "we have not looked" and "we looked and it was open" are different claims
    and the UI must be able to say so."""
    gates = _read_gates() if gates is None else gates
    observed = gates.get(model_id)
    out = dict(_EMPTY_GATE)
    if not isinstance(observed, dict):
        return out
    status = observed.get("gate_status")
    if status in (GATE_GATED, GATE_CLEAR, GATE_UNKNOWN):
        out["gate_status"] = status
    for field in ("gate_message_upstream", "gate_url"):
        value = observed.get(field)
        if isinstance(value, str):
            out[field] = value
    at = observed.get("observed_at")
    if isinstance(at, (int, float)) and not isinstance(at, bool) and at >= 0:
        out["observed_at"] = float(at)
    return out


def advisory_is_stale(checked_at, review_by, now=None):
    """True when our own annotation should no longer be stated as fact: its
    review date has passed, or it has simply gone unverified too long. An
    annotation with no date at all is treated as stale — an undated claim about
    someone else's retention policy has no shelf life to speak of."""
    now = datetime.now(timezone.utc) if now is None else now
    review = _parse_date(review_by)
    if review is not None and now > review:
        return True
    checked = _parse_date(checked_at)
    if checked is None:
        return True
    return (now - checked).days > ADVISORY_MAX_AGE_DAYS


def list_models():
    """Every registered model, its exposure flag, and both disclosure layers.

    Static / annotated (ours, dated):
      id, alias, display_name, context_window, enabled, default_enabled,
      requires_ack, region_hint,
      source               -- "curated" (annotated here) | "discovered" (the
                              gateway lists it; nobody has vetted it)
      advisory_note        -- the assertive sentence, valid while fresh
      advisory_note_stale  -- the hedged twin, for when it is not
      checked_at, review_by, is_stale

    Observed (upstream's own words, always current):
      gate_status          -- "gated" | "clear" | "unknown"
      gate_message_upstream-- verbatim upstream refusal text ("" when none)
      gate_url             -- opt-in URL the upstream named, when it named one
      observed_at          -- epoch seconds of the observation (0 when never)

    The two layers are never merged: ``gate_message_upstream`` is what the
    gateway says right now, ``advisory_note`` is what we concluded on a date.
    The state file is read here, on the request path, so a dashboard toggle is
    visible to ``/v1/models`` immediately — no proxy restart. Enforcing the
    acknowledgement is the UI's job; this layer only supplies the facts.
    """
    raw = _read_raw()
    toggles = _read_state(raw)
    gates = _read_gates(raw)
    overrides = _read_overrides(raw)
    out = []
    for entry in _effective_registry(_read_discovery(raw)["ids"], overrides):
        model_id = entry["id"]
        row = dict(entry)
        row["alias"] = model_alias(model_id)
        # What /v1/models actually advertises: the alias plus Claude Code's
        # [1m] marker. Routing accepts both spellings.
        row["picker_id"] = picker_alias(model_id)
        row["enabled"] = toggles.get(model_id, entry["default_enabled"])
        row["is_stale"] = (
            advisory_is_stale(entry["checked_at"], entry["review_by"])
            if entry["advisory_note"] else False
        )
        # The last intake-probe report, when one ran ({} otherwise), and the
        # recorded metadata override (report excluded) so the dashboard can
        # prefill its editor. Curated ids never carry either — their facts
        # live in the code row.
        recorded = overrides.get(model_id, {})
        row["intake"] = recorded.get("intake") or {}
        row["override"] = {field: value for field, value in recorded.items()
                           if field != "intake"}
        row.update(gate_observation(model_id, gates=gates))
        out.append(row)
    return out


def model_enabled(model_id):
    return _read_state().get(model_id, default_enabled(model_id))


def set_model_enabled(model_id, enabled):
    """Persist one exposure toggle. Raises ValueError for an unregistered id so
    a dashboard typo cannot silently write a row nothing reads."""
    if model_id not in _valid_ids():
        raise ValueError("unknown opencode model: %r" % (model_id,))
    with _STATE_LOCK:
        toggles = _read_state()
        toggles[model_id] = bool(enabled)
        _write_state(toggles)
    return list_models()


def enabled_picker_models():
    """[(picker id, display_name), ...] for the models currently exposed --
    the picker id carries Claude Code's ``[1m]`` window marker (see
    ``picker_alias``)."""
    return [(entry["picker_id"], entry["display_name"])
            for entry in list_models() if entry["enabled"]]


def model_override(model_id):
    """The recorded override for one model ({} when none)."""
    return _read_overrides().get(model_id, {})


def set_model_override(model_id, updates):
    """Merge dashboard/intake-entered metadata for a DISCOVERED model.

    ``updates`` maps field -> value; a value of ``None`` removes that field.
    Allowed fields: context_window, compact_default, volatile_gate,
    display_name, pricing, intake. Values are validated by the same rules as
    the read path, so a
    write that survives is a write that resolves. Curated ids are refused:
    their facts are hand-annotated code, and a second source of truth for
    the same fact is how disclosures rot."""
    if model_id in _MODEL_BY_ID:
        raise ValueError(
            "curated model metadata lives in backends/opencode.py: %r"
            % (model_id,))
    if model_id not in _valid_ids():
        raise ValueError("unknown opencode model: %r" % (model_id,))
    if not isinstance(updates, dict):
        raise ValueError("updates must be a dict")
    unknown = set(updates) - set(
        ("context_window", "compact_default", "volatile_gate",
         "display_name", "pricing", "intake"))
    if unknown:
        raise ValueError("unknown override fields: %s" % sorted(unknown))
    with _STATE_LOCK:
        overrides = _read_overrides()
        entry = dict(overrides.get(model_id, {}))
        for field, value in updates.items():
            if value is None:
                entry.pop(field, None)
            else:
                entry[field] = value
        cleaned = _clean_override(entry)
        # A field the caller tried to SET that did not survive validation is
        # a caller mistake, not a preference: surface it rather than writing
        # a no-op that reads back differently than it was sent.
        for field, value in updates.items():
            if value is not None and field not in cleaned:
                raise ValueError("invalid value for %s" % field)
        if cleaned:
            overrides[model_id] = cleaned
        else:
            overrides.pop(model_id, None)
        _write_state(_read_state(), overrides=overrides)
    return model_override(model_id)


def pricing_override(model_id):
    """Operator-entered unit prices (USD per 1M tokens) for a model outside
    the ledger's hand-priced table, or None. Complete rows only — the ledger
    must never price with a partial guess."""
    row = _read_overrides().get(model_id, {}).get("pricing")
    if not isinstance(row, dict) or len(row) != 3:
        return None
    return dict(row)


def record_gate_observation(model_id, status, message="", url="", now=None):
    """Persist one gate observation, preserving the exposure toggles alongside
    it. Credential material is stripped; nothing else is, because the upstream's
    own wording is the whole point of storing it."""
    if status not in (GATE_GATED, GATE_CLEAR, GATE_UNKNOWN):
        raise ValueError("unknown gate status: %r" % (status,))
    observation = {
        "gate_status": status,
        "gate_message_upstream": redact_secrets_only(message)[:2000],
        "gate_url": redact_secrets_only(url)[:500],
        "observed_at": float(time.time() if now is None else now),
    }
    with _STATE_LOCK:
        gates = _read_gates()
        gates[model_id] = observation
        _write_state(_read_state(), gates)
    return observation


# ---------------------------------------------------------------------------
# Background credential consumers (pool contract §6.1)
# ---------------------------------------------------------------------------
#
# ``probe_model_gate`` and ``refresh_discovery`` are the two callers that spend
# a credential without a request behind them. Their call sites (in
# ``backends/dashboard.py``) hand them the legacy single-key provider, and they
# keep doing exactly that: the pool arrives HERE instead, once, so that adding
# the next background call site cannot reopen the hole, and so the fallback
# policy lives in one file rather than two.

BACKGROUND_PURPOSE_PROBE = "a model gate probe"
BACKGROUND_PURPOSE_DISCOVERY = "a model discovery refresh"

_BACKGROUND_POOL_PROVIDER = None


def set_background_pool_provider(provider):
    """Install (or clear, with ``None``) the seam by which background consumers
    reach the OpenCode account pool.

    A CALLABLE, not a pool. ``proxy.OPENCODE_POOL`` is rebindable and the
    request path re-reads it — and its ``pool_enabled``/``pool_active`` gates —
    on every turn; storing the object here would freeze whatever existed at
    import time and let the two paths drift apart again, which is the exact
    divergence this entrance exists to close. The proxy installs its own
    ``_opencode_active_pool``, so "which pool is active" has one answer.
    """
    global _BACKGROUND_POOL_PROVIDER
    _BACKGROUND_POOL_PROVIDER = provider


def _background_pool():
    """The pool a background consumer should draw from, or ``None`` for the
    legacy single-key path.

    ``None`` is the rollback branch and it is total: no provider installed, a
    provider answering ``None`` (no pool, or one switched off), a provider that
    raises, or an object that does not carry the background entrance at all. In
    every one of those the caller uses the provider it was handed and behaves
    exactly as it did before the pool existed.
    """
    provider = _BACKGROUND_POOL_PROVIDER
    if provider is None:
        return None
    try:
        pool = provider()
    except Exception:
        # A pool that cannot say whether it is on is not on. Guessing "yes"
        # here would take the background consumers off the only credential
        # they are still certain of.
        return None
    if pool is None:
        return None
    if not callable(getattr(pool, "background_credentials", None)):
        return None
    return pool


class _BackgroundWalk:
    """One background consumer's pass over the credentials it may spend.

    Iterating yields ``(auth_slice, report_auth_failure)``: the headers for one
    attempt, and the callable that charges a 401 to the account behind them —
    ``None`` on the legacy path, which has no account axis to charge.

    Consumed lazily and abandoned at the first usable answer, because each step
    re-reads the pool's state: an account retired by the step before, or cooled
    by another thread meanwhile, is gone by the next one.

    The walk also remembers WHO answered, because the end of the iterator does
    not mean the accounts are exhausted — see ``every_account_answered``.
    """

    def __init__(self, purpose, auth_provider):
        self.purpose = purpose
        self.auth_provider = auth_provider
        self.pool = _background_pool()
        self.answered = set()

    def __iter__(self):
        pool = self.pool
        if pool is None:
            auth = ((self.auth_provider.get() or {})
                    if self.auth_provider is not None else {})
            # Raises OpencodeAuthError for a provider with no key — the same
            # failure, from the same place, as before the pool existed.
            yield _probe_auth_slice(auth), None
            return
        for handle in pool.background_credentials(self.purpose):
            try:
                slice_ = _probe_auth_slice(handle.get())
            except Exception:
                # A ``StaleCredential`` (the key was removed or rotated out
                # from under the handle) or an unusable header shape. That is a
                # fact about this account, but it is not a 401 the upstream
                # issued, so it retires nothing: take the next account. It is
                # also not an ANSWER, which is why it is not recorded below.
                continue
            yield slice_, self._reporter(handle)

    def _reporter(self, handle):
        """The account-scoped 401 recorder for ONE yielded handle.

        Swallows the pool's own failure: a pool that cannot write its state has
        already said so in its log line, and letting that end a pass which
        still has accounts left to try would put the tenant conclusion back on
        one account. The account is counted as having ANSWERED either way —
        what it said is what matters here, not whether the pool could write it
        down.
        """
        def report():
            self.answered.add(getattr(handle, "account_id", None) or id(handle))
            try:
                self.pool.report_background_auth_failure(handle, self.purpose)
            except Exception:
                pass
        return report

    def every_account_answered(self):
        """Whether every account the pool KNOWS ABOUT answered this walk with
        an account-scoped refusal — the one condition under which a background
        consumer may conclude anything about the tenant.

        The iterator running out is not that condition, and reading it as
        though it were is the original defect moved one step later. The pool
        withholds accounts on purpose: a retired one, a cooling one, and one
        whose cooldown has merely EXPIRED (its single recovery attempt belongs
        to a real request, not to a probe). A withheld account never answered,
        so a walk that ended because everything left was withheld has heard
        from one key and must conclude nothing — exactly like an empty walk.

        ``account_views`` (pool contract §9.3) is the roll call: every account
        the store knows, offered or not. If it cannot be read, the walk cannot
        be shown to be complete, and an unprovable conclusion is not drawn.
        """
        if not self.answered or self.pool is None:
            return False
        try:
            known = {view.account_id for view in self.pool.account_views()}
        except Exception:
            return False
        known.discard(None)
        if not known:
            return False
        # Subset, not equality: an account removed from the store mid-walk is
        # one fewer voice to hear from, not a reason to withhold a conclusion
        # every remaining account supports.
        return known <= self.answered


def _is_account_auth_refusal(status_code, body):
    """Whether one refusal is about the ACCOUNT's key rather than the tenant.

    The pool's own vocabulary, not a second opinion: a background 401 has to
    mean exactly what a request-path 401 means, or the two paths will disagree
    about which key is dead. A region gate and a 5xx classify as tenant/load
    here and therefore end the walk instead of retiring a healthy key.
    """
    return classify_upstream_failure(status_code, body) is \
        FailureKind.ACCOUNT_AUTH


def _record_probe_verdict(model_id, status_code, body, now=None):
    """Turn one probe response into the recorded gate observation.

    Unchanged by the pool: whatever this said about a response before, it says
    now. The pool decides WHICH credential asked and how many asked; it does
    not get a vote on what the answer means.
    """
    if is_region_error(body):
        return record_gate_observation(
            model_id, GATE_GATED, message=_upstream_message(body) or body,
            url=region_opt_in_url(body), now=now)
    if status_code and status_code < 400:
        return record_gate_observation(model_id, GATE_CLEAR, now=now)
    if status_code in (400, 404, 409, 413, 422, 429):
        # The gateway engaged with the request, so the model is reachable for
        # this account; the complaint is about the probe body or the quota.
        return record_gate_observation(model_id, GATE_CLEAR, now=now)
    return record_gate_observation(
        model_id, GATE_UNKNOWN,
        message=_upstream_message(body) or ("HTTP %s" % status_code), now=now)


def probe_model_gate(model_id, auth_provider, http=None, now=None):
    """Ask the gateway, with the cheapest possible real request, whether one
    model is reachable — and record what it said.

    Model-agnostic by construction: nothing here knows which models are
    restricted. If a region lock (or any other refusal the upstream words the
    same way) appears on a different model tomorrow, this catches it with no
    code and no table change.

    A refusal is recorded verbatim so the dashboard can show the upstream's own
    sentence and its opt-in link. A 200 (or an ordinary request-level rejection,
    which still proves the model is reachable) records ``clear``. Anything that
    tells us nothing about the model — a bad key, a server fault, a dead socket
    — records ``unknown`` rather than inventing an all-clear.

    A rejected KEY is not a verdict on the model. When an account pool is
    active the probe walks it (``_background_attempts``) and a 401 only charges
    that account: the walk moves to the next one, and the gate is written from
    the first account that actually answered about the tenant. One stale
    rollback key demoting a tenant whose healthy keys sat untried is the
    measured defect this closes. Only when EVERY account has answered 401 does
    the refusal become a statement about the tenant — and then it records
    exactly what a single 401 recorded before.

    With nothing eligible to ask, nothing is written: "we had no credential to
    test the tenant with" is not "the tenant is unavailable", so the recorded
    observation stays as it was and the next pass tries again.

    ``http`` is injectable so this is testable without touching the network.
    """
    payload = {
        "model": upstream_model_id(model_id),
        # 16 tokens, not 1: muse rejects a 1-token budget outright with a 400
        # (measured 2026-08-20 — a thinking-by-default model cannot emit
        # anything in one token), and a validation 400 recorded as "clear"
        # could mask a congestion 503 the probe exists to notice. A 16-token
        # probe answers 200 healthy / 503 congested / 403 geo-gated with no
        # ambiguity, for the same fraction of a cent.
        "messages": [{"role": "user", "content": "."}],
        "max_tokens": 16,
        "stream": False,
    }
    poster = http if http is not None else client
    walk = _BackgroundWalk(BACKGROUND_PURPOSE_PROBE, auth_provider)
    rejected = None
    for slice_, report_auth_failure in walk:
        headers = request_headers_for(slice_)
        headers["Accept"] = "application/json"
        try:
            resp = poster.post(
                OPENCODE_BASE_URL.rstrip("/") + CHAT_COMPLETIONS_PATH,
                headers=headers, json=payload)
        except httpx.HTTPError as e:
            # A dead socket is not the account's fault and trying the next key
            # down the same wire proves nothing: record it as it always was.
            return record_gate_observation(
                model_id, GATE_UNKNOWN,
                message="probe failed: %s" % type(e).__name__, now=now)

        status_code = getattr(resp, "status_code", 0)
        body = ""
        try:
            body = resp.text if isinstance(resp.text, str) else ""
        except Exception:
            body = ""
        body = body[:4000]

        if (report_auth_failure is not None
                and _is_account_auth_refusal(status_code, body)):
            report_auth_failure()
            # Kept, not recorded: it becomes the tenant's verdict only if no
            # account is left to answer differently.
            rejected = (status_code, body)
            continue
        return _record_probe_verdict(model_id, status_code, body, now)

    if rejected is not None and walk.every_account_answered():
        return _record_probe_verdict(model_id, rejected[0], rejected[1], now)
    # Nothing answered at all, or not everything did: either way no credential
    # licensed a statement about the tenant, so nothing is written and the
    # caller reads back the observation that was already there.
    return gate_observation(model_id)


def _upstream_message(body):
    message, _code = _openai_error_detail(body)
    return message or ""


def _note_gate_from_traffic(model_id, status, message="", url="", now=None):
    """Fold what a live request just proved into the same observation the
    manual probe writes — without turning the request path into a per-request
    disk writer: a write happens only when the recorded status would CHANGE.

    A region refusal is folded for ANY model (it is the exact upstream
    sentence the probe exists to capture). A success — and a congestion-style
    unknown (5xx) — is folded only for ``volatile_gate`` rows: elsewhere the
    recorded gate means a durable workspace state, and letting a transient
    5xx erase a real "clear" observation would flap it.

    Freshness (``observed_at`` advancing while the status stays the same) is
    the background prober's job, not this function's.

    Never raises: gate bookkeeping must not be able to kill a live stream.
    """
    try:
        if status != GATE_GATED and not _is_volatile(model_id):
            return
        if gate_observation(model_id)["gate_status"] == status:
            return
        record_gate_observation(model_id, status, message=message, url=url,
                                now=now)
    except Exception:
        pass


def _is_volatile(model_id, raw=None):
    """Whether this model's availability is re-decided per request: the
    curated row's flag, or the recorded override for a discovered id."""
    entry = _MODEL_BY_ID.get(model_id)
    if entry is not None:
        return bool(entry.get("volatile_gate"))
    return bool(_read_overrides(raw).get(model_id, {}).get("volatile_gate"))


# -- background re-probe for volatile gates ----------------------------------
#
# A ``volatile_gate`` model's availability can flip while the bridge is idle
# (the VPN drops, the VPN comes back), so its dashboard LED needs observations
# that nobody clicked for. One probe is ~a dozen tokens against the cheapest
# model on the plan — the freshness is worth strictly more than the fraction
# of a cent it costs. Only ENABLED volatile rows are probed: a lane the
# operator has not exposed gets no background spend.

GATE_REFRESH_DEFAULT_S = 300.0


def gate_refresh_interval_s():
    """Seconds between background re-probes; 0 disables the thread entirely.
    Read per call so tests (and the operator) can steer it via the env."""
    raw = os.environ.get("OPENCODE_GATE_REFRESH_S", "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return GATE_REFRESH_DEFAULT_S
    return max(0.0, value)


def refresh_volatile_gates(auth_provider):
    """One pass: probe every enabled volatile-gate model — curated rows and
    discovered rows whose override set the flag. Returns the ids probed.
    Missing key = nothing to probe (it applies to every model), any other
    per-model failure is already recorded as ``unknown`` by the probe."""
    probed = []
    for entry in _effective_registry():
        if not entry.get("volatile_gate"):
            continue
        model_id = entry["id"]
        if not model_enabled(model_id):
            continue
        try:
            probe_model_gate(model_id, auth_provider)
        except OpencodeAuthError:
            return probed
        except Exception:
            continue
        probed.append(model_id)
    return probed


def start_gate_refresh_thread(auth_provider):
    """Start the daemon that keeps volatile-gate observations fresh, or return
    None when the interval knob disables it. Mirrors
    ``model_health.start_refresh_thread``: importing this module never starts
    it; the proxy opts in at startup."""
    if gate_refresh_interval_s() <= 0:
        return None

    def _loop():
        while True:
            try:
                refresh_volatile_gates(auth_provider)
            except Exception:
                pass
            time.sleep(gate_refresh_interval_s() or GATE_REFRESH_DEFAULT_S)

    thread = threading.Thread(target=_loop, name="opencode-gate-refresh",
                              daemon=True)
    thread.start()
    return thread


# ---------------------------------------------------------------------------
# Production position (dashboard-seated tenant)
# ---------------------------------------------------------------------------
#
# The roster's production-worker position is named in agents/skills by its
# canonical model id. Seating a different tenant from the dashboard makes the
# bridge serve that tenant for requests naming the canonical id — instantly,
# with no agent-file edit, no session restart, and no git propagation. The
# owner asked for exactly this indirection (2026-08-20) to trial muse in the
# deepseek position. The swap is visible, never silent: stats/logs show
# requested -> effective, and the seat is a dashboard control.

PRODUCTION_POSITION_ID = "deepseek-flash"
_PRODUCTION_POSITION = "production"

# A volatile-gate tenant whose observation is not fresh-clear must NOT be
# served: a spawn dying on a country gate the dashboard already knows about
# would be an unforced failure. The canonical model serves instead.
POSITION_REASON_TENANT = "position"
POSITION_REASON_GATE = "tenant-gate"

# The retry ladder for a turn SERVED BY a seated tenant: short on purpose.
# The full RETRY_ATTEMPTS budget exists for turns with nowhere else to go; a
# position turn has a standby canonical model, so after ~15s of backoff the
# caller retreats to it rather than waiting out a congestion storm (503 storms
# of 2-7+ minutes measured on the muse lane, 2026-08-20).
POSITION_TENANT_RETRY_ATTEMPTS = 6

# Upstream failures on the seated tenant that the canonical model can be
# expected to survive: congestion/faults, and tenant-scoped refusals (a
# region gate, a tenant 404). Key-wide failures (401) and caller mistakes
# (400) would just recur, so they surface as-is.
#
# 429 is deliberately ABSENT: it is the account axis's signal, not the
# model's. While it sat here, a 429 raised after the account axis had spent
# every account was consumed again by the outer position retreat, which
# recorded a canonical affinity — an empty wallet silently changed the model
# for every later turn of that conversation. The retreat now decides on the
# failure's CATEGORY (see ``opencode_position_should_retreat`` in proxy.py);
# this set is the fallback for errors that never reached the HTTP boundary
# and therefore carry no category at all.
POSITION_RETREAT_STATUSES = frozenset((403, 404, 500, 502, 503, 504, 529))


def production_tenant(raw=None):
    """The model seated in the production position; the canonical model when
    no seat (or an invalid one) is recorded."""
    seated = _read_positions(raw).get(_PRODUCTION_POSITION)
    return seated or PRODUCTION_POSITION_ID


def set_production_tenant(model_id):
    """Seat a model in the production position — curated or discovered.

    Only an id whose exposure is currently ON may be seated (the disclosure
    acknowledgement lives on the exposure toggle, so an unexposed tenant would
    dodge its own ack). Returns the recorded tenant."""
    if model_id not in _valid_ids():
        raise ValueError("unknown opencode model: %r" % (model_id,))
    if model_id != PRODUCTION_POSITION_ID and not model_enabled(model_id):
        raise ValueError("tenant is not exposed: %r" % (model_id,))
    with _STATE_LOCK:
        positions = _read_positions()
        if model_id == PRODUCTION_POSITION_ID:
            positions.pop(_PRODUCTION_POSITION, None)
        else:
            positions[_PRODUCTION_POSITION] = model_id
        _write_state(_read_state(), positions=positions)
    return production_tenant()


def _gate_is_fresh_clear(model_id, now=None):
    obs = gate_observation(model_id)
    if obs["gate_status"] != GATE_CLEAR:
        return False
    now = time.time() if now is None else float(now)
    stale_after = max(3 * (gate_refresh_interval_s() or GATE_REFRESH_DEFAULT_S),
                      900.0)
    return obs["observed_at"] > 0 and (now - obs["observed_at"]) <= stale_after


def position_serving(now=None):
    """(model_id, reason) the production position resolves to right now.

    reason: "" — no seat, canonical serves; POSITION_REASON_TENANT — the
    seated tenant serves; POSITION_REASON_GATE — a tenant is seated but its
    volatile gate is not fresh-clear, so the canonical model serves. The same
    freshness rule as the dashboard LED: a stale green is treated as not
    green."""
    tenant = production_tenant()
    if tenant == PRODUCTION_POSITION_ID:
        return PRODUCTION_POSITION_ID, ""
    if _is_volatile(tenant) and not _gate_is_fresh_clear(tenant, now=now):
        return PRODUCTION_POSITION_ID, POSITION_REASON_GATE
    return tenant, POSITION_REASON_TENANT


# -- position affinity (cache-preserving stickiness, owner 2026-08-20) --------
#
# Prompt caches live per upstream model, so a conversation that flip-flops
# between the tenant and the canonical model pays a cold prefill on every
# flip. Rule: a conversation FOLLOWS THE MODEL THAT LAST SERVED IT and moves
# only when forced (its model refuses / is unseated) — and after a forced
# move it stays where it landed instead of bouncing back. In-memory only: a
# proxy restart forgets the map, costing at most one cold prefill per live
# conversation, which is exactly what the restart cost anyway.

POSITION_REASON_STICKY = "sticky"

POSITION_AFFINITY_TTL_S = 3600.0
_POSITION_AFFINITY_MAX = 512
_AFFINITY_LOCK = threading.Lock()
_position_affinity = {}  # key -> [model_id, last_at]


def conversation_key(body):
    """Stable per-conversation key: hash of the cache-relevant prefix (system
    head + first user message head). Turns of one worker conversation share
    it; different contracts differ. A collision merely co-routes two
    identical prefixes — harmless. "" when the body yields nothing hashable
    (callers must treat "" as no affinity)."""
    try:
        system = body.get("system")
        if isinstance(system, list):
            system = "".join(b.get("text") or "" for b in system
                             if isinstance(b, dict))
        system = system if isinstance(system, str) else ""
        first = ""
        for message in body.get("messages") or []:
            if not (isinstance(message, dict) and message.get("role") == "user"):
                continue
            content = message.get("content")
            if isinstance(content, str):
                first = content
            elif isinstance(content, list):
                first = "".join(
                    b.get("text") or "" for b in content
                    if isinstance(b, dict) and b.get("type") == "text")
            break
        if not (system or first):
            return ""
        raw = (system[:2000] + "\x00" + first[:2000]).encode("utf-8", "replace")
        return hashlib.sha256(raw).hexdigest()
    except Exception:
        return ""


def position_affinity_get(key, now=None):
    """The model that last served this conversation, or None."""
    if not key:
        return None
    now = time.time() if now is None else float(now)
    with _AFFINITY_LOCK:
        entry = _position_affinity.get(key)
        if entry is None or now - entry[1] > POSITION_AFFINITY_TTL_S:
            _position_affinity.pop(key, None)
            return None
        return entry[0]


def position_affinity_set(key, model_id, now=None):
    """Record who served this conversation. Bounded by TTL and entry count."""
    if not key:
        return
    now = time.time() if now is None else float(now)
    with _AFFINITY_LOCK:
        _position_affinity[key] = [model_id, now]
        if len(_position_affinity) > _POSITION_AFFINITY_MAX:
            floor = now - POSITION_AFFINITY_TTL_S
            for k in [k for k, v in _position_affinity.items() if v[1] < floor]:
                _position_affinity.pop(k, None)
            while len(_position_affinity) > _POSITION_AFFINITY_MAX:
                _position_affinity.pop(
                    min(_position_affinity, key=lambda k: _position_affinity[k][1]))


def position_serving_for(sticky, now=None):
    """``position_serving`` with last-served affinity folded in.

    A conversation the canonical model has already served stays there even
    while a tenant is seated (a mid-conversation "upgrade" would pay a cold
    prefill for zero cache gain); a conversation the seated tenant served
    keeps riding it through the normal gate check. A sticky record naming a
    model that is neither the canonical nor the current seat (the owner
    reseated) is ignored — an explicit reseat outranks cache locality."""
    if sticky == PRODUCTION_POSITION_ID:
        tenant = production_tenant()
        if tenant != PRODUCTION_POSITION_ID:
            return PRODUCTION_POSITION_ID, POSITION_REASON_STICKY
        return PRODUCTION_POSITION_ID, ""
    return position_serving(now=now)


# ---------------------------------------------------------------------------
# Gateway model discovery
# ---------------------------------------------------------------------------

# Beyond this the cached id list is announced as old. It is never *discarded*
# on age: a stale list still routes, and a blank list would silently retire
# models the gateway still serves.
DISCOVERY_MAX_AGE_S = 24 * 3600


def discovery_status(now=None):
    """What the dashboard needs to decide whether to offer a refresh."""
    cached = _read_discovery()
    at = cached["observed_at"]
    now = time.time() if now is None else float(now)
    return {
        "count": len(cached["ids"]),
        "observed_at": at,
        "stale": at <= 0 or (now - at) > DISCOVERY_MAX_AGE_S,
    }


def _parse_model_ids(payload):
    """``GET /models`` -> sorted ids. Measured 2026-08-07: rows carry only
    id/object/created/owned_by, so the id is all there is to take."""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, list):
        return []
    out = set()
    for row in data:
        model_id = row.get("id") if isinstance(row, dict) else None
        if isinstance(model_id, str) and model_id.strip() and len(model_id) <= 64:
            out.add(model_id.strip())
    return sorted(out)


def refresh_discovery(auth_provider, http=None, now=None):
    """Re-read the gateway's own model list and cache the ids.

    A new gateway model therefore reaches the dashboard — and, once the operator
    ticks it, the picker — with no code change at all.

    Never called from the request path: ``/v1/messages`` must not depend on a
    second network round trip. ``http`` is injectable so this is testable
    without touching the network.

    Fail-open by construction: any failure raises and leaves the previous cache
    exactly as it was. Emptying it would retire live models on one bad response.

    Walks the account pool when one is active, on the same rule as the gate
    probe: a 401 is charged to that account and the next one is tried, and the
    refusal is only raised once every account has answered the same way. With
    nothing eligible to ask, the cached list is returned untouched — one
    account short of a credential is not a reason to declare the gateway's
    model list unknown.
    """
    getter = http if http is not None else client
    walk = _BackgroundWalk(BACKGROUND_PURPOSE_DISCOVERY, auth_provider)
    rejection = None
    for slice_, report_auth_failure in walk:
        headers = dict(BASE_HEADERS)
        headers["Accept"] = "application/json"
        headers.update(slice_)
        try:
            resp = getter.get(OPENCODE_BASE_URL.rstrip("/") + MODELS_PATH,
                              headers=headers)
        except httpx.HTTPError as e:
            raise OpencodeError(502, "%s model list unreachable: %s"
                                % (_LABEL, type(e).__name__))
        status_code = getattr(resp, "status_code", 0)
        try:
            body = resp.text if isinstance(resp.text, str) else ""
        except Exception:
            body = ""
        if not status_code or status_code >= 400:
            status = status_code or 502
            # The model-list call spends the same credential as a turn does, so
            # its refusals carry the same evidence; a 429 here is an account
            # signal.
            kind, rule = classify_upstream_failure_detail(status, body)
            error = OpencodeError(status, safe_error_message(status, body),
                                  kind=kind,
                                  retry_after_s=refine_retry_after_s(
                                      getattr(resp, "headers", None), body),
                                  rule=rule, excerpt=failure_excerpt(body))
            if (report_auth_failure is not None
                    and kind is FailureKind.ACCOUNT_AUTH):
                report_auth_failure()
                rejection = error
                continue
            raise error
        try:
            payload = json.loads(body)
        except ValueError:
            raise OpencodeError(502, "%s model list was not JSON" % _LABEL)
        ids = _parse_model_ids(payload)
        if not ids:
            raise OpencodeError(502, "%s model list was empty" % _LABEL)
        with _STATE_LOCK:
            _write_state(_read_state(), _read_gates(),
                         {"ids": ids,
                          "observed_at": float(
                              time.time() if now is None else now)})
        return discovery_status(now=now)

    if rejection is not None and walk.every_account_answered():
        # Every account the pool knows about was asked and rejected: now the
        # refusal is the gateway's answer rather than one key's.
        raise rejection
    # Nothing was asked, or some account was never asked. The cache is left
    # exactly as it is and the next refresh tries again — the pool has already
    # logged what it had to offer.
    return discovery_status(now=now)


# ---------------------------------------------------------------------------
# Model / effort resolution
# ---------------------------------------------------------------------------

# Effort-suffix spelling in model names ("claude-opencode-deepseek-v4-flash-high").
# Order matters: longer suffixes first.
EFFORT_SUFFIXES = [
    ("-xhigh", "xhigh"),
    ("-high", "high"),
    ("-medium", "medium"),
    ("-minimal", "minimal"),
    ("-low", "low"),
    ("-max", "max"),
]

# Claude Code sends its Effort slider as output_config.effort.
OC_EFFORT_MAP = {
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
    "minimal": "minimal",
    "none": "minimal",
}

# Models served over the Responses API wire instead of chat/completions.
# Measured 2026-08-21: chat/completions drops every reasoning-effort spelling,
# while /responses carries ``reasoning:{effort}`` for real (muse native 5
# levels, minimal vs xhigh non-overlapping 2x). OPENCODE_RESPONSES_WIRE
# steers without a code change: "off" falls everything back to the chat wire,
# a comma list replaces the set.
_RESPONSES_WIRE_DEFAULT = frozenset((
    "muse-spark-1.2-contributor", "muse-spark-1.3-contributor",
))
_RESPONSES_WIRE_ENV = "OPENCODE_RESPONSES_WIRE"


def responses_wire_models():
    raw = (os.environ.get(_RESPONSES_WIRE_ENV) or "").strip()
    if not raw:
        return _RESPONSES_WIRE_DEFAULT
    if raw.lower() in ("off", "0", "none", "false", "disable", "disabled"):
        return frozenset()
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


def _uses_responses_wire(wire_model):
    return wire_model in responses_wire_models()


def is_opencode_model(model):
    """Router predicate: the ``claude-opencode-`` alias or the internal
    ``opencode-`` spelling, and NOTHING else.

    Bare wire ids are deliberately not matched. The gateway's own model list
    includes ``gpt-5.6-luna`` and ``grok-4.5`` (measured 2026-08-07) — names
    another leg of this bridge already routes. The moment discovery learned
    those ids, a bare-name predicate would hijack that traffic into this leg.
    The prefix is the only thing that says "the operator meant OpenCode".
    """
    if not isinstance(model, str):
        return False
    return any(model.strip().startswith(p) for p in ALIAS_PREFIXES)


def resolve_model(model, oc_effort=None):
    """Alias (+ optional Claude Code Effort slider value) -> (wire id, effort).

    Rules:
      * ``claude-opencode-`` / ``opencode-`` prefixes are stripped.
      * An exact known wire id (curated table or discovery cache) wins outright,
        so a model whose own name ends in something suffix-shaped is never
        re-cut.
      * Otherwise: name-suffix effort > output_config.effort > DEFAULT_EFFORT,
        and the suffix is only cut when what remains is a known id.
      * A prefixed name that matches nothing known passes through verbatim at
        the default effort: naming an alias explicitly must keep working when
        the discovery cache is merely out of date, and an id the gateway really
        does not serve surfaces as its own upstream 404. No suffix is cut off an
        unknown name — mangling it would ask for a model nobody named.
      * Exposure state is deliberately NOT consulted: unchecking a model in the
        dashboard hides it from /v1/models but never breaks an existing spawn.
      * Claude Code's ``[1m]`` window marker (on the advertised picker id) is a
        client-side hint, never part of the wire name: stripped first, any case,
        anywhere in the id.
    """
    m = _1M_MARKER_RE.sub("", model or "").strip()
    had_prefix = False
    for p in ALIAS_PREFIXES:
        if m.startswith(p):
            m = m[len(p):]
            had_prefix = True
            break
    if m in _MODEL_BY_ID:  # curated fast path: no state file read
        return m, _effort_label(None, oc_effort, m)

    known = _valid_ids()
    if m in known:
        return m, _effort_label(None, oc_effort, m)
    for suffix, effort in EFFORT_SUFFIXES:
        if m.endswith(suffix):
            candidate = m[: -len(suffix)]
            if candidate in known:
                return candidate, _effort_label(effort, oc_effort, candidate)
            break
    if had_prefix and m:
        return m, _effort_label(None, oc_effort, m)
    raise ValueError("unknown opencode model: %r" % (model,))


def _effort_label(suffix_effort, oc_effort, wire_model=None):
    """suffix > Effort slider > per-wire default. Responses-wire models fall
    back to xhigh (owner 2026-08-21: a spawn that names nothing rides the top
    level, deepseek Think-Max analog) — putting the default in the LABEL keeps
    the label and the wire in agreement, so stats never show a divergence
    that is really just a default."""
    explicit = suffix_effort or OC_EFFORT_MAP.get(str(oc_effort or "").lower())
    if explicit:
        return explicit
    if wire_model is not None and _uses_responses_wire(wire_model):
        return "xhigh"
    return OC_EFFORT_MAP.get(DEFAULT_EFFORT, "medium")


# Efforts at which the caller is asking for a fast answer, not a reasoned one.
THINKING_OFF_EFFORTS = frozenset(("minimal", "low"))

# Owner decision 2026-08-07 (second pass, overriding the bulk carve-out):
# DeepSeek rides Think Max at EVERY effort tier, bulk included — the Luna
# max-pin economics applied without exception. The cost trade (dollar caps
# burn 3-4x faster on thinking-heavy turns, ~2.3x latency) was presented and
# explicitly accepted; the ledger windows are the re-judgment stream if it
# ever hurts. OPENCODE_THINKING_PARAM=off remains the emergency opt-out.

# The escalation combo is documented (and measured) for DeepSeek only; other
# upstreams get the gateway default rather than an unmeasured knob.
_ESCALATION_MODEL_PREFIX = "deepseek"

# One env knob, no restart needed at the call site: if a future gateway build
# starts rejecting the field, ``OPENCODE_THINKING_PARAM=off`` disarms it without
# a code change.
_THINKING_PARAM_ENV = "OPENCODE_THINKING_PARAM"


def reasoning_params(wire_model, effort):
    """Effort -> upstream reasoning/thinking parameters.

    A3, RESOLVED by live probes 2026-08-07. Measured findings:

      * ``thinking: {"type": "disabled"}`` — accepted by all four probed
        families and observed to work on deepseek-v4-flash (0 reasoning tokens)
        and kimi-k3 (reasoning field gone, completion 863 -> 319). Sent for the
        low tiers on every model.
      * DeepSeek's documented escalation (api-docs.deepseek.com thinking_mode):
        ``reasoning_effort`` at the TOP LEVEL of the body **together with**
        ``thinking: {"type": "enabled"}``. Measured on the Go gateway with a
        hard-problem oracle, N=5 vs N=5: baseline 1890-3299 reasoning tokens vs
        the max combo 3599-10908 — non-overlapping ranges, ~2.4x mean thinking
        budget. Either field ALONE is inert (the earlier "no selector" verdict
        was a probe-design flaw: the documented combination was never sent).
        The gateway default (no params) is documented and observed to be Think
        High; per the owner's 2026-08-07 max-pin decision every thinking tier
        now buys Max outright instead of restating High.
      * The escalation combo is gated to the deepseek family: other upstreams
        accepted the fields without a 400 but no effect was measured there, and
        a parameter that changes nothing is a false claim in the request log.
      * A ``deepseek-v4-flash:max`` model-id variant is rejected upstream (401
        ModelError) — the tier rides the body, not the model name.
    """
    if os.environ.get(_THINKING_PARAM_ENV, "").strip().lower() == "off":
        return {}
    if str(wire_model or "").startswith(_ESCALATION_MODEL_PREFIX):
        return {"reasoning_effort": "max", "thinking": {"type": "enabled"}}
    if str(effort or "").strip().lower() in THINKING_OFF_EFFORTS:
        return {"thinking": {"type": "disabled"}}
    return {}


# Measurement opt-out of the DeepSeek Think-Max pin (2026-10-20, owner-approved
# for the 1017 High-vs-Max bench): a line exactly THINK_HIGH_MARKER in the first
# user message sends no tier params, so the gateway default (Think High)
# applies. A dedicated marker rather than the effort marker, so no existing
# spawn that already carries an effort marker changes tier.
THINK_HIGH_MARKER = "<codex-bridge-deepseek-think:high>"


def _first_user_texts(body):
    messages = body.get("messages") if isinstance(body, dict) else None
    if not isinstance(messages, list) or not messages:
        return None
    first = messages[0]
    if not isinstance(first, dict) or first.get("role") != "user":
        return None
    content = first.get("content")
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [b.get("text") for b in content
                if isinstance(b, dict) and b.get("type") == "text"
                and isinstance(b.get("text"), str)]
    return None


def think_override(body):
    """``"high"`` when the first user message carries THINK_HIGH_MARKER."""
    for text in _first_user_texts(body) or ():
        if THINK_HIGH_MARKER in text.splitlines():
            return "high"
    return None


def strip_think_marker(body):
    """``(body, override)``: the marker line removed from a copy, or the body as is."""
    if think_override(body) is None:
        return body, None

    def strip(text):
        return "\n".join(l for l in text.splitlines() if l != THINK_HIGH_MARKER)

    first = dict(body["messages"][0])
    if isinstance(first["content"], str):
        first["content"] = strip(first["content"])
    else:
        first["content"] = [
            dict(b, text=strip(b["text"]))
            if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
            else b
            for b in first["content"]]
    out = dict(body)
    out["messages"] = [first] + list(body["messages"][1:])
    return out, "high"


def _tier_params(wire_model, effort, think):
    """``reasoning_params`` unless the think marker opted this DeepSeek turn out."""
    if think == "high" and str(wire_model or "").startswith(_ESCALATION_MODEL_PREFIX):
        return {}
    return reasoning_params(wire_model, effort)


def wire_effort(wire_model, effort):
    """The reasoning tier the upstream body actually carries, for stats/logs.

    Derived FROM the same functions that build the wire so display can never
    drift from it. Diverges from ``effort`` exactly where the bridge
    overrides the caller — the DeepSeek Think-Max pin, and the responses-wire
    native-level mapping (max -> xhigh). When no steering param is sent
    (kill switch, non-deepseek mid+ tiers) the requested label is returned
    unchanged: the gateway default governs there, and inventing a label for
    it would be a new lie in the other direction.
    """
    if _uses_responses_wire(wire_model):
        level = opencode_responses.reasoning_level(effort)
        return level or effort
    params = reasoning_params(wire_model, effort)
    override = params.get("reasoning_effort")
    return str(override) if override else effort


# ---------------------------------------------------------------------------
# Anthropic -> OpenAI chat/completions request conversion
# ---------------------------------------------------------------------------

# Claude Code's system-prompt identity sentence. Replaced with a neutral line so
# a non-Anthropic model neither misreports as Claude nor gets confused by a
# wrong self-identity (same chokepoint as the antigravity leg).
CLAUDE_CODE_IDENTITY = "You are Claude Code, Anthropic's official CLI for Claude."
NEUTRAL_IDENTITY = (
    "You are the coding agent powering this developer CLI. "
    "Do not claim to be Claude or to be made by Anthropic."
)


def flatten_system(system):
    if system is None:
        return ""
    if isinstance(system, str):
        return system
    parts = []
    for b in system or []:
        if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
            parts.append(b["text"])
    return "\n\n".join(parts)


def build_system_message(system):
    text = flatten_system(prompt_ledger.without_billing(system))
    if not text:
        return None
    return {"role": "system", "content": text.replace(CLAUDE_CODE_IDENTITY, NEUTRAL_IDENTITY)}


# The Console Go validator checks every ``pattern`` against JSON Schema's
# ``format: "regex"`` and refuses the WHOLE tool when one does not compile in
# its dialect. Claude Code's Artifact tool carries ``"^[^\\0]*$"`` (a NUL
# character class, legal in Python and JS), and the gateway answers
#   Invalid schema for function 'Artifact': "^[^\\0]*$" is not a "regex"
# — or, when that string schema sits inside an array's ``items``, the same
# refusal resurfaces as "... is not valid under any of the schemas listed in
# the 'anyOf' keyword", which is the shape the live 400s took (four consecutive
# requests of a session whose main model was deepseek-flash, 2026-09-18).
# Every request replays the same tool list, so one unsupported regex is a DEAD
# session, not a degraded one.
#
# ``pattern`` is dropped wholesale rather than validated, because the asymmetry
# decides it: a dropped constraint costs a slightly looser argument hint (the
# tool's prose description repeats the format anyway), while one regex this
# gateway happens to reject costs the whole conversation. Everything else the
# harness ships was probed live on this gateway and accepted — anyOf, const,
# enum, format, propertyNames, prefixItems, allOf, integer bounds, nested
# $schema, minLength/maxLength — so nothing else is touched.
_SCHEMA_KEYWORD_DENY = ("pattern",)
# Values under these keys are NAME -> schema maps: the names are data (a tool
# whose argument is literally called "pattern" must survive), the values are
# schemas to keep walking.
_SCHEMA_MAP_KEYS = ("properties", "patternProperties", "$defs", "definitions",
                    "dependentSchemas")
# Values under these keys are instance DATA, not schemas: never walked, so a
# literal {"pattern": ...} sitting in an enum or a default is left alone.
_SCHEMA_DATA_KEYS = ("enum", "const", "default", "examples")


def sanitize_tool_schema(node):
    """Deep copy of a tool's JSON Schema with the keywords this gateway refuses
    removed (see ``_SCHEMA_KEYWORD_DENY``).

    Keyword position is tracked, not guessed: ``{"properties": {"pattern":
    {...}}}`` keeps the property (Grep's first argument is named ``pattern``),
    while ``{"type": "string", "pattern": "..."}`` loses the keyword.
    """
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key in _SCHEMA_KEYWORD_DENY and isinstance(value, str):
                continue
            if key in _SCHEMA_DATA_KEYS:
                out[key] = value
            elif key in _SCHEMA_MAP_KEYS and isinstance(value, dict):
                out[key] = {name: sanitize_tool_schema(sub)
                            for name, sub in value.items()}
            else:
                out[key] = sanitize_tool_schema(value)
        return out
    if isinstance(node, list):
        return [sanitize_tool_schema(v) for v in node]
    return node


def convert_tools(tools):
    """Anthropic tools -> OpenAI ``tools[].function``. Server-side Anthropic
    tools (web_search etc.) carry no input_schema and are dropped, exactly as
    the antigravity leg drops them. Schemas pass through
    ``sanitize_tool_schema`` — a keyword this gateway's validator refuses kills
    every request in the session, not just the tool. Tool search's placeholder
    stub is dropped and loaded deferred tools go last (``tool_search``)."""
    out = []
    for t in tool_search.callable_tools(tools):
        if not isinstance(t, dict) or "input_schema" not in t:
            continue
        schema = t.get("input_schema")
        out.append({
            "type": "function",
            "function": {
                "name": t.get("name") or "tool",
                "description": t.get("description") or "",
                "parameters": (sanitize_tool_schema(schema)
                               if isinstance(schema, dict) else {"type": "object"}),
            },
        })
    return out


def convert_tool_choice(tool_choice):
    """Anthropic tool_choice -> OpenAI tool_choice."""
    if not isinstance(tool_choice, dict):
        return None
    t = tool_choice.get("type")
    if t == "auto":
        return "auto"
    if t == "any":
        return "required"
    if t == "none":
        return "none"
    if t == "tool":
        name = tool_choice.get("name")
        if name:
            return {"type": "function", "function": {"name": name}}
    return None


# Which gateway models take pixels, by wire id.
#
# History, because the fence looks paranoid without it: on 2026-08-08 the
# Console Go gateway deserialized text-only content parts, so one image_url
# anywhere in the replayed history was a hard HTTP 400 ("unknown variant
# image_url, expected text") that bricked the whole conversation — the harness
# resends the history on every request (observed messages[87] deep into a live
# worker session). The fence therefore shipped EMPTY: every model's pixels
# became a text placeholder.
#
# The gateway has since changed. Live proof 2026-09-18 (account oc-a1acdb4a, the
# only one not at its weekly cap): a 240x120 PNG of a red square and a blue
# circle came back 200 with "The image shows a red square on the left and a blue
# circle on the right" — pixels arrive and are read. DeepSeek's own docs match
# (V4.1 Flash GA 2026-09-10 folds vision into the single `deepseek-flash` id;
# jpeg/png/gif/webp, format sniffed from the bytes, not the declared MIME).
#
# The 2026-09-10 intake that recorded image_input=false was a FALSE NEGATIVE: it
# probed with a 1x1 transparent RGBA PNG, which this gateway's decoder refuses
# (".messages[0].image[0]: You have uploaded an unsupported image", reproduced
# twice 2026-09-18) while a 1x1 *RGB* PNG and a 64x64 transparent RGBA PNG both
# pass. Hence _upstream_readable_image below: a format this decoder cannot read
# is still a session-killing 400, so pixels only ride when the bytes look like
# something it accepted in the probes.
#
# The free Zen row reads pixels too. Live proof 2026-10-21 through the free
# relay: the same red-square / blue-circle PNG came back "A red square on the
# left and a blue circle on the right"; models.dev lists the row as text+image.
# It used to be text-only by our choice, which sent every conversation that
# ever held a screenshot to paid.
VISION_MODELS = frozenset({"deepseek-flash", "deepseek-v4.1-flash-free"})
IMAGE_PLACEHOLDER = "[image omitted: this model's gateway accepts text only]"
IMAGE_UNREADABLE_PLACEHOLDER = (
    "[image omitted: not a format this model's gateway can decode]")

# Magic bytes for the four formats the upstream documents and the probes
# confirmed. WebP is RIFF....WEBP, so it is matched on both ends.
_IMAGE_MAGIC = ((b"\x89PNG\r\n\x1a\n", "png"), (b"\xff\xd8\xff", "jpeg"),
                (b"GIF87a", "gif"), (b"GIF89a", "gif"))
# The degenerate zone that produced the "unsupported image" 400. Nothing the
# harness ever wants a model to look at is smaller than this; a spacer pixel or
# a favicon is exactly what would otherwise kill the session.
_MIN_IMAGE_EDGE = 8


def _sniff_image(head):
    """Format name for the first bytes of an image, or None."""
    for magic, kind in _IMAGE_MAGIC:
        if head.startswith(magic):
            return kind
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


def _image_edges(head, kind):
    """(width, height) when it is cheap to read, else None. PNG keeps them in
    the IHDR (big-endian, bytes 16..24); GIF in the logical screen descriptor
    (little-endian, bytes 6..10). JPEG/WebP need a real parse — not worth it,
    and neither showed the degenerate-size refusal."""
    try:
        if kind == "png" and len(head) >= 24:
            return struct.unpack(">II", head[16:24])
        if kind == "gif" and len(head) >= 10:
            return struct.unpack("<HH", head[6:10])
    except struct.error:
        return None
    return None


def _upstream_readable_image(b64_data):
    """True when the base64 payload looks like an image this gateway's decoder
    accepted under probe. Only the head is decoded — a screenshot is megabytes
    and the answer lives in the first two dozen bytes."""
    prefix = (b64_data or "")[:64]
    prefix = prefix[:len(prefix) - len(prefix) % 4]
    try:
        head = base64.b64decode(prefix, validate=False)
    except (ValueError, binascii.Error):
        return False
    kind = _sniff_image(head)
    if not kind:
        return False
    edges = _image_edges(head, kind)
    if edges and min(edges) < _MIN_IMAGE_EDGE:
        return False
    return True


_IMAGE_URL_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp")


def _image_url_part(block):
    """Anthropic image block -> OpenAI ``image_url`` part (data: URI for the
    base64 form). None when the source shape is unusable, or when the bytes are
    not something the upstream decoder can read — the caller then substitutes a
    placeholder, because a refused image 400s every later request too."""
    src = block.get("source") or {}
    if src.get("type") == "base64" and src.get("data"):
        if not _upstream_readable_image(src["data"]):
            return None
        return {"type": "image_url", "image_url": {
            "url": "data:%s;base64,%s" % (src.get("media_type", "image/png"), src["data"]),
        }}
    if src.get("type") == "url" and src.get("url"):
        # Remote bytes cannot be sniffed here, so the extension is all the
        # evidence there is: an unreadable remote image is the same dead
        # session, and the harness sends its own captures as base64 anyway.
        url = src["url"]
        if url.split("?")[0].lower().endswith(_IMAGE_URL_SUFFIXES):
            return {"type": "image_url", "image_url": {"url": url}}
        return None
    return None


def stringify_tool_result(content):
    """OpenAI tool messages take plain text. Image results are named but their
    pixels ride along as a sibling user message (see messages_to_openai)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for b in content or []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "text":
            parts.append(b.get("text", ""))
        elif b.get("type") == "image":
            parts.append("[image]")
        elif b.get("type") == "tool_reference":
            parts.append(tool_search.tool_reference_text(b))
    return "\n".join(parts)


def _tool_result_images(content):
    parts = []
    if not isinstance(content, list):
        return parts
    for b in content:
        if isinstance(b, dict) and b.get("type") == "image":
            part = _image_url_part(b)
            if part:
                parts.append(part)
    return parts


# Bridge progress is presentation metadata, never model reasoning. The
# client may replay this block on the next turn, including a tool result.
_CLI_PROGRESS = re.compile(
    r"OpenCode · 생각 중… · 요청 본문 약 [\d,]+ 토큰"
    r"(?:\n실제 입력 [\d,]+ \(CLI 포함, 캐시 읽기 [\d,]+\) · 출력 [\d,]+(?: \(추론 [\d,]+\))?)?"
)


def messages_to_openai(messages, vision=False):
    """Anthropic messages -> OpenAI chat messages.

    * assistant text -> ``content``; tool_use -> ``tool_calls`` with the input
      serialized as a JSON arguments string.
    * user text/image -> a content-part list (plain string when text-only, which
      is what every OpenAI-compatible gateway accepts most reliably). Without
      ``vision``, image blocks become IMAGE_PLACEHOLDER text parts - the
      gateway 400s on image_url (see VISION_MODELS).
    * tool_result -> a ``role: tool`` message keyed by ``tool_call_id``. Images
      inside a tool result cannot live in a tool message, so with ``vision``
      they are appended as a following user message and stay visible to the
      model; without it the tool text's "[image]" stand-in is all that rides.
      One turn's results go out in that turn's call order: parallel results
      arrive in completion order and the model pairs tool messages with
      tool_calls by position (tool_result_order).
    * thinking blocks round-trip as the assistant message's
      ``reasoning_content`` — DeepSeek V4 thinking mode 400s any request that
      carries ``tools`` when an assistant turn's reasoning was stripped
      ("The reasoning_content in the thinking mode must be passed back",
      enforcement observed live 2026-08-21; Kimi documents the same passback).
      The field is this lane's native reasoning dialect, so models that don't
      require it ignore it. redacted_thinking stays dropped: it carries no
      text to pass back.
    """
    out = []
    for msg in order_tool_results(messages) or []:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role", "user")
        content = msg.get("content")
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        if role == "assistant":
            text_parts, tool_calls, thinking_parts = [], [], []
            for b in content or []:
                if not isinstance(b, dict):
                    continue
                t = b.get("type")
                if t == "text":
                    if b.get("text"):
                        text_parts.append(b["text"])
                elif t == "thinking":
                    if isinstance(b.get("thinking"), str) and b["thinking"]:
                        if not _CLI_PROGRESS.fullmatch(b["thinking"]):
                            thinking_parts.append(b["thinking"])
                elif t == "tool_use":
                    try:
                        args = json.dumps(b.get("input") if isinstance(b.get("input"), dict)
                                          else {}, ensure_ascii=False)
                    except (TypeError, ValueError):
                        args = "{}"
                    tool_calls.append({
                        "id": b.get("id") or "call_%s" % uuid.uuid4().hex[:12],
                        "type": "function",
                        "function": {"name": b.get("name") or "tool", "arguments": args},
                    })
                # redacted_thinking dropped on purpose (no text to pass back)
            if not text_parts and not tool_calls:
                continue
            entry = {"role": "assistant", "content": "".join(text_parts) or None}
            if thinking_parts:
                entry["reasoning_content"] = "".join(thinking_parts)
            if tool_calls:
                entry["tool_calls"] = tool_calls
            out.append(entry)
            continue

        # user (and anything unknown maps to user)
        parts, pending_images = [], []
        for b in content or []:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t == "text":
                if b.get("text"):
                    parts.append({"type": "text", "text": b["text"]})
            elif t == "image":
                part = _image_url_part(b) if vision else None
                if part:
                    parts.append(part)
                else:
                    # A dropped image still leaves a mark. Silently deleting it
                    # makes the model answer a question about a picture it was
                    # never shown, which reads as a hallucination downstream.
                    parts.append({"type": "text", "text": (
                        IMAGE_UNREADABLE_PLACEHOLDER if vision
                        else IMAGE_PLACEHOLDER)})
            elif t == "tool_result":
                if parts:
                    out.append({"role": "user", "content": _collapse_parts(parts)})
                    parts = []
                out.append({
                    "role": "tool",
                    "tool_call_id": b.get("tool_use_id") or "",
                    "content": stringify_tool_result(b.get("content")),
                })
                if vision:
                    pending_images.extend(_tool_result_images(b.get("content")))
        if pending_images:
            parts = pending_images + parts
        if parts:
            out.append({"role": "user", "content": _collapse_parts(parts)})
    return out


def _collapse_parts(parts):
    """A single text part becomes a plain string; anything richer stays a list."""
    if len(parts) == 1 and parts[0].get("type") == "text":
        return parts[0]["text"]
    return list(parts)


def auth_slice(auth_info):
    """The auth headers for one upstream attempt, from either provider shape:
    the legacy ``{"api_key": ...}`` or a pool handle's ready-made header dict.

    Two credential providers meet here. ``OpencodeAuth.get()`` answers the
    secret itself; ``AccountHandle.get()`` answers ``auth_headers(...)`` already
    built (pool contract §1.2) — and the proxy hands the handle straight in as
    the auth provider, so every consumer sees both.

    Headers stay OPAQUE: a header-shaped provider's entries are passed through
    exactly as given, never string-sliced back into a key. The header NAME is
    matched case-insensitively against ``auth_header_name()`` because HTTP
    header names are case-insensitive and nothing forces a provider to spell it
    the way this module does.

    Anything carrying no usable credential — the empty mapping, a blank value,
    a mapping with only unrelated keys, or an object that is not a mapping at
    all — raises the SAME 401 the request builder has always raised, so a
    misconfigured provider cannot invent a new failure mode downstream.
    """
    info = auth_info if hasattr(auth_info, "get") else {}
    api_key = info.get("api_key")
    if api_key:
        return auth_headers(api_key)
    wanted = auth_header_name().lower()
    carried = {name: value for name, value in info.items()
               if isinstance(name, str) and name.lower() == wanted and value}
    if carried:
        return carried
    raise OpencodeError(
        401, "%s API key missing - add one from the bridge dashboard" % _LABEL)


def _probe_auth_slice(auth_info):
    """``auth_slice`` for the two out-of-band callers (gate probe, discovery).

    Both are background callers, not the request path, and both have always
    reported a missing credential as ``OpencodeAuthError`` — ``refresh_volatile_gates``
    swallows exactly that to stay a quiet no-op. Accepting the pool's header
    shape must not also change what they raise, so the shared 401 is translated
    back to each caller's existing failure mode, message included.
    """
    try:
        return auth_slice(auth_info)
    except OpencodeError:
        raise OpencodeAuthError(
            "no OpenCode API key - add one from the bridge dashboard")


def request_headers(api_key, body=None, session_id=None):
    """Go requires a stable session per conversation (docs, 2026-09-08).

    Prefer the caller's opaque id; hash it to keep header values ASCII and
    private. Legacy callers share the existing best-effort prefix affinity
    (identical prefixes may co-route). Probes without a body get a fresh id.
    """
    return request_headers_for(auth_headers(api_key), body, session_id)


def request_headers_for(slice_, body=None, session_id=None):
    """``request_headers`` for a caller that already holds the auth slice.

    A sibling rather than a second meaning for ``request_headers``' first
    argument: "key or headers, we'll guess" is exactly the ambiguity that
    produced this bug, and every existing caller (and the tests pinning them)
    keeps its signature. The session-header computation lives HERE and nowhere
    else, so both provider shapes get the identical ``x-opencode-session`` —
    a second copy of this arithmetic would be free to drift and re-shard the
    upstream routing.
    """
    if isinstance(session_id, str) and session_id.strip():
        key = hashlib.sha256(session_id.encode("utf-8", "replace")).hexdigest()
    else:
        key = conversation_key(body) or uuid.uuid4().hex
    headers = dict(BASE_HEADERS)
    headers.update(slice_)
    headers["x-opencode-session"] = key
    return headers


def reauth_headers(headers, auth_info):
    """An already-built header set with ONLY its auth slice replaced.

    ``build_request`` does two jobs at once — payload conversion and header
    assembly — and the account pool wants exactly half of that repeated:
    credentials re-read before every upstream attempt (contract §1.2), payload
    converted once. This is the seam between the two halves.

    The auth slice is the whole of what a re-read can change: ``auth_headers``
    is the only part of ``request_headers`` that depends on the credential.
    Re-running ``request_headers`` instead would also recompute
    ``x-opencode-session`` — and a body with no conversation prefix gets a
    fresh uuid per call, so the retry would land on a different upstream shard
    than the attempt it is replaying.

    A missing key raises the same 401 ``build_request`` raises for it, so
    attempt 2 cannot fail differently from attempt 1 on the same credentials.

    Either provider shape is accepted (``auth_slice``), and the replacement is
    a replacement: an entry already present under a differently-cased spelling
    of the auth header name is dropped first, so a rotation can never leave the
    retired credential riding along beside the fresh one.
    """
    fresh = auth_slice(auth_info)
    wanted = auth_header_name().lower()
    kept = {name: value for name, value in headers.items()
            if not (isinstance(name, str) and name.lower() == wanted)}
    kept.update(fresh)
    return kept


def build_request(body, auth_info, session_id=None, base_url=None,
                  wire_model=None):
    """Anthropic /v1/messages body + auth info -> full upstream call description:
    {"url", "headers", "payload", "context"}.

    ``wire_model`` is for a second gateway on the same wire: its catalog is not
    this leg's, so its ids resolve nowhere here and the caller passes the one it
    already resolved. None keeps the OpenCode lookup, so nothing existing moves.
    """
    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")
    # MCP owns the explicit effort field. Do not let a legacy prompt marker
    # change the tier or remove a line of user text on the OpenDesign route.
    design = base_url == opendesign.BASE_URL and wire_model in opendesign.MODELS
    body, think = (body, None) if design else strip_think_marker(body)
    oc = body.get("output_config") if isinstance(body.get("output_config"), dict) else {}
    if wire_model is None:
        wire_model, effort = resolve_model(body.get("model", ""), oc.get("effort"))
    else:
        effort = oc.get("effort") or DEFAULT_EFFORT

    if not design and _uses_responses_wire(wire_model):
        # Reasoning-steerable models speak the Responses API — the chat wire
        # drops their effort knob outright (measured 2026-08-21).
        return opencode_responses.build_request(
            body, auth_info or {}, wire_model, effort, session_id=session_id,
            base_url=base_url)

    messages = []
    system_message = build_system_message(body.get("system"))
    if system_message:
        messages.append(system_message)
    messages.extend(messages_to_openai(
        body.get("messages"),
        vision=(design and wire_model == opendesign.MEDIA_MODEL) or wire_model in VISION_MODELS))

    payload = {
        "model": wire_model if design else upstream_model_id(wire_model),
        "messages": messages,
        "stream": True,
        # A2: ask for a usage frame on the stream. Gateways that ignore
        # stream_options simply omit it, and the parser falls back to zeros
        # rather than failing the turn.
        "stream_options": {"include_usage": True},
    }
    tools = convert_tools(body.get("tools"))
    if tools:
        payload["tools"] = tools
        choice = convert_tool_choice(body.get("tool_choice"))
        if choice is not None:
            payload["tool_choice"] = choice
    if body.get("max_tokens"):
        payload["max_tokens"] = body["max_tokens"]
    if body.get("temperature") is not None:
        payload["temperature"] = body["temperature"]
    if body.get("top_p") is not None:
        payload["top_p"] = body["top_p"]
    if body.get("stop_sequences"):
        payload["stop"] = body["stop_sequences"]
    if design:
        effort = oc.get("effort", "max")
        if effort not in ("low", "high", "max"):
            raise ValueError("unsupported OpenDesign effort")
        payload["reasoning_effort"] = effort
    else:
        payload.update(_tier_params(wire_model, effort, think))

    destination = base_url or model_base_url(wire_model)
    headers = request_headers_for(auth_slice(auth_info), body, session_id)
    if design:
        headers.pop('x-opencode-session', None)
        # The Router documents reasoning_effort, not the OpenCode thinking toggle.
        payload.pop('thinking', None)
    # ``base_url`` lets a SECOND gateway speaking the same OpenAI
    # chat/completions wire reuse this translation, its SSE reader and its tool
    # loop instead of growing a parallel copy to drift against. None keeps the
    # OpenCode endpoint, so every existing caller is unchanged.
    return {
        "url": destination.rstrip("/") + CHAT_COMPLETIONS_PATH,
        "headers": headers,
        "payload": payload,
        "context": {
            "wire_model": wire_model,
            "effort": effort,
            "original_model": body.get("model", ""),
            # Named here so a refusal raised deeper in the stream can say which
            # gateway refused (CommandCode shares this wire).
            "base_url": destination,
        },
    }


# ---------------------------------------------------------------------------
# Free-tier payload builder (separate from the account-keyed path above)
# ---------------------------------------------------------------------------
# Only the payload is built here: the Node relay (backends/opencode_free_relay.js)
# owns the URL, the public auth and the client headers. Nothing here reads the
# account key store. Payload shape verified live 2026-10-16.

_FREE_CORE_TOOL_DEFINITIONS = json.loads(
    Path(__file__).with_name("opencode_free_tools.json").read_text(encoding="utf-8"))["tools"]
_FREE_CORE_TOOLS = tuple(t["function"]["name"] for t in _FREE_CORE_TOOL_DEFINITIONS)


def build_free_request(body, session_id=None, wire_model=None):
    """Payload + parser context for a free-tier model call.

    Parallel to ``build_request`` but shares no auth or headers with it; the
    context has the same shape so the existing SSE reader works unchanged.
    The gateway expects its core tools declared. Use the captured upstream
    input contracts for missing tools; never replace caller-supplied tools.
    The relay and Python share one schema file to prevent stub/schema drift.
    """
    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")
    body, think = strip_think_marker(body)
    oc = body.get("output_config") if isinstance(body.get("output_config"), dict) else {}
    if wire_model is None:
        wire_model = body.get("model", "").split("claude-opencode-")[-1]
    effort = oc.get("effort") or DEFAULT_EFFORT

    messages = []
    system_message = build_system_message(body.get("system"))
    if system_message:
        messages.append(system_message)
    messages.extend(messages_to_openai(
        body.get("messages"), vision=wire_model in VISION_MODELS))

    # Strip routing metadata only from the harness preamble. Once task text
    # starts, even a standalone marker inside a fenced example is user data.
    if system_message:
        kept = []
        in_preamble = True
        for line in system_message["content"].splitlines(keepends=True):
            text = line.strip()
            if in_preamble and re.fullmatch(r"<codex-bridge-route-model:[^\s<>]+>", text):
                continue
            if text and text not in (NEUTRAL_IDENTITY, CLAUDE_CODE_IDENTITY,
                    "You are a Claude agent, built on Anthropic's Claude Agent SDK.") and not text.startswith("x-anthropic-billing-header:"):
                in_preamble = False
            kept.append(line)
        system_message["content"] = "".join(kept)
    payload = {"model": wire_model, "messages": messages, "stream": True,
               "stream_options": {"include_usage": True}}
    tools = convert_tools(body.get("tools")) or []
    present = {(t.get("function") or {}).get("name") for t in tools}
    for tool in _FREE_CORE_TOOL_DEFINITIONS:
        if tool["function"]["name"] not in present:
            tools.append(copy.deepcopy(tool))
    payload["tools"] = tools
    choice = convert_tool_choice(body.get("tool_choice"))
    if choice is not None:
        payload["tool_choice"] = choice
    if body.get("max_tokens"):
        payload["max_tokens"] = body["max_tokens"]
    if body.get("temperature") is not None:
        payload["temperature"] = body["temperature"]
    # Same reasoning policy as the paid leg, so a free-first Auto turn thinks
    # at the same tier on either leg. The free endpoint accepts the DeepSeek
    # max combo and spends more reasoning on it (measured 2026-10-20).
    payload.update(_tier_params(wire_model, effort, think))
    if str(wire_model).startswith(_ESCALATION_MODEL_PREFIX):
        # DeepSeek can answer a tool turn with no reasoning at all, so that
        # turn carries no thinking block back. The free endpoint then 400s
        # "reasoning_content ... must be passed back" on some later requests
        # (measured 2026-10-20: 3 of 11 with one such turn followed by two
        # thinking turns; the paid gateway passed all; an empty passback
        # cleared it).
        for message in messages:
            if (message.get("role") == "assistant" and message.get("tool_calls")
                    and "reasoning_content" not in message):
                message["reasoning_content"] = ""
    return {
        "payload": payload,
        "context": {
            "wire_model": wire_model,
            "effort": effort,
            "original_model": body.get("model", ""),
            "free_tier": True,
        },
    }


# ---------------------------------------------------------------------------
# Error classification / redaction
# ---------------------------------------------------------------------------

_REDACTED = "[REDACTED]"

# Credential material. Stripped from EVERY path, including anything persisted.
_SECRET_PATTERNS = [
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{8,}\b", re.I), "Bearer " + _REDACTED),
    (re.compile(r"\b(sk-[A-Za-z0-9][A-Za-z0-9._-]{6,})\b"), _REDACTED),
    (re.compile(
        r"\b((?:api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|client[_-]?secret"
        r"|refreshToken|accessToken|clientSecret|apiKey)=)([^&\s\"',;]+)", re.I),
     r"\g<1>" + _REDACTED),
    (re.compile(
        r"(\"(?:api[_-]?key|access[_-]?token|refresh[_-]?token|id[_-]?token|client[_-]?secret"
        r"|refreshToken|accessToken|clientSecret|apiKey)\"\s*:\s*\")([^\"]+)(\")", re.I),
     r"\g<1>" + _REDACTED + r"\g<3>"),
]

# Not secrets, but identifiers we do not want travelling outbound in an error
# message or a log line. These are NOT applied to the locally-stored gate
# observation: there the console URL is the actionable part, it is the owner's
# own workspace, and it never leaves this machine.
_PRIVACY_PATTERNS = [
    (re.compile(r"\bwrk_[A-Za-z0-9]{6,}\b"), "[REDACTED_WORKSPACE]"),
    (re.compile(r"(?:/Users/[^ \"';,]+|/home/[^ \"';,]+|/root/[^ \"';,]*|[A-Za-z]:\\Users\\[^ \"';,]+)"),
     "[REDACTED_PATH]"),
]

_REDACT_PATTERNS = _SECRET_PATTERNS + _PRIVACY_PATTERNS


def redact_secrets_only(value):
    """Strip credential material and nothing else. Used for text we store
    verbatim on purpose (the upstream's own gate message)."""
    out = value or ""
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out

# Measured 2026-08-07: a model whose current build is region-locked answers
# ``403 {"type":"error","error":{"type":"RegionError","message":"... requires
# explicit opt in: <console url>"}}``. That is not a bad key and not a revoked
# entitlement — it is one checkbox away from working — so it must never be
# collapsed into the generic "access denied" bucket.
REGION_ERROR_CODE = "RegionError"


def redact_error_text(value):
    out = value or ""
    for pattern, repl in _REDACT_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def _openai_error_detail(payload_text):
    """(message, code) out of the OpenAI error envelope {error:{message,code,type}}."""
    trimmed = (payload_text or "").strip()
    if not trimmed or trimmed[0] not in "{[":
        return (trimmed or None), None
    try:
        parsed = json.loads(trimmed)
    except ValueError:
        return None, None
    err = parsed.get("error") if isinstance(parsed, dict) else None
    if isinstance(err, str):
        return err.strip() or None, None
    if not isinstance(err, dict):
        return None, None

    def _safe(v):
        return v.strip() if isinstance(v, str) and v.strip() else None

    return _safe(err.get("message")), _safe(err.get("code")) or _safe(err.get("type"))


def is_shared_wire(base_url):
    """True when ``base_url`` addresses another KNOWN gateway on this wire.

    ``build_request``'s ``base_url`` exists so a second gateway speaking
    OpenAI chat/completions reuses this leg's translation instead of growing a
    parallel copy (CommandCode, 2026-09-19). The consequence this module did
    not carry until now: the classifier below hard-codes ``_LABEL``, so a
    CommandCode plan refusal was reported to the client as "OpenCode usage
    limit reached" -- the wrong wallet named in the one message a reader uses
    to find the account that is capped. Measured 2026-11-09 on the GLM
    redirect: a 429 about the CommandCode 5-hour window arrived saying
    "OpenCode".

    Deliberately a MEMBERSHIP test against known destinations rather than
    "not ours". A first cut answered ``base_url != OPENCODE_BASE_URL``, which
    is only correct while exactly two gateways exist: a third would have been
    silently labelled CommandCode, and a typo'd or future URL would claim a
    wallet that never sent the refusal. An unknown destination now keeps this
    leg's own name, which is the one answer that cannot be wrong about a
    WALLET -- it names the lane whose code produced the message.
    """
    return _wire_label_for(base_url) is not None


def _wire_label_for(base_url):
    """The lane name for a destination on this wire, or None when it is ours
    or unknown. The single table ``is_shared_wire`` and ``provider_label``
    both read, so the two can never disagree."""
    if not base_url:
        return None
    destination = str(base_url).rstrip("/")
    if destination == OPENCODE_BASE_URL.rstrip("/"):
        return None
    # Imported here, not at module scope: both modules are loaded on the
    # request path and commandcode.py is dependency-free, so the cost is a
    # dict lookup after the first call.
    from backends import commandcode  # noqa: PLC0415
    return {commandcode.BASE_URL.rstrip("/"): "CommandCode",
            opendesign.BASE_URL: "OpenDesign Go"}.get(destination)


def provider_label(base_url=None):
    """The lane name to put in front of an upstream refusal."""
    return _wire_label_for(base_url) or _LABEL


def _classify(status, code, text, label=None):
    label = label or _LABEL
    lower = ("%s %s" % (code or "", text or "")).lower()
    if REGION_ERROR_CODE.lower() in lower or "only available hosted in" in lower:
        return "%s model unavailable in this region (workspace opt-in required)" % label
    if status == 429 or "rate limit" in lower or "rate_limit" in lower:
        # OpenCode Go enforces dollar caps ($12/5h, $30/week, $60/month) server
        # side; the bridge only surfaces the refusal.
        if "quota" in lower or "limit reached" in lower or "usage limit" in lower:
            return "%s usage limit reached" % label
        return "%s rate limit exceeded" % label
    if status == 401 or "unauthorized" in lower or "invalid_api_key" in lower \
            or "invalid api key" in lower or "authentication" in lower:
        return "%s authentication failed" % label
    if status == 403 or "permission" in lower or "forbidden" in lower:
        return "%s access denied" % label
    if status == 503 or "overloaded" in lower or "unavailable" in lower:
        return "%s server overloaded" % label
    if status in (400, 404) or "invalid" in lower or "not found" in lower \
            or "malformed" in lower:
        return "%s invalid request" % label
    return "%s upstream error" % label


def safe_error_message(status, payload_text, label=None):
    """Short, classified, secret-redacted upstream error message.

    ``label`` names the lane in the prefix, so a refusal on the shared wire
    says which gateway refused. Defaults to this leg's own name.
    """
    message, code = _openai_error_detail(payload_text)
    prefix = _classify(status, code, " ".join(x for x in (message, code) if x),
                       label=label)
    detail = redact_error_text(message)[:500] if message else "HTTP %d" % status
    return "%s: %s" % (prefix, detail)


def is_region_error(payload_text):
    """True when an upstream refusal is the region opt-in case, so callers can
    tell "one checkbox away" apart from "your key is bad"."""
    message, code = _openai_error_detail(payload_text)
    lower = ("%s %s" % (code or "", message or "")).lower()
    return REGION_ERROR_CODE.lower() in lower or "only available hosted in" in lower


_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+")


def region_opt_in_url(payload_text):
    """The console URL an upstream RegionError names, or "". The upstream puts
    the actionable link in prose, so it is extracted rather than constructed."""
    match = _URL_RE.search(payload_text or "")
    return match.group(0).rstrip(".,;") if match else ""


# ---------------------------------------------------------------------------
# Pool-relevant failure classification
# ---------------------------------------------------------------------------
#
# A multi-account pool sits on top of this leg, so a misclassified refusal is
# not a cosmetic mislabel: a false positive quarantines a HEALTHY account for
# hours, a false negative keeps hammering an account whose dollar cap is spent.
# The asymmetry decides every tie — an unrecognized 429 falls to RATE_LIMITED,
# because a wrong isolation costs more than a few wasted retries.

# Defined here rather than beside _norm_token because _CAP_CODES_NORM below is
# built at import time.
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

# Machine-readable codes. These are unambiguous, so they are trusted ahead of
# any prose and ahead of the rate veto.
CAP_CODES = frozenset({
    "insufficient_quota", "subscription_exhausted", "usage_limit_exceeded",
    "billing_hard_limit_reached", "monthly_limit_exceeded",
    "credit_limit_exceeded",
})

# Deliberately NOT extended with the CamelCase spellings this gateway appears
# to use ("UsageLimitError" and friends): one observed error type is an
# extrapolation, not a measurement, and writing an unobserved string in here as
# if it were observed is the exact mistake this classifier exists to undo.
# _norm_token covers the spelling difference without inventing vocabulary.
_CAP_CODES_NORM = frozenset(_NON_ALNUM_RE.sub("", c) for c in CAP_CODES)

# Prose that means "the wallet is empty", checked only after the veto below.
#
# Widened after a cross-track blind verification found three real misses, all
# of them "cap prose with no machine-readable code" — the first is OpenAI's
# CANONICAL quota wording and this leg speaks the OpenAI dialect, so a gateway
# that forwards `message` while dropping `type` produces it verbatim. Widening
# is safe ONLY because the veto above runs first: "TPM quota exceeded" still
# ends up rate_limited on `tpm`. Without that ordering this list would
# resurrect the very false positives the rewrite removed.
CAP_PHRASES = ("usage limit reached", "usage limit exceeded", "monthly usage limit",
               "weekly usage limit", "monthly limit reached", "weekly limit reached",
               "spending cap", "spend cap", "billing hard limit",
               "hard limit reached", "insufficient quota", "insufficient credits",
               "insufficient funds", "credit balance", "account balance",
               "out of credit", "plan limit reached",
               "exceeded your current quota", "exceeded your quota",
               "billing details", "check your plan", "balance is depleted")

# Prose that means "you are going too fast", which VETOES the cap phrases: a
# throttle body routinely borrows cap wording ("rate limit reached"), and the
# safe direction on an ambiguous body is not to isolate the account.
RATE_VETO_MARKERS = ("rate limit", "rate_limit", "per minute", "per-minute",
                     "per second", "per-second", "requests per", "tokens per",
                     "too many requests", "slow down", "concurrent")

# rpm / tpm need a WORD BOUNDARY: bare substring matching hits ordinary words
# ("corpmail"), and a stray veto would keep retrying a genuinely dead account.
#
# DO NOT "unify" this with the separator-blind veto pass below for the sake of
# consistency. The two requirements point in opposite directions and are met by
# applying the same check to two different forms of the text: the literal
# markers also run against a separator-free copy, because a CamelCase type
# ("RateLimitError") contains no spaces and would otherwise escape the veto
# entirely; this regex must run ONLY against the original, because normalising
# the text destroys the word boundary it depends on and "corpmail" becomes a
# throttle again. Merging them breaks exactly one of the two, silently.
_RATE_VETO_RE = re.compile(r"\b(?:rpm|tpm)\b")

_CAP_STATUSES = (429, 402)
_TENANT_STATUSES = (500, 502, 503, 504, 529)
_AUTH_MARKERS = ("invalid_api_key", "invalid api key", "unauthorized",
                 "authentication")


def _error_detail_any(payload_text):
    """(message, code) from either the OpenAI {"error": {...}} envelope or a
    bare top-level JSON object. The bare form is why two real cap refusals
    classified as 'not a cap' before this: ``_openai_error_detail`` only reads
    the envelope, so ``{"code": "subscription_exhausted", ...}`` yielded
    nothing at all. Kept separate from ``_openai_error_detail`` because other
    callers depend on that function's exact behaviour.

    Dispatch on the first CHARACTER, never on Content-Type: this gateway sends
    its JSON error bodies as ``text/plain;charset=UTF-8`` (measured 2026-09-13
    on a live 401). Adding a content-type check to "tidy this up" would stop
    every error body on this leg from parsing, silently and everywhere."""
    message, code = _openai_error_detail(payload_text)
    if message is not None or code is not None:
        return message, code
    trimmed = (payload_text or "").strip()
    if not trimmed:
        return None, None
    try:
        parsed = json.loads(trimmed)
    except ValueError:
        return None, None
    if not isinstance(parsed, dict):
        return None, None

    def _safe(v):
        return v.strip() if isinstance(v, str) and v.strip() else None

    message = (_safe(parsed.get("message")) or _safe(parsed.get("msg"))
               or _safe(parsed.get("detail")))
    code = (_safe(parsed.get("code")) or _safe(parsed.get("type"))
            or _safe(parsed.get("error_code")))
    return message, code


_RULE_MAX = 64

# The rule vocabulary is a shared contract: another track stores it as an
# opaque string, so the prefixes and this exact default string are frozen.
RULE_UNCLASSIFIED_DETAIL = "unclassified-429"


def _failure_rule(prefix, detail):
    """``<prefix>:<detail>``, redacted and capped at ``_RULE_MAX``.

    The detail half is upstream-derived on the ``code:``/``auth:`` marker
    paths, so it is redacted unconditionally rather than by branching on
    provenance — a constant of ours survives redaction unchanged, and an
    upstream string that echoed a credential must not reach a stored rule.
    Over-long input is truncated, never rejected: losing the tail of a rule
    is harmless, losing the record of which rule fired is the whole bug.
    """
    return ("%s:%s" % (prefix, redact_error_text(detail or "")))[:_RULE_MAX]


def _norm_token(value):
    """Lowercase with every separator dropped, so ``AuthError``,
    ``auth_error`` and ``auth-error`` are one token.

    MEASURED 2026-09-13 against the live gateway (one synthetic bad-key
    request): its discriminator is ``error.type`` in CamelCase
    (``{"error":{"type":"AuthError",...}}``) and carries NO ``code`` field at
    all, while every whitelist entry here was written in OpenAI's snake_case.
    A service's error vocabulary is usually uniform, so a real cap is more
    likely to read ``UsageLimitError`` than ``usage_limit_exceeded`` — without
    this, the machine-readable fast path would simply never fire on a cap.
    """
    return _NON_ALNUM_RE.sub("", (value or "").lower())


def classify_upstream_failure_detail(status, payload_text, *, headers=None):
    """(FailureKind | None, rule) — the category AND which rule decided it.

    The category half is documented on ``classify_upstream_failure``, which is
    a thin wrapper over this function; this is the ONE place the decision is
    made. The rule half exists because the cap vocabulary is built from
    SYNTHESISED bodies: when a real cap refusal finally arrives, ``rule`` says
    whether it matched the code whitelist, a phrase, the veto, or nothing at
    all, so the fix is one line instead of a reverse-engineered decision.

    A 429 always yields exactly one non-empty rule, the default path included.
    A ``None`` category yields ``""`` — that is not a pool event at all and
    must never be read as ``default:``.
    """
    # 1. A rejected key is never a spent cap, whatever the body says.
    if status == 401:
        return FailureKind.ACCOUNT_AUTH, _failure_rule("auth", "status-401")

    message, code = _error_detail_any(payload_text)
    blob = ("%s %s" % (code or "", message or "")).lower()
    # The veto is also checked against a separator-free copy. Without it a
    # CamelCase discriminator escapes every spaced marker: `RateLimitError`
    # does NOT contain "rate limit", so a body typed RateLimitError whose prose
    # happens to mention a usage limit was classified ACCOUNT_USAGE_LIMIT and
    # quarantined a HEALTHY account — measured on this code, and on the error
    # type most likely to occur at all.
    blob_norm = _norm_token(blob)

    # 3. A machine-readable cap code outranks all prose — but only on a status
    #    that can plausibly mean "wallet empty". Compared separator-blind: see
    #    _norm_token for the measurement that forced this.
    if _norm_token(code) in _CAP_CODES_NORM and status in (429, 402, None):
        return (FailureKind.ACCOUNT_USAGE_LIMIT,
                _failure_rule("code", (code or "").strip()))

    # 4-6. The tenant/model is unusable; the ACCOUNT is fine, so never isolate.
    # The region gate is the exception that owns both axes at once: the
    # opt-in is a per-WORKSPACE console toggle (measured 2026-09-16 — one
    # account served deepseek while another answered 403 RegionError in the
    # same second), so the pool walks the other accounts before the refusal
    # may become the tenant's verdict. The kind carries that; the walk
    # decision itself stays in ``RequestPoolSession.report_failure``.
    if status == 403 and is_region_error(payload_text):
        return (FailureKind.ACCOUNT_MODEL_UNAVAILABLE,
                _failure_rule("account-model", "region"))
    if status in _TENANT_STATUSES:
        return (FailureKind.TENANT_UNAVAILABLE,
                _failure_rule("tenant", "status-%s" % (status,)))
    if status in (403, 404):
        return (FailureKind.TENANT_UNAVAILABLE,
                _failure_rule("tenant", "status-%s" % (status,)))

    # 7. The throttle-or-cap fork. The veto runs BEFORE the cap phrases, and
    #    an unrecognized body falls to RATE_LIMITED (project contract).
    if status in _CAP_STATUSES or status is None:
        veto = next((m for m in RATE_VETO_MARKERS if m in blob), None)
        if veto is None:
            # Same markers against the separator-free copy, so a CamelCase
            # type cannot slip past the veto and let cap prose win.
            veto = next((m for m in RATE_VETO_MARKERS
                         if _norm_token(m) in blob_norm), None)
        if veto is None:
            # rpm/tpm match by word boundary, so the detail is the matched
            # TEXT rather than the pattern source.
            hit = _RATE_VETO_RE.search(blob)
            veto = hit.group(0) if hit else None
        if veto is not None:
            return FailureKind.RATE_LIMITED, _failure_rule("veto", veto)
        phrase = next((p for p in CAP_PHRASES if p in blob), None)
        if phrase is not None:
            return (FailureKind.ACCOUNT_USAGE_LIMIT,
                    _failure_rule("body", phrase))
        return (FailureKind.RATE_LIMITED,
                _failure_rule("default", RULE_UNCLASSIFIED_DETAIL))

    # 8. Auth wording on some other status still points at the credential.
    marker = next((m for m in _AUTH_MARKERS if m in blob), None)
    if marker is not None:
        return FailureKind.ACCOUNT_AUTH, _failure_rule("auth", marker)

    return None, ""


def classify_upstream_failure(status, payload_text, *, headers=None):
    """FailureKind | None — the pool-relevant category of one upstream refusal.

    None means 'no pool-relevant category' (e.g. a 400 invalid request): the
    caller must not switch accounts and must not retreat; it just raises.

    ``headers`` is accepted so the HTTP boundary can classify from everything
    it has in one call; no header is load-bearing today.

    Thin wrapper over ``classify_upstream_failure_detail``, which holds the
    decision logic; existing callers that only need the category keep this
    exact signature and return type.
    """
    return classify_upstream_failure_detail(status, payload_text,
                                            headers=headers)[0]


_WS_RUN_RE = re.compile(r"\s+")


def failure_excerpt(payload_text, limit=200):
    """A short, redacted snippet of the body a classification was made from.

    RESPONSE BODY ONLY: never hand this a header set or a request body — the
    redaction here is a backstop against an upstream echoing a credential into
    its own error text, not a licence to quote our outbound traffic.
    """
    return _WS_RUN_RE.sub(" ", redact_error_text(payload_text or "")).strip()[:limit]


def is_plan_window_refusal(payload_text):
    """True when a 429 says a PLAN WINDOW is spent and names its reset.

    Measured 2026-11-09 on CommandCode (``zai-org/GLM-5.3``): the body was
    ``"You've reached your 5-hour usage limit for your plan. Your limit resets
    at 2026-11-09T10:30:52.136Z."`` with ``code: RATE_LIMITED``. Two things
    then went wrong, and this predicate fixes only the second:

    1. The classifier calls it RATE_LIMITED, not ACCOUNT_USAGE_LIMIT, because
       the type says ``rate_limit`` and the veto runs first on purpose
       (isolating a healthy account costs more than retrying a dead one — see
       the ordering test that forbids "fixing" it). That verdict is LEFT ALONE.
    2. ``RATE_LIMITED`` is in RETRYABLE_STATUSES, so the ladder spent all 20
       attempts with exponential backoff — a 150s+ hang for a caller who could
       have been told "your plan resets at 10:30Z" in 0.2s.

    So this is a RETRY decision, not a classification: a window that names its
    own reset time cannot clear inside one request, whatever the category. It
    is deliberately narrow — both a window length ("N-hour"/"N-hourly") AND a
    reset marker must be present, so an ordinary "rate limit reached, retry in
    30s" throttle keeps its retries. No account is isolated here; the caller
    gets the upstream's own message immediately.
    """
    blob = (payload_text or "").lower()
    if not blob:
        return False
    window = re.search(r"\d+\s*-?\s*(?:hour|hr|minute|min)s?\b", blob) or \
             re.search(r"\b(?:hourly|daily|weekly|monthly)\b", blob)
    if window is None:
        return False
    return any(m in blob for m in _PLAN_RESET_MARKERS)


# Reset phrasings that mean "the window will reopen on its own at a time it
# states" — the fact that makes retrying inside this request pointless.
_PLAN_RESET_MARKERS = ("reset", "will be restored", "available again",
                       "try again after", "resumes at")


def error_from_upstream(error, payload_text=None, label=None):
    """Classify an in-band error using the same policy as the chat wire.

    Preserve the original body for diagnostics when available; callers with a
    nested error normalize it into the OpenAI envelope first. Only an explicit
    numeric error code supplies a status, otherwise the failure stays a 502.
    ``label`` names the lane that sent the refusal (see ``provider_label``).
    """
    if payload_text is None:
        payload_text = json.dumps({"error": error}, ensure_ascii=False)
    code = error.get("code") if isinstance(error, dict) else None
    status = code if isinstance(code, int) and 400 <= code < 600 else 502
    # An upstream can deliver a cap refusal INSIDE a 200 stream. Classify it
    # from the raw body too, or the pool cannot recognize a spent account.
    kind, rule = classify_upstream_failure_detail(status, payload_text)
    return OpencodeError(status, safe_error_message(status, payload_text,
                                                    label=label),
                         kind=kind,
                         retry_after_s=refine_retry_after_s(None, payload_text),
                         rule=rule, excerpt=failure_excerpt(payload_text))


def is_usage_limit_body(payload_text):
    """True when a 429 body means the subscription's dollar cap is spent (never
    retried: it will not recover within a request's lifetime), as opposed to a
    transient per-minute rate limit.

    Thin legacy wrapper over ``classify_upstream_failure`` so there is exactly
    one place where cap-vs-throttle is decided."""
    return classify_upstream_failure(429, payload_text) is FailureKind.ACCOUNT_USAGE_LIMIT


# ---------------------------------------------------------------------------
# OpenAI SSE -> normalized event tuples
# ---------------------------------------------------------------------------

FINISH_REASON_MAP = {
    "stop": "end_turn",
    "length": "max_tokens",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "content_filter": "end_turn",
}


def usage_from_openai(raw):
    """OpenAI usage -> Anthropic usage.

    Measured shapes (2026-08-07): DeepSeek reports the cache split three ways
    (``prompt_cache_hit_tokens`` / ``prompt_cache_miss_tokens`` and
    ``prompt_tokens_details.cached_tokens``); GLM sends an empty
    ``prompt_tokens_details: {}`` on its first usage frame and the real
    ``cached_tokens`` on a second one; Kimi omits the details object entirely.
    ``prompt_tokens`` always includes the cached part, so it is subtracted out
    (mirrors the codex leg). ``completion_tokens`` already includes
    ``completion_tokens_details.reasoning_tokens``, so reasoning is NOT added
    again — doing so would double-bill every thinking turn.
    """
    if not isinstance(raw, dict):
        return dict(ZERO_USAGE)

    def _n(value):
        return value if isinstance(value, int) and value >= 0 else 0

    prompt = _n(raw.get("prompt_tokens"))
    completion = _n(raw.get("completion_tokens"))
    details = raw.get("prompt_tokens_details")
    cached = _n(details.get("cached_tokens")) if isinstance(details, dict) else 0
    if not cached:
        cached = _n(raw.get("prompt_cache_hit_tokens")) or _n(raw.get("cached_tokens"))
    return {
        "input_tokens": max(0, prompt - cached),
        "output_tokens": completion,
        "cache_read_input_tokens": cached,
        "cache_creation_input_tokens": 0,
    }


def _delta_text(delta, keys):
    for key in keys:
        value = delta.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _validated_tool_call(call_id, name, arguments):
    """Both wires require an actual JSON object, including explicit '{}'."""
    if not isinstance(name, str) or not name.strip():
        raise OpencodeError(502, "OpenCode stream contains an unnamed tool call")
    try:
        parsed = json.loads(arguments) if isinstance(arguments, str) else None
        if not isinstance(parsed, dict):
            raise ValueError
        # Python's decoder accepts non-finite numbers and lone surrogates.
        # Reject them before the renderer opens an executable tool block.
        json.dumps(parsed, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (ValueError, RecursionError):
        raise OpencodeError(502, "OpenCode stream contains invalid tool arguments") from None
    return {"id": call_id or "call_%s" % uuid.uuid4().hex[:12],
            "name": name, "input": parsed}


class _ToolCallBuffer:
    """Incremental assembly of streamed ``tool_calls`` deltas.

    OpenAI streams a tool call as a sequence of fragments carrying an ``index``,
    an id and name once, and the arguments as a partial JSON string spread over
    many chunks. Nothing is emitted until the call is complete, so the
    downstream event vocabulary stays identical to the antigravity leg's
    ("tool_call" carries a finished call).
    """

    def __init__(self):
        self._calls = {}
        self._order = []

    def observe(self, deltas):
        if not isinstance(deltas, list):
            return
        for item in deltas:
            if not isinstance(item, dict):
                continue
            index = item.get("index")
            if not isinstance(index, int):
                # Some gateways omit index when only one call is in flight.
                index = self._order[-1] if self._order else 0
            call = self._calls.get(index)
            if call is None:
                call = {"id": "", "name": "", "args": ""}
                self._calls[index] = call
                self._order.append(index)
            if isinstance(item.get("id"), str) and item["id"]:
                call["id"] = item["id"]
            fn = item.get("function")
            if isinstance(fn, dict):
                if isinstance(fn.get("name"), str) and fn["name"]:
                    call["name"] += fn["name"]
                if fn.get("arguments") is not None and call["args"] is not None:
                    if isinstance(fn["arguments"], str):
                        call["args"] += fn["arguments"]
                    else:
                        call["args"] = None  # a bad fragment invalidates the call

    def drain(self):
        """Validate the whole batch before releasing the first call."""
        out = []
        for index in self._order:
            call = self._calls[index]
            out.append(_validated_tool_call(call["id"], call["name"], call["args"]))
        self._calls = {}
        self._order = []
        return out


def _parse_cost_string(value):
    """The gateway's own per-response ``"cost"`` as a float, or None.

    Accepts str/int/float; the numeric value must be finite and >= 0. Anything
    else (missing, ``"abc"``, negative, NaN, inf) is treated as absent so an
    upstream accounting quirk can never produce a negative or invented bill."""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if result != result or result in (float("inf"), float("-inf")) or result < 0:
        return None
    return result


def parse_openai_events(lines, ctx):
    """Decoded SSE lines -> normalized event tuples (see module docstring).

    Written against the measured wire (2026-08-07), which varies by model:

    * ``delta.content`` arrives as JSON ``null`` on every reasoning chunk, not
      as an empty string; ``reasoning_content`` and ``tool_calls`` are likewise
      nullable. Every field read is therefore type-checked, never truthiness-
      checked on an assumed string.
    * ``delta.reasoning_content`` is the primary reasoning channel and needs no
      request parameter to enable: DeepSeek streams it per token, GLM per
      phrase, Kimi per token. It always precedes content/tool_calls.
    * ``choices`` can be an EMPTY LIST on a trailing usage-only chunk (GLM), so
      ``choices[0]`` is never indexed unconditionally.
    * ``usage`` can arrive TWICE with the same turn's numbers (once on the
      finish_reason chunk, once on the trailing chunk). It is overwritten, never
      accumulated — summing would double every bill.
    * tool calls arrive either incrementally (DeepSeek/Kimi: id+name once, then
      ``arguments`` one fragment at a time) or complete in a single chunk (GLM).
      One per-index buffer that pins id/name on first sight and appends
      arguments covers both.
    * ``[DONE]`` terminates. The gateway emits one more frame after it
      (``{"choices":[],"cost":"0"}``). After [DONE] the parser drains that one
      trailing frame and pulls its top-level ``"cost"`` into the done payload
      as ``observed_cost_usd`` -- the gateway's OWN accounting, kept as a
      separate observed field and never merged with the token-cost estimate.
    * inline {"error": ...} chunks raise OpencodeError.
    """
    design = ctx.get("base_url") == opendesign.BASE_URL
    pending_usage = None
    finish_reason = None
    tools = _ToolCallBuffer()
    heartbeat = heartbeat_interval_s()
    next_ping = time.monotonic() + heartbeat
    data_lines = []
    data_size = 0
    # Bound both buffered bytes and repeated parsing of incomplete fragments.
    max_data_bytes = 1024 * 1024
    max_data_lines = 256

    def _append_data(parts, value, size):
        size += len(value.encode("utf-8")) + bool(parts)
        if size > max_data_bytes or len(parts) >= max_data_lines:
            return None
        parts.append(value)
        return size

    def _complete_data(parts):
        # Compatibility with the measured separator-less gateway: only a
        # COMPLETE JSON value (or [DONE]) can end at the next data line.
        # Otherwise SSE data fields belong to one event, joined with newlines.
        data = "\n".join(parts)
        if data == "[DONE]":
            return True
        try:
            json.loads(data)
        except ValueError:
            return False
        return True

    def _data_value(line):
        value = line[5:]
        return value[1:] if value.startswith(" ") else value

    def _drain_post_done_cost(tail, primed=None):
        """Bounded drain over the same line iterator after [DONE]: capture the
        FIRST complete SSE data frame's top-level ``"cost"``, then stop --
        before the frame if a comment line (heartbeat = >=5s upstream silence)
        or the iterator ends first.

        ``primed`` hands over a ``data:`` line the main loop already consumed
        (the back-to-back wire emits the cost frame's first line immediately
        after [DONE], and that line is read in the same iteration that got the
        [DONE] flush -- it must not be lost).

        The post-DONE frame is the gateway's own accounting
        (``{"choices":[],"cost":"0"}``) and is NOT routed through ``_flush``:
        only ``"cost"`` is read, usage/choices/anything else in the frame are
        ignored. Returns a finite float >= 0, or None."""
        post_done_lines = []
        post_done_size = 0

        def _frame_cost():
            try:
                parsed = json.loads("\n".join(post_done_lines))
            except ValueError:
                return None
            if isinstance(parsed, dict):
                return _parse_cost_string(parsed.get("cost"))
            return None

        if primed is not None:
            post_done_size = _append_data(post_done_lines, _data_value(primed), 0)
            if post_done_size is None:
                return None
        for tail_line in tail:
            if tail_line == "":
                if post_done_lines:
                    return _frame_cost()
                continue
            if tail_line.startswith(":"):
                return None  # heartbeat: post-DONE silence, give up
            if tail_line.startswith("data:"):
                if post_done_lines and _complete_data(post_done_lines):
                    return _frame_cost()  # back-to-back framing: frame done
                value = _data_value(tail_line)
                if post_done_lines and _complete_data([value]):
                    return None  # broken cost frame before a new complete frame
                post_done_size = _append_data(post_done_lines, value, post_done_size)
                if post_done_size is None:
                    return None
        if post_done_lines:
            return _frame_cost()
        return None

    def _check_design_choices(choices):
        nonlocal finish_reason
        # The renderer consumes choice zero, but no choice may contradict
        # the single completion or add text after it.
        for choice in choices:
            if not isinstance(choice, dict):
                continue
            reason = choice.get("finish_reason")
            if finish_reason is not None:
                delta = choice.get("delta")
                if not isinstance(delta, dict):
                    delta = choice.get("message")
                if reason is not None or (isinstance(delta, dict) and any(
                        delta.get(k) for k in ("content", "reasoning_content", "reasoning", "tool_calls"))):
                    raise OpencodeError(502, "Contradictory OpenDesign stream after completion",
                                        kind="incomplete")
            elif reason is not None:
                if reason not in ("stop", "tool_calls"):
                    raise OpencodeError(502, f"Incomplete OpenDesign response ({reason})", kind="incomplete")
                finish_reason = reason

    def _flush(data):
        nonlocal pending_usage, finish_reason, next_ping
        if data == "[DONE]":
            return "stop"
        try:
            chunk = json.loads(data)
        except ValueError:
            # A terminal marker cannot repair a lost answer. Fail explicitly
            # rather than silently returning an empty successful response.
            raise OpencodeError(502, "%s chat stream contains invalid JSON" % _LABEL)
        if not isinstance(chunk, dict):
            return None

        err = chunk.get("error")
        if isinstance(err, (dict, str)):
            # In-band refusals name the lane that sent them: this parser runs
            # for the shared wire too (CommandCode).
            raise error_from_upstream(err, data,
                                      label=provider_label(ctx.get("base_url")))

        expected_design_model = ctx.get('wire_model') or opendesign.MODEL
        if design and 'model' in chunk and chunk['model'] is not None:
            if not isinstance(chunk['model'], str) or chunk['model'].split('/')[-1] != expected_design_model:
                raise OpencodeError(502, 'OpenDesign Go returned a different model')
        events = []
        usage = chunk.get("usage")
        if isinstance(usage, dict):
            # Overwrite, never accumulate: the same totals are re-sent on the
            # trailing usage-only chunk, and the later copy is the more complete
            # one (GLM fills in cached_tokens only on the second frame).
            pending_usage = usage_from_openai(usage)
            events.append(("usage", pending_usage))

        choices = chunk.get("choices")
        if not isinstance(choices, list) or not choices:
            return events or None
        if design:
            _check_design_choices(choices)
        choice = choices[0]
        if not isinstance(choice, dict):
            return events or None
        reason = choice.get("finish_reason")
        if not design and isinstance(reason, str) and reason:
            finish_reason = reason
        delta = choice.get("delta")
        if not isinstance(delta, dict):
            # Non-streaming shape echoed onto an SSE frame: honor `message`.
            delta = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        thinking = _delta_text(delta, ("reasoning_content", "reasoning"))
        if thinking:
            events.append(("thinking", thinking))
        text = delta.get("content")
        if isinstance(text, list):
            # Some gateways send content as parts even on the delta.
            text = "".join(p.get("text", "") for p in text
                           if isinstance(p, dict) and p.get("type") == "text")
        if isinstance(text, str) and text:
            events.append(("text", text))
        calls = delta.get("tool_calls")
        tools.observe(calls)
        # Busy argument streams never trigger _heartbeat_lines' idle timeout,
        # but nothing executable may escape while they are still in progress.
        if calls and not events and heartbeat > 0 and time.monotonic() >= next_ping:
            next_ping = time.monotonic() + heartbeat
            events.append(("ping", None))
        return events or None

    stopped = False
    drain_prime = None
    lines_iter = iter(lines)
    for line in lines_iter:
        if stopped:
            break
        if line == "":
            if not data_lines:
                continue
            result = _flush("\n".join(data_lines))
            data_lines = []
            data_size = 0
            if result == "stop":
                stopped = True
                break
            if result:
                for ev in result:
                    yield ev
        elif line.startswith(":"):
            # SSE comment keepalive -> forward as a ping so Claude Code sees
            # liveness. Blank frame separators only flush accumulated data.
            yield ("ping", None)
        elif line.startswith("data:"):
            # The Go gateway also sends complete JSON frames back-to-back
            # without blank separators. Keep that compatibility, but do not
            # mistake an incomplete JSON fragment for a complete SSE event.
            if data_lines and _complete_data(data_lines):
                result = _flush("\n".join(data_lines))
                data_lines = []
                data_size = 0
                if result == "stop":
                    # The back-to-back wire reads this line in the same
                    # iteration that flushed [DONE]; it is the cost frame's
                    # first line, so hand it to the post-DONE drain.
                    stopped = True
                    drain_prime = line
                    break
                if result:
                    for ev in result:
                        yield ev
            value = _data_value(line)
            if data_lines and _complete_data([value]):
                # A new complete frame cannot continue the broken one. Stop
                # before merging it or consuming the rest of the answer.
                raise OpencodeError(502, "%s chat stream contains invalid JSON" % _LABEL)
            if design and value == "[DONE]":
                stopped = True
                break
            data_size = _append_data(data_lines, value, data_size)
            if data_size is None:
                raise OpencodeError(502, "%s chat stream contains invalid JSON" % _LABEL)
        # "event:" lines carry nothing on this wire -> ignored

    if data_lines and not stopped:  # stream ended without a trailing blank line
        result = _flush("\n".join(data_lines))
        if result == "stop":
            stopped = True
        elif result:
            for ev in result:
                yield ev

    # EOF is not completion: do not turn truncated arguments into a runnable
    # tool call. A finish_reason alone is valid even without trailing [DONE].
    # A tool-only step may terminate with tool_calls. The drain below still
    # requires a nonempty batch of complete, parseable calls for that reason.
    if design and finish_reason not in ("stop", "tool_calls"):
        raise OpencodeError(502, "OpenDesign stream ended without terminal finish_reason", kind="incomplete")
    if not stopped and finish_reason is None:
        raise OpencodeError(
            502, "%s chat stream ended before a terminal event "
                 "(finish_reason or [DONE])" % _LABEL)

    stop_reason = FINISH_REASON_MAP.get(finish_reason or "", "end_turn")
    # Length is authoritative even if a truncated turn happens to parse.
    if stop_reason != "max_tokens":
        calls = tools.drain()
        if not calls and stop_reason == "tool_use":
            raise OpencodeError(502, "OpenCode stream ended without a tool call")
        for call in calls:
            stop_reason = "tool_use"
            yield ("tool_call", call)
    done = {"stop_reason": stop_reason, "usage": pending_usage or dict(ZERO_USAGE)}
    if stopped and not design:
        # [DONE] received: the gateway emits one more data frame carrying the
        # observed "cost". Drain it over the SAME (already partially consumed)
        # line iterator before yielding done; a heartbeat comment or stream end
        # aborts the drain. Only "cost" is captured -- it is the gateway's own
        # accounting, kept separate from the token-derived estimate.
        observed_cost = _drain_post_done_cost(lines_iter, primed=drain_prime)
        if observed_cost is not None:
            done["observed_cost_usd"] = observed_cost
    yield ("done", done)


# ---------------------------------------------------------------------------
# Upstream call with bounded retry
# ---------------------------------------------------------------------------

class _RetryableFailure(Exception):
    """Internal: transient upstream failure that the retry loop may re-attempt."""

    def __init__(self, error, headers=None):
        super().__init__(error.message)
        self.error = error
        self.headers = headers


# The Responses wire goes COMPLETELY silent while muse reasons (no summary
# text, no interim events — measured 2026-08-21), and Claude Code's
# no-progress detector kills streams that look dead. So the bridge generates
# its own liveness: a reader thread pulls upstream lines while the consumer
# side emits a synthetic SSE comment whenever the upstream has said nothing
# for HEARTBEAT_S. The parsers already map comment lines to pings, and the
# renderer maps pre-content pings to zero-width thinking deltas.
HEARTBEAT_DEFAULT_S = 5.0
_HEARTBEAT_ENV = "OPENCODE_HEARTBEAT_S"
_HEARTBEAT_LINE = ": bridge-heartbeat"
_HEARTBEAT_DONE = object()


def heartbeat_interval_s():
    raw = os.environ.get(_HEARTBEAT_ENV, "")
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return HEARTBEAT_DEFAULT_S
    return max(0.0, value)


def _heartbeat_lines(lines, interval_s=None, on_cancel=None):
    """Wrap a blocking line iterator so silence still produces liveness.

    ``on_cancel`` must unblock the source's read (e.g. kill its relay). The
    reader owns/closes the iterator; closing a running generator from the
    consumer thread is not safe. Buffer at most 64 lines for a slow consumer.
    0 (or a negative env value) disables the reader thread."""
    interval_s = heartbeat_interval_s() if interval_s is None else interval_s
    if interval_s <= 0:
        try:
            yield from lines
        finally:
            if on_cancel is not None:
                on_cancel()
        return
    import queue as _queue
    q = _queue.Queue(maxsize=64)
    cancelled = threading.Event()

    def _put(item):
        while not cancelled.is_set():
            try:
                q.put(item, timeout=0.05)
                return True
            except _queue.Full:
                pass
        return False

    def _reader():
        try:
            for line in lines:
                if not _put(line):
                    return
        except BaseException as e:
            # A mid-stream transport abort must PROPAGATE, never read as a
            # clean end: the caller's no-retry-after-partial-output contract
            # depends on seeing the exception.
            _put(e)
        finally:
            close = getattr(lines, "close", None)
            if close is not None:
                close()
            _put(_HEARTBEAT_DONE)

    thread = threading.Thread(target=_reader, name="opencode-stream-reader",
                              daemon=True)
    thread.start()
    try:
        while True:
            try:
                item = q.get(timeout=interval_s)
            except _queue.Empty:
                yield _HEARTBEAT_LINE
                continue
            if item is _HEARTBEAT_DONE:
                return
            if isinstance(item, BaseException):
                raise item
            yield item
    finally:
        cancelled.set()
        try:
            if on_cancel is not None:
                on_cancel()
        finally:
            thread.join(timeout=1.0)


def _unblock_http_read(resp):
    """Wake a reader thread blocked in this response's socket read.

    Closing the response from the consumer thread is not enough on macOS: a
    recv() blocked in another thread keeps waiting until the peer sends, so a
    cancelled silent stream left its reader thread behind (Mac test gate,
    2026-12-17). shutdown() wakes it on every OS. A stream read to its end is
    left alone so its connection can return to the pool; a cancelled one is
    never reused anyway (httpx closes a response once it is read to its end)."""
    if getattr(resp, "is_closed", True):
        return
    try:
        stream = resp.extensions.get("network_stream")
        sock = stream.get_extra_info("socket") if stream is not None else None
        if sock is not None:
            sock.shutdown(socket.SHUT_RDWR)
    except (OSError, AttributeError):
        pass


def _retry_after_s(headers):
    if headers is None:
        return None
    try:
        raw = headers.get("retry-after")
    except Exception:
        return None
    if not raw:
        return None
    raw = raw.strip()
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
        return max(0.0, dt.timestamp() - time.time())
    except (TypeError, ValueError):
        return None


# An upstream that cannot set Retry-After often still says the wait in prose.
# Pinned shapes: "retry in 10 seconds", "retry again in 2 minutes",
# "try again in 1 hour".
_BODY_RETRY_HINT_RE = re.compile(
    r"(?:retry(?:\s+again)?|try\s+again)\s+in\s+(\d+(?:\.\d+)?)\s*"
    r"(seconds|second|secs|sec|s|minutes|minute|mins|min|m|hours|hour|hrs|hr|h)\b",
    re.IGNORECASE)

_RETRY_HINT_UNITS = {
    "s": 1.0, "sec": 1.0, "secs": 1.0, "second": 1.0, "seconds": 1.0,
    "m": 60.0, "min": 60.0, "mins": 60.0, "minute": 60.0, "minutes": 60.0,
    "h": 3600.0, "hr": 3600.0, "hrs": 3600.0, "hour": 3600.0, "hours": 3600.0,
}


def _body_retry_hint_s(body_text):
    """Largest upstream-stated wait in the body, or None."""
    if not body_text:
        return None
    best = None
    for raw, unit in _BODY_RETRY_HINT_RE.findall(body_text):
        try:
            value = float(raw) * _RETRY_HINT_UNITS[unit.lower()]
        except (ValueError, KeyError):
            continue
        if value > 0 and (best is None or value > best):
            best = value
    return best


def _header_retry_after_s(headers, now):
    if headers is None:
        return None
    raw = None
    try:
        raw = headers.get("retry-after")
    except Exception:
        return None
    if raw is None:
        # httpx.Headers is case-insensitive; a plain-dict caller is not.
        try:
            for key, value in dict(headers).items():
                if str(key).lower() == "retry-after":
                    raw = value
                    break
        except Exception:
            return None
    if raw is None:
        return None
    raw = str(raw).strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        try:
            dt = parsedate_to_datetime(raw)
        except (TypeError, ValueError):
            return None
        if dt is None:
            return None
        try:
            value = dt.timestamp() - now
        except (OverflowError, OSError, ValueError):
            return None
    # 0 or negative means "no information", not "retry immediately".
    return value if value > 0 else None


def refine_retry_after_s(headers, body_text=None, now=None):
    """float | None — seconds to wait, refined at the HTTP boundary. NO upper
    clamp: the account-cooldown axis and the 30s transient-sleep axis are
    separate, so RETRY_MAX_S must never leak into this number.

    Deliberately NOT ``_retry_after_s``: that one feeds ``_retry_delay_s``'s
    clamped in-request sleep and keeps its existing behaviour untouched."""
    now = time.time() if now is None else now
    candidates = [c for c in (_header_retry_after_s(headers, now),
                              _body_retry_hint_s(body_text)) if c is not None]
    return max(candidates) if candidates else None


def _retry_delay_s(attempt, headers=None):
    ra = _retry_after_s(headers)
    if ra is not None:
        return min(ra, RETRY_MAX_S)
    exp = min(RETRY_BASE_S * (2 ** attempt), RETRY_MAX_S)
    return exp * (0.8 + random.random() * 0.4)  # jitter


def _error_body(resp):
    limit = 65536
    if not callable(getattr(resp, "iter_bytes", None)):
        body = resp.read()[:limit]
    else:
        body = bytearray()
        for chunk in resp.iter_bytes():
            body.extend(chunk[:limit - len(body)])
            if len(body) == limit:
                break
    return body.decode("utf-8", "replace")[:4000]


def _design_byte_lines(chunks):
    """Split bytes before decoding so Unicode line separators stay in JSON."""
    pending = bytearray()
    eol = re.compile(rb"\r\n?|\n")
    after_cr = False

    def append(chunk, start, end):
        if len(pending) + end - start > 1024 * 1024:
            raise OpencodeError(502, "Oversized OpenDesign stream line", kind="incomplete")
        pending.extend(chunk[start:end])

    for chunk in chunks:
        if not chunk:
            continue
        # A CR ends the line immediately, even if the LF arrives later.
        start = 1 if after_cr and chunk.startswith(b"\n") else 0
        after_cr = chunk.endswith(b"\r")
        for match in eol.finditer(chunk, start):
            append(chunk, start, match.start())
            yield pending.decode("utf-8", "replace")
            pending.clear()
            start = match.end()
        append(chunk, start, len(chunk))
    if pending:
        yield pending.decode("utf-8", "replace")


def _design_lines(resp):
    lines = (_design_byte_lines(resp.iter_bytes()) if callable(getattr(resp, "iter_bytes", None))
             else resp.iter_lines())
    for line in lines:
        yield line
        # The heartbeat reader runs ahead of the parser. Do not issue
        # another socket read after the terminal marker.
        if line in ("data: [DONE]", "data:[DONE]"):
            return


def _attempt_stream(req, ctx):
    """One upstream attempt. Yields events on success. Raises _RetryableFailure
    for transient failures (network / retryable status before any substantive
    event was yielded) and OpencodeError for final ones."""
    design = ctx.get('base_url') == opendesign.BASE_URL
    try:
        with client.stream("POST", req["url"], headers=req["headers"],
                           json=req["payload"]) as resp:
            if design and resp.status_code != 200 and resp.status_code < 400:
                raise OpencodeError(resp.status_code, "Unexpected OpenDesign HTTP status")
            if resp.status_code >= 400:
                text = _error_body(resp)
                # OpenDesign's error body must never enter OpenCode gate state.
                if not design and is_region_error(text):
                    _note_gate_from_traffic(
                        ctx["wire_model"], GATE_GATED,
                        message=_upstream_message(text) or text,
                        url=region_opt_in_url(text))
                elif not design and resp.status_code in (500, 502, 503, 504):
                    # Queue congestion (measured 503 storms on the muse lane,
                    # 2026-08-20) demotes a volatile gate to unknown, so the
                    # position seat retreats to its canonical model for the
                    # NEXT turn instead of feeding every spawn into the storm.
                    # The background probe restores "clear" once it passes.
                    _note_gate_from_traffic(
                        ctx["wire_model"], GATE_UNKNOWN,
                        message=_upstream_message(text)
                        or ("HTTP %d" % resp.status_code))
                # Classify ONCE, here, from raw status/headers/body — never by
                # re-parsing the cooked, redacted text of safe_error_message —
                # and carry the result structurally on the exception so the
                # account-cooldown decision point can read it.
                # ``rule`` records WHICH rule decided ``kind``, so a real cap
                # body whose wording matches neither vocabulary is visible as
                # "default:unclassified-429" instead of looking like an
                # ordinary throttle.
                kind, rule = classify_upstream_failure_detail(
                    resp.status_code, text, headers=resp.headers)
                err = OpencodeError(
                    resp.status_code,
                    safe_error_message(resp.status_code, text,
                                       label=provider_label(ctx.get("base_url"))),
                    kind=kind,
                    retry_after_s=refine_retry_after_s(resp.headers, text),
                    rule=rule,
                    excerpt=failure_excerpt(text))
                retryable = (resp.status_code in RETRYABLE_STATUSES
                             and kind is not FailureKind.ACCOUNT_USAGE_LIMIT
                             and not is_plan_window_refusal(text))
                if retryable:
                    raise _RetryableFailure(err, resp.headers)
                raise err
            # A 2xx means every per-request gate (geo check included) passed.
            if not design:
                _note_gate_from_traffic(ctx["wire_model"], GATE_CLEAR)
            parser = (opencode_responses.parse_responses_events
                      if ctx.get("wire") == "responses" else parse_openai_events)
            yielded_substantive = False
            try:
                lines = _design_lines(resp) if design else resp.iter_lines()
                for ev in parser(_heartbeat_lines(lines, on_cancel=lambda: _unblock_http_read(resp)), ctx):
                    # Keepalive pings are forwarded immediately and duplicates
                    # are harmless, so a transport abort after pings only may
                    # still use the bounded retry path. Any substantive event
                    # forbids replay: it would duplicate downstream content.
                    if ev[0] != "ping":
                        yielded_substantive = True
                    yield ev
            except httpx.HTTPError as e:
                err = OpencodeError(502, "%s stream aborted: %s" % (_LABEL, type(e).__name__))
                if yielded_substantive:
                    raise err
                raise _RetryableFailure(err)
            return
    except httpx.HTTPError as e:
        raise _RetryableFailure(
            OpencodeError(502, "%s connection failed: %s" % (_LABEL, type(e).__name__)))


def iter_events(body, auth_provider, attempts=None, session_id=None,
                on_substantive=None, base_url=None, wire_model=None,
                extra_headers=None):
    """Full upstream leg: build the request, POST it, and yield normalized event
    tuples. Retries transient failures (network errors, 5xx, and 429s that are
    not a spent subscription cap) up to RETRY_ATTEMPTS times with Retry-After /
    jittered backoff. Raises OpencodeError before the first yield on failure so
    callers can prime with next() to decide the HTTP status.

    ``attempts`` overrides the retry budget: a caller holding a standby
    fallback (the position seat) wants a SHORT ladder, because retreating to
    the fallback beats waiting out a congestion storm.

    No-retry-after-partial-output: retries apply only before the first
    substantive event of an attempt is yielded.

    ``on_substantive`` is a zero-argument callback fired EXACTLY ONCE, across
    all attempts, just before the first non-ping event is yielded. It exists
    because the in-band failure path loses that fact otherwise: an error frame
    delivered inside a 200 stream raises OpencodeError out of the parser loop,
    ``_attempt_stream`` catches only ``httpx.HTTPError``, and its local
    ``yielded_substantive`` dies with the exception — so a cap arriving in-band
    is labelled correctly yet can never tell the account axis whether output
    had started. Living here, one level up, the fact outlives the attempt.
    ``None`` (the default) leaves behaviour unchanged.

    Credentials are read ONCE PER ATTEMPT, not once per generator (pool
    contract §1.2): the re-read is what notices a key rotated mid-ladder, and
    a ``StaleCredential`` from it is deliberately not caught here — it is a
    re-selection signal for the caller, not an upstream failure, so it must
    neither be converted into an ``OpencodeError`` nor spend a retry attempt.
    The payload is still converted once: only the auth headers are refreshed
    (see ``reauth_headers``).
    """
    req = None
    ctx = None
    last_error = None
    substantive_seen = False
    if attempts is None:
        attempts = RETRY_ATTEMPTS if _retry_enabled() else 1
    attempts = max(1, int(attempts))
    for attempt in range(attempts):
        # Immediately before the attempt, and never cached in a local that
        # outlives it. Raises StaleCredential straight out of the generator.
        auth = auth_provider.get() or {}
        if req is None:
            req = build_request(body, auth, session_id=session_id,
                                  base_url=base_url, wire_model=wire_model)
            # Trusted caller-selected headers (e.g. CommandCode's ZDR opt-in)
            # survive both wire builders and credential refreshes on retries.
            req["headers"].update(extra_headers or {})
            ctx = req["context"]
        else:
            req["headers"] = reauth_headers(req["headers"], auth)
        try:
            for ev in _attempt_stream(req, ctx):
                # Same rule the replay guard uses: a ping is not substantive.
                # An attempt that produced pings only is still replayable, and
                # the replay's pings merely duplicate pings downstream (which
                # is harmless) — so the flag must NOT be re-armed per attempt.
                # Fired before the yield: a consumer that never resumes this
                # generator must not be able to swallow the notification.
                if not substantive_seen and ev[0] != "ping":
                    substantive_seen = True
                    if on_substantive is not None:
                        on_substantive()
                yield ev
            return
        except _RetryableFailure as f:
            last_error = f.error
            # Even closing the HTTP stream can fail after delivered output.
            if substantive_seen or attempt == attempts - 1:
                raise f.error
            time.sleep(_retry_delay_s(attempt, f.headers))
    raise last_error or OpencodeError(502, "%s request failed" % _LABEL)


# ---------------------------------------------------------------------------
# Events -> Anthropic response (buffered + streaming renderers)
# ---------------------------------------------------------------------------

def collect_response(events, original_model):
    """Buffered (nonstream) Anthropic message from the event stream."""
    thinking_parts = []
    text_parts = []
    tool_calls = []
    done = None
    for kind, payload in events:
        if kind == "thinking":
            thinking_parts.append(payload)
        elif kind == "text":
            text_parts.append(payload)
        elif kind == "tool_call":
            tool_calls.append(payload)
        elif kind == "done":
            done = payload
        # ping / usage folded into done
    content = []
    if thinking_parts:
        content.append({"type": "thinking", "thinking": "".join(thinking_parts), "signature": ""})
    if text_parts:
        content.append({"type": "text", "text": "".join(text_parts)})
    for call in tool_calls:
        content.append({
            "type": "tool_use", "id": call["id"], "name": call["name"], "input": call["input"],
        })
    if not content:
        content = [{"type": "text", "text": ""}]
    stop_reason = (done or {}).get("stop_reason") or ("tool_use" if tool_calls else "end_turn")
    usage = (done or {}).get("usage") or dict(ZERO_USAGE)
    return {
        "id": "msg_%s" % uuid.uuid4().hex,
        "type": "message",
        "role": "assistant",
        "model": original_model,
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage,
    }


class SSEWriter:
    def __init__(self, wfile):
        self.w = wfile

    def event(self, name, obj):
        self.w.write(
            ("event: %s\ndata: %s\n\n" % (name, json.dumps(obj, ensure_ascii=False))).encode("utf-8")
        )
        self.w.flush()


def stream_to_anthropic(wfile, events, original_model, normalize_overflow=None):
    """Live-streams normalized events as Anthropic Messages SSE — the same
    protocol, block bookkeeping and error surface as the codex and antigravity
    legs. ``normalize_overflow`` is the proxy's neutral guard-aware callback
    ``(message, status) -> canonical_message | None``; kept as a parameter (not
    an import) so the backend never imports the proxy."""
    w = SSEWriter(wfile)
    msg_id = "msg_%s" % uuid.uuid4().hex
    w.event("message_start", {
        "type": "message_start",
        "message": {
            "id": msg_id, "type": "message", "role": "assistant",
            "model": original_model, "content": [],
            "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        },
    })

    state = {"idx": -1, "open": None, "has_content": False}
    done = None

    def close_block():
        if state["open"] is None:
            return
        if state["open"] == "thinking":
            w.event("content_block_delta", {
                "type": "content_block_delta", "index": state["idx"],
                "delta": {"type": "signature_delta", "signature": ""},
            })
        w.event("content_block_stop", {"type": "content_block_stop", "index": state["idx"]})
        state["open"] = None

    def ensure_block(t):
        if state["open"] == t:
            return
        close_block()
        state["idx"] += 1
        state["open"] = t
        cb = {"type": "thinking", "thinking": "", "signature": ""} if t == "thinking" \
            else {"type": "text", "text": ""}
        w.event("content_block_start", {
            "type": "content_block_start", "index": state["idx"], "content_block": cb,
        })

    try:
        for kind, payload in events:
            if kind == "ping":
                if not state["has_content"]:
                    # Pre-content window: Claude Code's no-progress detector
                    # ignores ping events, so emit a minimal thinking_delta
                    # (zero-width space) to keep the idle timeout at bay.
                    ensure_block("thinking")
                    w.event("content_block_delta", {
                        "type": "content_block_delta", "index": state["idx"],
                        "delta": {"type": "thinking_delta", "thinking": "​"},
                    })
                else:
                    w.event("ping", {"type": "ping"})
            elif kind == "thinking":
                state["has_content"] = True
                ensure_block("thinking")
                w.event("content_block_delta", {
                    "type": "content_block_delta", "index": state["idx"],
                    "delta": {"type": "thinking_delta", "thinking": payload},
                })
            elif kind == "text":
                state["has_content"] = True
                ensure_block("text")
                w.event("content_block_delta", {
                    "type": "content_block_delta", "index": state["idx"],
                    "delta": {"type": "text_delta", "text": payload},
                })
            elif kind == "tool_call":
                state["has_content"] = True
                close_block()
                state["idx"] += 1
                w.event("content_block_start", {
                    "type": "content_block_start", "index": state["idx"],
                    "content_block": {
                        "type": "tool_use", "id": payload["id"],
                        "name": payload["name"], "input": {},
                    },
                })
                w.event("content_block_delta", {
                    "type": "content_block_delta", "index": state["idx"],
                    "delta": {"type": "input_json_delta",
                              "partial_json": json.dumps(payload["input"], ensure_ascii=False)},
                })
                w.event("content_block_stop", {"type": "content_block_stop", "index": state["idx"]})
            elif kind == "done":
                done = payload
            # "usage" events are informational; the done event carries usage
    except (OpencodeError, OpencodeAuthError) as e:
        close_block()
        message = str(e)
        status = getattr(e, "status", 401 if isinstance(e, OpencodeAuthError) else 502)
        etype = {
            401: "authentication_error",
            403: "permission_error",
            429: "rate_limit_error",
            400: "invalid_request_error",
        }.get(status, "api_error")
        if normalize_overflow is not None:
            try:
                norm = normalize_overflow(message, status)
            except Exception:
                norm = None
            if norm is not None:
                message, etype = norm, "invalid_request_error"
        w.event("error", {"type": "error", "error": {"type": etype, "message": message}})
        return "error"

    close_block()
    usage = (done or {}).get("usage") or dict(ZERO_USAGE)
    stop_reason = (done or {}).get("stop_reason") or "end_turn"
    w.event("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": stop_reason, "stop_sequence": None},
        "usage": usage,
    })
    w.event("message_stop", {"type": "message_stop"})
    return "done"


# ---------------------------------------------------------------------------
# Token counting (documented estimate: the gateway has no count endpoint)
# ---------------------------------------------------------------------------

# Flat per-image cost. 258 was the CCA leg's figure, carried over while this
# lane could not take pixels at all; DeepSeek documents its own cap at 384
# tokens per image (billable, after its own resize), and the estimate guards a
# context window, so the documented ceiling is the honest number now that
# images actually ride (vision opened 2026-09-18).
_IMAGE_TOKENS = 384


def count_tokens_estimate(body):
    """Conservative estimate for /v1/messages/count_tokens: chars/4 across
    system + message text + tool_use inputs + tool_result text + tool schemas,
    plus a flat per-image cost."""
    body = body if isinstance(body, dict) else {}
    chars = len(flatten_system(body.get("system")))
    images = 0
    for msg in body.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            chars += len(content)
            continue
        for b in content or []:
            if not isinstance(b, dict):
                continue
            t = b.get("type")
            if t == "text":
                chars += len(b.get("text") or "")
            elif t == "image":
                images += 1
            elif t == "tool_use":
                try:
                    chars += len(json.dumps(b.get("input") or {}, ensure_ascii=False))
                except (TypeError, ValueError):
                    pass
            elif t == "tool_result":
                rc = b.get("content")
                if isinstance(rc, str):
                    chars += len(rc)
                else:
                    for rb in rc or []:
                        if not isinstance(rb, dict):
                            continue
                        if rb.get("type") == "text":
                            chars += len(rb.get("text") or "")
                        elif rb.get("type") == "image":
                            images += 1
    for t in body.get("tools") or []:
        if not isinstance(t, dict):
            continue
        chars += len(t.get("name") or "") + len(t.get("description") or "")
        try:
            chars += len(json.dumps(t.get("input_schema") or {}, ensure_ascii=False))
        except (TypeError, ValueError):
            pass
    return max(1, chars // 4 + images * _IMAGE_TOKENS)
