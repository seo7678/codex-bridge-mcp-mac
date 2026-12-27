#!/usr/bin/env python3
"""codex-bridge backend: OpenAI **Responses API** wire for OpenCode Go models.

Why this exists (measured 2026-08-21): the Go gateway's chat/completions
endpoint silently drops every reasoning-effort spelling — muse's native
5-level reasoning knob only rides the Responses API's ``reasoning:{effort}``
block (minimal 319~334 vs xhigh 615~811 reasoning tokens, non-overlapping;
Meta's own quickstart targets this endpoint). So models that need a pinned
reasoning level speak THIS wire; everything else stays on chat/completions.

The owner's standing decision (2026-08-21) refines the DeepSeek Think-Max
analog: an explicit effort (name suffix / Effort slider) is honored as the
native level, and a request that names nothing rides **xhigh** — so a bare
agent spawn gets the top level the way deepseek gets Think Max, while the
owner's own dial keeps working. Env kill switch for the whole param.

Interface (mirrors the chat-wire halves of ``backends/opencode.py``)
--------------------------------------------------------------------
  build_request(body, auth_info, wire_model, effort)
      -> {url, headers, payload, context}  (context["wire"] == "responses")
  parse_responses_events(lines, ctx)
      -> the SAME normalized event vocabulary as parse_openai_events
         ("ping" | "thinking" | "text" | "tool_call" | "usage" | "done")
  reasoning_level()             the pinned effort level ("" = param off)

Wire shape (captured live 2026-08-21, Go gateway /responses):
  * every SSE data payload carries ``type`` — dispatch needs no event: lines
  * reasoning arrives as an output_item with ``encrypted_content`` and (so
    far) an empty summary — there is no reasoning text stream, so non-text
    events are folded into pings to keep the client's idle detector fed
  * a function call's complete ``arguments`` ride output_item.done — the
    per-delta fragments are redundant and ignored
  * the gateway appends a custom ``ping`` event carrying its own ``cost``
"""
import json
import os
import uuid

from . import prompt_ledger
from . import tool_search
from .tool_result_order import order_tool_results

RESPONSES_PATH = "/responses"

# Shown once per turn when the model starts reasoning: this wire hides the
# reasoning text (summary modes measured empty 2026-08-21), so without a
# visible line the client's spinner freezes and reads as a dead stream.
REASONING_HIDDEN_NOTICE = (
    "(muse 추론 진행 중 — 이 레인은 추론 본문이 비공개라 "
    "토큰 카운터가 실시간으로 오르지 않습니다)")

# Effort policy (owner 2026-08-21, refining the deepseek Think-Max analog):
# an EXPLICIT effort — name suffix or the session Effort slider — is honored
# as the native level; a request that says nothing rides the TOP level, so a
# bare agent spawn gets xhigh the way deepseek gets Think Max, while the
# owner's own dial keeps working. The label/wire agreement is upheld one
# layer up: resolve_model's fallback for responses-wire models IS "xhigh",
# so the stats display never has to lie about what was sent.
REASONING_DEFAULT = "xhigh"
_REASONING_ENV = "OPENCODE_RESPONSES_REASONING"
_REASONING_LEVELS = ("minimal", "low", "medium", "high", "xhigh")
# Bridge effort vocabulary -> the model's native 5 levels ("max" is bridge
# vocabulary only — sending it upstream would name a level that does not
# exist, the exact measurement hole that hid this knob for a day).
_LEVEL_MAP = {"minimal": "minimal", "low": "low", "medium": "medium",
              "high": "high", "xhigh": "xhigh", "max": "xhigh"}


def reasoning_level(effort=None):
    """The native level a request will carry: env override > the resolved
    effort label > the xhigh default. "" = reasoning param off entirely
    (the model self-budgets, exactly like the chat wire today)."""
    raw = (os.environ.get(_REASONING_ENV) or "").strip().lower()
    if raw in ("off", "0", "none", "false", "disable", "disabled"):
        return ""
    if raw in _REASONING_LEVELS:
        return raw
    return _LEVEL_MAP.get(str(effort or "").strip().lower(), REASONING_DEFAULT)


# ---------------------------------------------------------------------------
# Anthropic -> Responses request conversion
# ---------------------------------------------------------------------------

def _text_part(text):
    return {"type": "input_text", "text": text}


def messages_to_input(messages, oc):
    """Anthropic messages -> Responses ``input`` items.

    * user text -> input_text parts; images -> the lane's text placeholder
    * assistant text -> output_text message items
    * assistant tool_use -> function_call items (call_id = the Anthropic id,
      so the later tool_result can name the same call)
    * user tool_result -> function_call_output items, in the call order of
      their turn (parallel results arrive in completion order and the model
      pairs outputs with calls by position; see tool_result_order)
    * thinking blocks are dropped: reasoning does not round-trip this wire
      (the upstream's own encrypted_content is not replayed in v1).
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
            text_parts = []
            calls = []
            for block in content or []:
                if not isinstance(block, dict):
                    continue
                kind = block.get("type")
                if kind == "text" and block.get("text"):
                    text_parts.append(block["text"])
                elif kind == "tool_use":
                    try:
                        args = json.dumps(
                            block.get("input") if isinstance(block.get("input"), dict)
                            else {}, ensure_ascii=False)
                    except (TypeError, ValueError):
                        args = "{}"
                    calls.append({
                        "type": "function_call",
                        "call_id": block.get("id")
                        or "call_%s" % uuid.uuid4().hex[:12],
                        "name": block.get("name") or "tool",
                        "arguments": args,
                    })
            if text_parts:
                out.append({"role": "assistant", "content": [
                    {"type": "output_text", "text": "".join(text_parts)}]})
            out.extend(calls)
            continue
        # user (and anything unknown maps to user)
        parts = []
        for block in content or []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                if block.get("text"):
                    parts.append(_text_part(block["text"]))
            elif kind == "image":
                parts.append(_text_part(oc.IMAGE_PLACEHOLDER))
            elif kind == "tool_result":
                if parts:
                    out.append({"role": "user", "content": parts})
                    parts = []
                out.append({
                    "type": "function_call_output",
                    "call_id": block.get("tool_use_id") or "",
                    "output": oc.stringify_tool_result(block.get("content")),
                })
        if parts:
            out.append({"role": "user", "content": parts})
    return out


def convert_tools(tools):
    """Anthropic tools -> Responses flat function tools (NOT nested under
    ``function`` — that is the chat wire's shape).

    Same schema fence as the chat wire: the gateway validating one wire's tool
    schemas and not the other's is not something to bet a session on."""
    from . import opencode as oc  # late import: opencode imports this module

    out = []
    for tool in tool_search.callable_tools(tools):
        if not isinstance(tool, dict) or "input_schema" not in tool:
            continue
        schema = tool.get("input_schema")
        out.append({
            "type": "function",
            "name": tool.get("name") or "tool",
            "description": tool.get("description") or "",
            "parameters": (oc.sanitize_tool_schema(schema)
                           if isinstance(schema, dict) else {"type": "object"}),
        })
    return out


def convert_tool_choice(tool_choice):
    if not isinstance(tool_choice, dict):
        return None
    kind = tool_choice.get("type")
    if kind == "auto":
        return "auto"
    if kind == "any":
        return "required"
    if kind == "none":
        return "none"
    if kind == "tool" and tool_choice.get("name"):
        return {"type": "function", "name": tool_choice["name"]}
    return None


def build_request(body, auth_info, wire_model, effort, session_id=None,
                  base_url=None):
    """Anthropic /v1/messages body -> full Responses-wire call description.
    ``wire_model``/``effort`` come pre-resolved from the caller so this
    module never re-implements alias resolution."""
    from . import opencode as oc  # late import: opencode imports this module

    instructions = oc.flatten_system(prompt_ledger.without_billing(body.get("system")))
    payload = {
        "model": wire_model,
        "input": messages_to_input(body.get("messages"), oc),
        "stream": True,
        # Never persist on the provider side; the lane's data terms are the
        # advisory's business, not a server-side transcript's.
        "store": False,
    }
    if instructions:
        payload["instructions"] = instructions.replace(
            oc.CLAUDE_CODE_IDENTITY, oc.NEUTRAL_IDENTITY)
    tools = convert_tools(body.get("tools"))
    if tools:
        payload["tools"] = tools
        choice = convert_tool_choice(body.get("tool_choice"))
        if choice is not None:
            payload["tool_choice"] = choice
    if body.get("max_tokens"):
        payload["max_output_tokens"] = body["max_tokens"]
    if body.get("temperature") is not None:
        payload["temperature"] = body["temperature"]
    if body.get("top_p") is not None:
        payload["top_p"] = body["top_p"]
    # stop_sequences have no Responses-API equivalent; dropped knowingly.
    level = reasoning_level(effort)
    if level:
        # summary:auto is accepted upstream; summaries observed empty so far,
        # but when the gateway starts emitting them they stream as thinking.
        payload["reasoning"] = {"effort": level, "summary": "auto"}

    # Either provider shape: the legacy {"api_key": ...} or an account
    # handle's ready-made auth headers (pool contract §1.2). Same helper, same
    # 401, and the same session-header arithmetic as the chat wire — the two
    # builders must agree on x-opencode-session or one conversation would
    # shard two ways.
    headers = oc.request_headers_for(oc.auth_slice(auth_info), body, session_id)
    destination = base_url or oc.OPENCODE_BASE_URL
    return {
        "url": destination.rstrip("/") + RESPONSES_PATH,
        "headers": headers,
        "payload": payload,
        "context": {
            "wire_model": wire_model,
            "effort": effort,
            "original_model": body.get("model", ""),
            "wire": "responses",
            # Named so a refusal raised deeper in the stream says which
            # gateway refused; CommandCode shares this wire too.
            "base_url": destination,
        },
    }


# ---------------------------------------------------------------------------
# Responses SSE -> normalized event tuples
# ---------------------------------------------------------------------------

def usage_from_responses(raw):
    """Responses usage -> Anthropic usage. ``input_tokens`` includes the
    cached part (subtracted out, mirroring every other leg); ``output_tokens``
    already includes reasoning, so nothing is added twice."""
    from . import opencode as oc
    if not isinstance(raw, dict):
        return dict(oc.ZERO_USAGE)

    def _n(value):
        return value if isinstance(value, int) and value >= 0 else 0

    prompt = _n(raw.get("input_tokens"))
    details = raw.get("input_tokens_details")
    cached = _n(details.get("cached_tokens")) if isinstance(details, dict) else 0
    return {
        "input_tokens": max(0, prompt - cached),
        "output_tokens": _n(raw.get("output_tokens")),
        "cache_read_input_tokens": cached,
        "cache_creation_input_tokens": 0,
    }


def parse_responses_events(lines, ctx):
    """Decoded SSE lines -> normalized event tuples (same vocabulary as the
    chat wire's parser, so ``stream_to_anthropic`` / ``collect_response``
    need no changes).

    Captured wire facts (2026-08-21) this parser leans on:
      * every data payload has ``type`` — the ``event:`` lines are redundant
      * function calls are taken from ``response.output_item.done`` (complete
        arguments), never assembled from deltas
      * anything that is not text/thinking/tool/terminal folds into a ping,
        which keeps the client's no-progress detector fed through silent
        reasoning stretches (no reasoning text streams on this wire today)
      * the gateway appends ONE custom event after the terminal response
        (``{"type":"ping","cost":"0"}``); its top-level ``"cost"`` travels to
        the done payload as ``observed_cost_usd`` -- the gateway's own
        accounting, kept apart from the token-cost estimate.
    """
    from . import opencode as oc

    tool_items = []
    started_calls = 0
    pending_usage = None
    stop_reason = None
    notice_sent = False
    data_lines = []

    def _flush(data):
        nonlocal started_calls, pending_usage, stop_reason, notice_sent
        if data == "[DONE]":  # not observed on this wire; tolerated anyway
            return None
        try:
            payload = json.loads(data)
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        kind = payload.get("type")

        if kind == "error" or isinstance(payload.get("error"), (dict, str)):
            error = payload.get("error")
            # In-band refusals name the lane that sent them: this parser runs
            # for the shared wire too (CommandCode reaches /responses there).
            if isinstance(error, (dict, str)):
                raise oc.error_from_upstream(
                    error, data, label=oc.provider_label(ctx.get("base_url")))
            raise oc.error_from_upstream(
                payload, label=oc.provider_label(ctx.get("base_url")))

        if kind == "response.output_text.delta":
            delta = payload.get("delta")
            return [("text", delta)] if isinstance(delta, str) and delta else None
        if kind == "response.reasoning_summary_text.delta":
            delta = payload.get("delta")
            return [("thinking", delta)] if isinstance(delta, str) and delta else None
        if kind == "response.output_item.added":
            item = payload.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                started_calls += 1
            if (not notice_sent and isinstance(item, dict)
                    and item.get("type") == "reasoning"):
                # The upstream hides reasoning text on this wire, so the
                # client's live token counter cannot move while the model
                # thinks. One visible line makes the silence legible instead
                # of looking like a dead stream. Never replayed upstream:
                # every converter drops thinking blocks.
                notice_sent = True
                return [("thinking", REASONING_HIDDEN_NOTICE)]
            return [("ping", None)]
        if kind == "response.output_item.done":
            item = payload.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                # item.done can still be followed by response.incomplete,
                # a failure or EOF. Nothing executable until response.completed.
                tool_items.append(item)
            return [("ping", None)]
        if kind in ("response.completed", "response.incomplete",
                    "response.failed"):
            response = payload.get("response")
            response = response if isinstance(response, dict) else {}
            if kind == "response.failed":
                raise oc.error_from_upstream(
                    response.get("error"),
                    label=oc.provider_label(ctx.get("base_url")))
            events = []
            if kind == "response.completed" and not terminal_seen:
                if started_calls > len(tool_items):
                    raise oc.OpencodeError(502, "OpenCode stream contains unfinished tool calls")
                for item in tool_items:
                    if item.get("status") not in (None, "completed"):
                        raise oc.OpencodeError(502, "OpenCode stream contains unfinished tool calls")
                    call = oc._validated_tool_call(item.get("call_id") or item.get("id"),
                                                   item.get("name"), item.get("arguments"))
                    events.append(("tool_call", call))
                stop_reason = "tool_use" if tool_items else "end_turn"
            usage = response.get("usage")
            if isinstance(usage, dict):
                pending_usage = usage_from_responses(usage)
                events.append(("usage", pending_usage))
            if kind == "response.incomplete":
                stop_reason = "max_tokens"
            return events or None
        # created / in_progress / output_item.added / argument deltas /
        # the gateway's own ping — liveness, nothing more.
        return [("ping", None)]

    # Response.completed / response.incomplete hold the done payload; the
    # gateway appends ONE more custom event AFTER the terminal response
    # ({"type":"ping","cost":"0"}). From the terminal frame on, every frame
    # keeps its current handling (a ping still yields ("ping", None) BEFORE
    # the held done) AND its top-level "cost" is checked: the first frame that
    # carries one ends the drain. A ": " comment (heartbeat: >=5s of
    # post-terminal silence) or stream end also ends it. Only "cost" is
    # captured -- the gateway's own accounting, kept apart from the
    # token-cost estimate.
    terminal_seen = False
    observed_cost = None
    lines_iter = iter(lines)

    def _flush_observed(data):
        """Flush one frame: return (events, terminal, cost) -- events keep
        current handling, terminal marks the response-terminal frame, cost is
        the top-level 'cost' when the frame carries one (else None)."""
        events_result = _flush(data)
        terminal_flag = False
        cost_flag = None
        try:
            payload = json.loads(data)
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            if payload.get("type") in ("response.completed", "response.incomplete"):
                terminal_flag = True
            if "cost" in payload:
                cost_flag = oc._parse_cost_string(payload.get("cost"))
        return events_result, terminal_flag, cost_flag

    for line in lines_iter:
        if line == "":
            if not data_lines:
                if observed_cost is not None or terminal_seen:
                    break
                continue
            events_result, terminal_flag, cost_flag = _flush_observed(
                "\n".join(data_lines))
            data_lines = []
            if terminal_flag:
                terminal_seen = True
            if cost_flag is not None:
                observed_cost = cost_flag
            if events_result:
                for event in events_result:
                    yield event
            if observed_cost is not None:
                break  # cost frame consumed; drain over, done follows
            continue
        if line.startswith(":"):
            if observed_cost is not None or terminal_seen:
                break  # heartbeat after terminal: give up on the cost
            yield ("ping", None)
            continue
        if line.startswith("data:"):
            if data_lines:
                events_result, terminal_flag, cost_flag = _flush_observed(
                    "\n".join(data_lines))
                data_lines = []
                if terminal_flag:
                    terminal_seen = True
                if cost_flag is not None:
                    observed_cost = cost_flag
                if events_result:
                    for event in events_result:
                        yield event
                if observed_cost is not None:
                    break  # cost frame consumed; drain over, done follows
            data_lines.append(line[5:].strip())
        # "event:" lines are redundant with data.type -> ignored

    if data_lines:
        events_result, terminal_flag, cost_flag = _flush_observed(
            "\n".join(data_lines))
        if terminal_flag:
            terminal_seen = True
        if cost_flag is not None:
            observed_cost = cost_flag
        if events_result:
            for event in events_result:
                yield event

    if not terminal_seen:
        raise oc.OpencodeError(
            502, "OpenCode Responses stream ended before a terminal event "
                 "(response.completed or response.incomplete)")

    done = {"stop_reason": stop_reason,
            "usage": pending_usage or dict(oc.ZERO_USAGE)}
    if observed_cost is not None:
        done["observed_cost_usd"] = observed_cost
    yield ("done", done)
