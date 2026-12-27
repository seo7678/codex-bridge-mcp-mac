"""Put one assistant turn's tool results back in the order of its tool calls.

Claude Code runs the tool calls of one assistant turn in parallel and returns
the results in COMPLETION order, each tagged with its ``tool_use_id``. The
Anthropic API pairs a result with its call by that id, so the order never
mattered there. The wires this bridge translates to do not pair that way in
practice: GPT reads Responses ``function_call_output`` / chat ``role: tool``
items, and Gemini reads ``functionResponse`` parts, by position. With several
calls to one tool the model then reads one file's text as another call's
answer. Observed 2026-11-04: a GPT-6.1 Terra judge read four plan files in
one turn (P1, P2, Q1, Q2), got the results back as P1, Q1, P2, Q2, and judged
the wrong files.

Every non-Anthropic converter runs ``order_tool_results`` over the Anthropic
``messages`` before translating them. The Anthropic pass-through never calls
it, so the bytes it forwards (and the prompt cache keyed on them) stay as the
client sent them.

Rules:

* A turn is a run of consecutive assistant messages; its call order is the
  order of their ``tool_use`` blocks. The turn's results are the
  ``tool_result`` blocks in the non-assistant messages that follow it, up to
  the next assistant message, even when they are split over several messages.
* Only ``tool_result`` blocks move, and only into positions that already held
  a ``tool_result``. Text, images and every other block stay exactly where the
  client put them, so each converter keeps placing them as it always has.
* Matched results go first, in call order. A result whose id matches no call
  of that turn goes after them, in its original relative order. Duplicates of
  one id keep their relative order.
* Nothing is added: a call without a result stays without one.
* The input is never mutated. A message whose results move is replaced by a
  shallow copy with a new content list; when nothing moves, the very same list
  comes back.
"""


def _is_assistant(message):
    return isinstance(message, dict) and message.get("role") == "assistant"


def _blocks(message):
    content = message.get("content") if isinstance(message, dict) else None
    return content if isinstance(content, list) else ()


def _call_order(messages, start, stop):
    order = {}
    for message in messages[start:stop]:
        for block in _blocks(message):
            if isinstance(block, dict) and block.get("type") == "tool_use":
                call_id = block.get("id")
                if isinstance(call_id, str) and call_id and call_id not in order:
                    order[call_id] = len(order)
    return order


def _reorder(messages, start, stop, order):
    """{message index: new content list} for messages[start:stop], or {}."""
    slots, results = [], []
    for index in range(start, stop):
        for position, block in enumerate(_blocks(messages[index])):
            if isinstance(block, dict) and block.get("type") == "tool_result":
                slots.append((index, position))
                results.append(block)
    if len(results) < 2:
        return {}
    unmatched = len(order)

    def rank(i):
        call_id = results[i].get("tool_use_id")
        call = order.get(call_id, unmatched) if isinstance(call_id, str) else unmatched
        return (call, i)

    ranked = sorted(range(len(results)), key=rank)
    if ranked == list(range(len(results))):
        return {}
    changed = {}
    for (index, position), source in zip(slots, ranked):
        content = changed.get(index)
        if content is None:
            content = changed[index] = list(messages[index]["content"])
        content[position] = results[source]
    return changed


def order_tool_results(messages):
    """``messages`` with each turn's tool results in that turn's call order
    (see the module docstring for the exact rules)."""
    if not isinstance(messages, list):
        return messages
    out = None
    i, n = 0, len(messages)
    while i < n:
        if not _is_assistant(messages[i]):
            i += 1
            continue
        turn_end = i
        while turn_end < n and _is_assistant(messages[turn_end]):
            turn_end += 1
        replies_end = turn_end
        while replies_end < n and not _is_assistant(messages[replies_end]):
            replies_end += 1
        order = _call_order(messages, i, turn_end)
        if order:
            for index, content in _reorder(messages, turn_end, replies_end, order).items():
                if out is None:
                    out = list(messages)
                out[index] = dict(messages[index], content=content)
        i = replies_end
    return messages if out is None else out
