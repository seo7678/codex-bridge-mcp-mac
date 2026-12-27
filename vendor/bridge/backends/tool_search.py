"""Claude Code tool search (``ENABLE_TOOL_SEARCH``) on the translated legs.

With tool search on, Claude Code stops sending every tool schema up front.
Captured from claude 2.1.284 through a custom base URL (2026-10-03):

* before loading, ``tools`` carries the eager tools, ``ToolSearch`` and a
  ``DeferredToolPlaceholder`` stub (``defer_loading: true``, empty schema,
  "never call this tool"); the deferred tools are only NAMED, in a
  system-role message;
* the model calls ``ToolSearch`` (``select:WebFetch`` / keywords); the
  tool_result content is a ``tool_reference`` block per matched tool, followed
  by a "Tool loaded." text block;
* from the next request on, ``tools`` also carries the loaded tool's full
  schema with ``defer_loading: true``.

On the Anthropic API the server expands ``tool_reference`` into the schema.
The Codex / OpenCode wires have no such thing, so this module gives the
translated legs the three rules they need:

1. the stub is never offered as a callable function (it exists only to keep
   Claude Code's deferral mode on);
2. a tool Claude Code actually sends with ``defer_loading`` is a loaded tool
   and is offered as a normal function -- appended AFTER the eager tools in
   name order, so loading one tool changes the tool list once, at its tail,
   and the order never depends on where Claude Code happened to insert it
   (prompt-cache stability across turns);
3. a ``tool_reference`` result block renders as text naming the loaded tool
   instead of vanishing into an empty function output.
"""

# Names Claude Code uses for its deferral-mode stub. Matched by name AND by
# shape (below), so a renamed stub is still caught.
PLACEHOLDER_TOOL_NAMES = frozenset({"DeferredToolPlaceholder"})


def _schema_is_empty(tool):
    schema = tool.get("input_schema")
    if not isinstance(schema, dict):
        return True
    props = schema.get("properties")
    return not props


def is_placeholder_tool(tool):
    """True for a deferral stub that must never become a callable function."""
    if not isinstance(tool, dict):
        return False
    if tool.get("name") in PLACEHOLDER_TOOL_NAMES:
        return True
    if not tool.get("defer_loading") or not _schema_is_empty(tool):
        return False
    desc = str(tool.get("description") or "").strip().lower()
    return desc.startswith("reserved placeholder") or "never call this tool" in desc


def callable_tools(tools):
    """The tools a translated leg should offer, in a turn-stable order:
    eager tools in Claude Code's order, then loaded deferred tools by name.
    Placeholder stubs are dropped. Non-dict entries pass through untouched so
    each leg's own filter (server-side tools etc.) still sees them."""
    eager, deferred = [], []
    for tool in tools or []:
        if is_placeholder_tool(tool):
            continue
        if isinstance(tool, dict) and tool.get("defer_loading"):
            deferred.append(tool)
        else:
            eager.append(tool)
    deferred.sort(key=lambda t: str(t.get("name") or ""))
    return eager + deferred


def tool_reference_text(block):
    """Text stand-in for one ``tool_reference`` result block."""
    name = block.get("tool_name") or block.get("name") or "?"
    return "Loaded tool: %s (now in your function list; call it directly)" % name
