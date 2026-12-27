"""Wire-visible classification of Claude Code's harness sidecar traffic.

The recent-request table shows every /v1/messages request the bridge serves,
including the harness's own utility calls (Auto permission classifier, bash
prefix analysis, compaction, session titles, probes, ...). Those ride
haiku/sonnet-tier models with no effort field and are routinely misread as
roster-violating work spawns (observed 2026-08-10 on the second-PC dashboard).
This module tags them so the dashboard can say what they are.

Use CC's request-class header and legacy system/structural fields first.
On older transports without a class, check only the final direct text blocks
for CC's exact compaction wrapper, never tool results or earlier conversation.
No message content is retained, logged or returned.
Prompt constants cover Claude Code v2.1.220 and v2.1.321 (binary extraction).
Older openings and the bash marker remain for fleet-floor v2.1.292 clients
and historical traffic; the quoted bash marker is absent from v2.1.321.

Labels are dashboard metadata ONLY. They must never feed routing decisions.
"""

# Exact system-prompt openings of known harness utility calls. First match
# wins; every entry is a trusted first-party constant (see module note).
SYSTEM_PREFIX_LABELS = (
    # proxy.py CLASSIFIER_SYSTEM_PREFIX (Auto permission classifier) - kept in
    # lockstep by tests/test_request_purpose.py.
    ("You are a security monitor for autonomous AI coding agents.", "권한 분류기"),
    ("You are a helpful AI assistant tasked with summarizing conversations",
     "컴팩션"),
    ("Generate a concise, sentence-case title", "세션 제목"),
    ("You are naming a coding session", "세션 제목"),  # CC 2.1.321.
    ("You are selecting memories that will be useful", "메모리 선별"),
    ("You are evaluating a hook condition in Claude Code", "훅 판정"),
    ("You are verifying a stop condition in Claude Code", "훅 판정"),
    ("You are evaluating a hook in Claude Code", "훅 판정"),  # CC 2.1.321.
    ("You are evaluating a stop-condition hook", "훅 판정"),  # CC 2.1.321.
)

# Distinctive literals ANYWHERE in a system block. The bash prefix/injection
# analysis prompt embeds this exact sentinel; its opening line is less stable
# than the sentinel itself.
SYSTEM_MARKER_LABELS = (
    ('"command_injection_detected"', "명령 분석"),
    # Agent hooks on other events open "You are evaluating a <Event> hook in
    # Claude Code." (CC 2.1.258 and 2.1.321); the event name varies, this
    # sentence does not.
    (" hook in Claude Code. Your task is to evaluate the condition described",
     "훅 판정"),
)

# A single forced tool with this name is the permission explainer's shape.
EXPLAIN_TOOL_NAME = "explain_command"

PROBE_LABEL = "프로브"
EXPLAIN_LABEL = "권한 설명"
GENERIC_LABEL = "유틸리티 추정"
# The bridge's own cache-warm replay (backends/cache_warm.py). Never detected
# from a body - the warmer sets it on the row it files.
WARM_LABEL = "캐시 보온"

# Closed set for validation at the stats boundary.
PURPOSE_LABELS = frozenset(
    [label for _, label in SYSTEM_PREFIX_LABELS]
    + [label for _, label in SYSTEM_MARKER_LABELS]
    + [PROBE_LABEL, EXPLAIN_LABEL, GENERIC_LABEL, WARM_LABEL]
)


def _system_texts(system):
    if isinstance(system, str):
        return [system]
    if isinstance(system, list):
        return [b["text"] for b in system
                if isinstance(b, dict) and b.get("type") == "text"
                and isinstance(b.get("text"), str)]
    return []


def _is_probe(body):
    """max_tokens<=1 fits no real work: the harness's model-validation and
    quota/connectivity probes are the only senders (e.g. the `fake` model
    check behind /model). bool guards against JSON true parsing as int 1."""
    mt = body.get("max_tokens")
    return isinstance(mt, int) and not isinstance(mt, bool) and mt <= 1


def _tool_names(body):
    tools = body.get("tools")
    if not isinstance(tools, list):
        return []
    return [t.get("name") for t in tools
            if isinstance(t, dict) and isinstance(t.get("name"), str)]


COMPACT_LABEL = '컴팩션'


# CC 2.1.346 appends this exact user block after a max_tokens stop, including
# during /compact. It also occurs in ordinary turns, so never trust it alone.
_OUTPUT_RESUME = ('<system-reminder>\nOutput token limit hit. Resume directly — no apology, no recap of what '
                  'you were doing. Pick up mid-thought if that is where the cut happened. Break remaining work '
                  'into smaller pieces.\n</system-reminder>')
# CC 2.1.353: the final cut-off retry restarts the summary instead of resuming.
_OUTPUT_SHORTER = (
    "Output token limit hit again, so this summary is too long to finish. Give the whole summary again "
    "from the start in one <summary> block of at most about 2,000 words. Think only briefly and leave out "
    "the <analysis> block. Keep every section, above all the user's requests and who each came from, "
    "pending tasks, current work and next step. Keep security-relevant instructions and limits verbatim, "
    "and what any additional instructions ask to keep. Cut other code, quotes and detail.")
_COMPACT_RETRIES = (_OUTPUT_RESUME, _OUTPUT_SHORTER, f'<system-reminder>\n{_OUTPUT_SHORTER}\n</system-reminder>')


def compact_index(body):
    """Find only a terminal CC summary request, optionally with cut-off pairs."""
    messages = body.get('messages')
    if not isinstance(messages, list) or len(messages) < 2:
        return None
    partial = False
    for i in range(len(messages)-1, -1, -1):
        msg = messages[i]
        if not isinstance(msg, dict):
            return None
        if msg.get('role') == 'system':
            continue
        content = msg.get('content')
        texts = _system_texts(content)
        if partial:
            if msg.get('role') != 'assistant' or not any(t.strip() for t in texts):
                return None
            if isinstance(content, list) and any(not isinstance(b, dict) or b.get('type') not in
                    ('text', 'thinking', 'redacted_thinking') for b in content):
                return None
            partial = False
            continue
        if msg.get('role') != 'user':
            return None
        if len(texts) == 1 and texts[0] in _COMPACT_RETRIES and (isinstance(content, str) or len(content) == 1):
            partial = True
            continue
        for text in reversed(texts):
            text = text.strip()
            if not text or text.startswith(('<system-reminder>', '<local-command-caveat>')):
                continue
            header = 'CRITICAL: Respond with TEXT ONLY. Do NOT call any tools.'
            retry = ('<summary></summary>' in text and
                     'Every message before those instructions' in text and
                     'conversation to summarize' in text)
            if (text.startswith(header) and '<summary>' in text and
                    ('REMINDER: Do NOT call any tools.' in text or retry or
                     'Your task is to create a detailed summary' in text)):
                return i
            return None
        return None
    return None


def compact_wrapper(body):
    return compact_index(body) is not None


def detect_purpose(body, headers=None):
    """Return a short Korean label when `body` looks like harness sidecar
    traffic, else "" (ordinary work). Never raises on malformed input."""
    if not isinstance(body, dict):
        return ""
    if _is_probe(body):
        return PROBE_LABEL
    request_class = next((str(v).strip().lower() for k, v in (headers or {}).items()
                          if str(k).lower() == 'x-claude-code-request-class'), '')
    if request_class == 'compaction' or (not request_class and compact_wrapper(body)):
        return COMPACT_LABEL
    texts = _system_texts(body.get("system"))
    for text in texts:
        for prefix, label in SYSTEM_PREFIX_LABELS:
            if text.startswith(prefix):
                return label
        for marker, label in SYSTEM_MARKER_LABELS:
            if marker in text:
                return label
    names = _tool_names(body)
    if names == [EXPLAIN_TOOL_NAME]:
        return EXPLAIN_LABEL
    # Every real Claude Code turn - main loop, subagents, Workflow workers -
    # carries a tool list. Tool-less one-shots through the bridge are, in
    # practice, harness utilities whose prompt this table doesn't know yet
    # (WebFetch digestion, reworded prompts). Hedged label on purpose.
    # A continuation omits the tools held by the server, even for work turns.
    thread = body.get("thread")
    if not names and not (isinstance(thread, dict) and thread.get("type") == "continue"):
        return GENERIC_LABEL
    return ""
