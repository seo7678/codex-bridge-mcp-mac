"""Ledger of the harness prompt Claude Code actually sends, per CC version.

Release notes and binary extraction (Piebald-AI/claude-code-system-prompts)
show what a build CONTAINS. They cannot show which feature-gated variant a
session RECEIVES (2.1.301 shipped a batch of flag-selected "lean rewrite"
alternates), nor a server-side flip inside one version. This module records
the prompt as it crosses the bridge, so "what changed in this update" is read
from our own traffic instead of inferred.

Units: each `system` text block split at top-level ``# `` headings, and each
tool definition (description + schema). Message content is NEVER read - the
same stance as request_purpose. Volatile values (dates, absolute paths, UUIDs,
model lines) are normalized so one variant per real wording is kept.

Stored under ~/.codex-bridge/prompt-ledger/:
  blobs/<hash>.txt   normalized unit text, content-addressed
  sightings.jsonl    first sighting of (version, context, unit, hash)

Recording is best-effort: observe() never raises and never blocks a request
(fingerprinting, dedupe and writes on one daemon thread).
Report: python -m backends.prompt_ledger versions | diff [A] [B] | silent
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import queue
import re
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

DIR_NAME = "prompt-ledger"
SIGHTINGS = "sightings.jsonl"
# Sightings are one line per NEW variant, so growth is per release, not per
# request. The cap only stops a runaway writer.
MAX_BYTES = 64 * 1024 * 1024
# Writer-thread dedupe of whole-prompt fingerprints. A session repeats one
# fingerprint for every turn; distinct ones are a few hundred per day.
MAX_FINGERPRINTS = 20000
# A variant first seen this long after its version's first sighting in the
# same context is reported by `silent` as a possible server-side change.
SILENT_AFTER_S = 3600

BILLING_PREFIX = "x-anthropic-billing-header:"
_BILLING_BLOCK = re.compile(re.escape(BILLING_PREFIX) + r" cc_version=\d+\.[\w.-]+;?(?: (?:cc_\w+|cch)=[^;\s]*;?)*\s*")
# Prompt text carries its own ``` blocks; a longer fence keeps reports valid.
FENCE = "````"
_CC_VERSION = re.compile(r"cc_version=(\d+\.\d+\.\d+)")
_CC_ENTRYPOINT = re.compile(r"cc_entrypoint=([\w.-]+)")
_UA = re.compile(r"claude-cli/(\d+\.\d+\.\d+)(?:\s*\(([^)]*)\))?")

_NORMALIZERS = (
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<UUID>"),
    (re.compile(r"\b\d{4}-\d{2}-\d{2}\b"), "<DATE>"),
    (re.compile(r"\b[A-Za-z]:[\\/][^\s`'\"<>|)\]]*"), "<PATH>"),
    (re.compile(r"(?<![\w.])/(?:Users|home|tmp|var|private|mnt|opt|root)/[^\s`'\"<>|)\]]*"), "<PATH>"),
    (re.compile(r"\b[0-9a-f]{16,}\b"), "<HEX>"),
    (re.compile(r"(?m)^(You are powered by the model)\b.*$"), r"\1 <MODEL>"),
    (re.compile(r"(?m)^(Assistant knowledge cutoff is)\b.*$"), r"\1 <CUTOFF>"),
    (re.compile(r"(?s)(gitStatus:).*"), r"\1 <GIT>"),
)

_lock = threading.Lock()
_queue: "queue.Queue | None" = None
_fingerprints: set = set()
_seen: "set | None" = None
last_error = ""


def _home() -> Path:
    raw = os.environ.get("CODEX_BRIDGE_HOME")
    return Path(raw) if raw else Path.home() / ".codex-bridge"


def ledger_dir() -> Path:
    return _home() / DIR_NAME


def enabled() -> bool:
    return os.environ.get("CODEX_BRIDGE_PROMPT_LEDGER", "1").strip().lower() not in ("0", "off", "false")


def normalize(text: str) -> str:
    for pattern, repl in _NORMALIZERS:
        text = pattern.sub(repl, text)
    return text


def _short(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _system_blocks(system):
    if isinstance(system, str):
        return [system]
    if isinstance(system, list):
        return [b["text"] for b in system
                if isinstance(b, dict) and isinstance(b.get("text"), str)]
    return []


def context_of(headers, system):
    """(version, entrypoint, is_subagent) from the billing block, else the
    User-Agent. version None means not Claude Code traffic."""
    version = entrypoint = None
    subagent = False
    for text in _system_blocks(system):
        if text.startswith(BILLING_PREFIX):
            m = _CC_VERSION.search(text)
            version = m.group(1) if m else None
            m = _CC_ENTRYPOINT.search(text)
            entrypoint = m.group(1) if m else None
            subagent = "cc_is_subagent=true" in text
            break
    if version is None:
        ua = ""
        try:
            ua = headers.get("User-Agent", "") or ""
        except Exception:
            pass
        m = _UA.search(ua)
        if m:
            version = m.group(1)
            parts = [p.strip() for p in (m.group(2) or "").split(",")]
            entrypoint = entrypoint or (parts[1] if len(parts) > 1 else None)
    return version, entrypoint or "unknown", subagent


def without_billing(system):
    """The system blocks without Claude Code's leading billing metadata.

    Some versions rotate it on every request (2.1.347, 2.1.353), so a lane that
    puts it first in its own prompt changes the prompt each time: Codex lost its
    history replay and its pacing guard, the classifier its whole cache, a Dot
    thread its settings. Only a standalone first block is dropped; text that
    shares a block with anything else stays."""
    if (isinstance(system, list) and system and isinstance(system[0], dict)
            and system[0].get("type") == "text" and isinstance(system[0].get("text"), str)
            and _BILLING_BLOCK.fullmatch(system[0]["text"])):
        return system[1:]
    return system


def cc_version(headers, body) -> str:
    """The Claude Code version that sent `body`, or "". Never raises."""
    try:
        system = body.get("system") if isinstance(body, dict) else None
        return context_of(headers if headers is not None else {}, system)[0] or ""
    except Exception:
        return ""


def split_units(system, tools):
    """[(unit_key, normalized_text)] for every system section and tool."""
    units = []
    for block in _system_blocks(system):
        if block.startswith(BILLING_PREFIX):
            continue
        key = None
        lines = []

        def flush():
            body = "\n".join(lines).strip()
            if body and key is not None:
                units.append((key, normalize(body)))

        for line in block.split("\n"):
            if line.startswith("# "):
                if key is not None or lines:
                    flush()
                key = "sys:" + line[2:].strip()[:120]
                lines = [line]
                continue
            if key is None and line.strip():
                first = normalize(line.strip())[:60]
                key = "sys:(preamble) " + first
            lines.append(line)
        flush()
    for tool in tools if isinstance(tools, list) else []:
        if not isinstance(tool, dict) or not isinstance(tool.get("name"), str):
            continue
        if isinstance(tool.get("description"), str):
            text = tool["description"] + "\n\n" + json.dumps(
                tool.get("input_schema"), sort_keys=True, indent=1, ensure_ascii=False)
        else:
            text = json.dumps(tool, sort_keys=True, indent=1, ensure_ascii=False)
        units.append(("tool:" + tool["name"], normalize(text)))
    return units


def observe(headers, body, purpose: str = "") -> None:
    """Queue `body`'s harness prompt for the ledger. Never raises."""
    global _queue, last_error
    try:
        if not enabled() or not isinstance(body, dict):
            return
        system = body.get("system")
        tools = body.get("tools")
        version, entrypoint, subagent = context_of(headers, system)
        if version is None:
            return
        ctx = "%s/%s/%s" % (entrypoint, "sub" if subagent else "main", purpose or "work")
        # Proxy transforms replace bodies/tools and edit messages, not these
        # system/tool objects. Keep references; no serialization on this thread.
        with _lock:
            if _queue is None:
                _queue = queue.Queue(maxsize=64)
                threading.Thread(target=_worker, name="prompt-ledger", daemon=True).start()
        _queue.put_nowait((version, ctx, str(body.get("model", "")), system, tools))
    except queue.Full:
        pass
    except Exception as e:  # observability must never fail a request
        last_error = "%s: %s" % (type(e).__name__, e)


def _load_seen() -> set:
    seen = set()
    for row in read_sightings():
        seen.add((row.get("v"), row.get("ctx"), row.get("unit"), row.get("h")))
    return seen


def record(version, ctx, model, system, tools, now=None) -> int:
    """Write first sightings for one prompt; returns how many were new."""
    global _seen
    root = ledger_dir()
    target = root / SIGHTINGS
    if _seen is None:
        _seen = _load_seen()
    try:
        if target.stat().st_size > MAX_BYTES:
            return 0
    except OSError:
        pass
    at = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = []
    for unit, text in split_units(system, tools):
        h = _short(text)
        key = (version, ctx, unit, h)
        if key in _seen:
            continue
        blob = root / "blobs" / (h + ".txt")
        if not blob.exists():
            blob.parent.mkdir(parents=True, exist_ok=True)
            blob.write_text(text, encoding="utf-8")
        rows.append({"at": at, "v": version, "ctx": ctx, "unit": unit, "h": h, "model": model})
    if rows:
        root.mkdir(parents=True, exist_ok=True)
        with open(target, "a", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row, ensure_ascii=False) + "\n")
        # close/flush must succeed too. On any failure the next request retries.
        _seen.update((r["v"], r["ctx"], r["unit"], r["h"]) for r in rows)
    return len(rows)


def _write_observation(version, ctx, model, system, tools):
    stable_system = [b for b in system if not (
        isinstance(b, dict) and str(b.get("text", "")).startswith(BILLING_PREFIX))] \
        if isinstance(system, list) else system
    snapshot = json.dumps([stable_system, tools], sort_keys=True, ensure_ascii=False)
    fingerprint = (version, ctx, hashlib.sha1(snapshot.encode("utf-8")).hexdigest())
    if fingerprint in _fingerprints:
        return
    record(version, ctx, model, stable_system, tools)
    if len(_fingerprints) >= MAX_FINGERPRINTS:
        _fingerprints.clear()
    _fingerprints.add(fingerprint)


def _worker():
    global last_error
    while True:
        observation = _queue.get()
        try:
            _write_observation(*observation)
        except Exception as e:
            last_error = "%s: %s" % (type(e).__name__, e)
        finally:
            _queue.task_done()


# ---------------------------------------------------------------- report


def read_sightings():
    try:
        lines = (ledger_dir() / SIGHTINGS).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError):
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _vkey(v):
    return tuple(int(p) for p in v.split("."))


def _blob(h):
    try:
        return (ledger_dir() / "blobs" / (h + ".txt")).read_text(encoding="utf-8")
    except OSError:
        return ""


def _hide(unit, show_all):
    return not show_all and unit.startswith("tool:mcp__")


def versions_report(rows):
    by_v = {}
    for row in rows:
        entry = by_v.setdefault(row["v"], {"first": row["at"], "ctx": set(), "units": set()})
        entry["first"] = min(entry["first"], row["at"])
        entry["ctx"].add(row["ctx"])
        entry["units"].add(row["unit"])
    out = ["| version | first seen (UTC) | units | contexts |", "|---|---|---|---|"]
    for v in sorted(by_v, key=_vkey):
        e = by_v[v]
        out.append("| %s | %s | %d | %s |" % (v, e["first"], len(e["units"]), ", ".join(sorted(e["ctx"]))))
    return "\n".join(out)


def _variants(rows, version, ctx_filter, show_all):
    units = {}
    for row in rows:
        if row["v"] != version or (ctx_filter and ctx_filter not in row["ctx"]):
            continue
        if _hide(row["unit"], show_all):
            continue
        units.setdefault(row["unit"], set()).add(row["h"])
    return units


def _closest(text, candidates):
    best, score = None, -1.0
    for h in candidates:
        ratio = difflib.SequenceMatcher(None, _blob(h), text, autojunk=False).quick_ratio()
        if ratio > score:
            best, score = h, ratio
    return best


def _unified(old, new, label_a, label_b, limit=200):
    lines = list(difflib.unified_diff(
        old.splitlines(), new.splitlines(), label_a, label_b, lineterm="", n=2))
    if len(lines) > limit:
        lines = lines[:limit] + ["... (%d more diff lines)" % (len(lines) - limit)]
    return "\n".join(lines)


def diff_report(rows, a, b, ctx_filter="", show_all=False):
    va = _variants(rows, a, ctx_filter, show_all)
    vb = _variants(rows, b, ctx_filter, show_all)
    added = sorted(set(vb) - set(va))
    unseen = sorted(set(va) - set(vb))
    changed = sorted(u for u in set(va) & set(vb) if vb[u] - va[u])
    out = ["# Harness prompt changes %s -> %s" % (a, b), ""]
    if ctx_filter:
        out += ["context filter: `%s`" % ctx_filter, ""]
    for version, seen in ((a, va), (b, vb)):
        if not seen:
            contexts = sorted({r["ctx"] for r in rows if r["v"] == version})
            out += ["**No %s sightings in this context yet** (seen in: %s) - everything below "
                    "is one-sided; rerun with --ctx once both versions ran the same context."
                    % (version, ", ".join(contexts) or "none"), ""]
    out += ["- new units: %d" % len(added),
            "- changed units (new variant): %d" % len(changed),
            "- seen in %s but not yet in %s: %d (not proof of removal - that context may not have run yet)"
            % (a, b, len(unseen)), ""]
    if changed:
        out += ["## Changed", ""]
        for unit in changed:
            for h in sorted(vb[unit] - va[unit]):
                new = _blob(h)
                old_h = _closest(new, va[unit])
                out += ["### %s" % unit, "", FENCE + "diff",
                        _unified(_blob(old_h), new, "%s %s" % (a, old_h), "%s %s" % (b, h)), FENCE, ""]
    if added:
        out += ["## New", ""]
        for unit in added:
            for h in sorted(vb[unit]):
                text = _blob(h)
                body = "\n".join(text.splitlines()[:60])
                if len(text.splitlines()) > 60:
                    body += "\n... (truncated)"
                out += ["### %s" % unit, "", FENCE, body, FENCE, ""]
    if unseen:
        out += ["## Not yet seen in %s" % b, ""] + ["- %s" % u for u in unseen] + [""]
    return "\n".join(out)


def silent_report(rows, version=None, show_all=False):
    """Variants that appeared well after their version's first sighting in the
    same context: server-side flag flips or late-loaded prompt paths."""
    first_ctx = {}
    for row in rows:
        k = (row["v"], row["ctx"])
        first_ctx[k] = min(first_ctx.get(k, row["at"]), row["at"])
    earlier = {}
    out = ["# Late variants (possible server-side changes)", ""]
    hits = 0
    for row in sorted(rows, key=lambda r: r["at"]):
        if version and row["v"] != version:
            continue
        if _hide(row["unit"], show_all):
            continue
        k = (row["v"], row["ctx"], row["unit"])
        start = datetime.strptime(first_ctx[(row["v"], row["ctx"])], "%Y-%m-%dT%H:%M:%SZ")
        at = datetime.strptime(row["at"], "%Y-%m-%dT%H:%M:%SZ")
        prior = earlier.setdefault(k, [])
        if prior and (at - start).total_seconds() >= SILENT_AFTER_S:
            hits += 1
            old_h = _closest(_blob(row["h"]), prior)
            out += ["### %s  %s  %s  (%s)" % (row["v"], row["ctx"], row["unit"], row["at"]), "",
                    FENCE + "diff", _unified(_blob(old_h), _blob(row["h"]), old_h, row["h"]), FENCE, ""]
        prior.append(row["h"])
    if not hits:
        out.append("none")
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m backends.prompt_ledger")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("versions")
    d = sub.add_parser("diff")
    d.add_argument("a", nargs="?")
    d.add_argument("b", nargs="?")
    d.add_argument("--ctx", default="", help="substring of entrypoint/role/purpose, e.g. claude-vscode/main")
    d.add_argument("--all", action="store_true", help="include mcp__ tools")
    d.add_argument("--out", help="write markdown here (default: ledger patches/<a>_to_<b>.md)")
    s = sub.add_parser("silent")
    s.add_argument("--version")
    s.add_argument("--all", action="store_true")
    args = parser.parse_args(argv)
    rows = read_sightings()
    if not rows:
        print("no sightings yet in %s" % ledger_dir())
        return 1
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if args.cmd == "versions":
        print(versions_report(rows))
        return 0
    if args.cmd == "silent":
        print(silent_report(rows, args.version, args.all))
        return 0
    seen = sorted({r["v"] for r in rows}, key=_vkey)
    b = args.b or seen[-1]
    a = args.a or (seen[seen.index(b) - 1] if b in seen and seen.index(b) > 0 else None)
    if a is None:
        print("only one version recorded (%s); nothing to diff yet" % b)
        return 1
    text = diff_report(rows, a, b, args.ctx, args.all)
    out = Path(args.out) if args.out else ledger_dir() / "patches" / ("%s_to_%s.md" % (a, b))
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text + "\n", encoding="utf-8")
    print(text)
    print("\n(written to %s)" % out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
