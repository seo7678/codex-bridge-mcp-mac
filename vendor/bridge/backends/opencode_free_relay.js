/**
 * opencode_free_relay.js — self-contained Node.js relay for free-tier requests.
 *
 * Usage: node opencode_free_relay.js <payload.json>
 *
 * Input: {"payload": {...}, "session_id", "request_id", "parent_session_id"?}.
 * Python owns identity lifetime; this relay owns the fixed destination/auth.
 * A bare payload remains supported for standalone probes.
 *
 * Zero dependencies. Node >= 18.
 */
import { readFileSync } from "node:fs";
import crypto from "node:crypto";

const ZEN_BASE = "https://opencode.ai/zen/v1";
const VERSION = "1.19.2";
const BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz";
const SDK_UA = "ai-sdk/provider-utils/4.0.23 runtime/bun/1.3.14";
const CORE_TOOL_DEFINITIONS = JSON.parse(readFileSync(new URL("./opencode_free_tools.json", import.meta.url), "utf8")).tools;
const CORE_TOOLS = CORE_TOOL_DEFINITIONS.map(t => t.function.name);
let lastTimestamp = 0;
let counter = 0;

function randomBase62(n) {
  const b = crypto.randomBytes(n);
  let o = "";
  for (let i = 0; i < n; i++) o += BASE62[b[i] % 62];
  return o;
}
function hexPrefix(prefix, ts, inv) {
  if (ts !== lastTimestamp) { lastTimestamp = ts; counter = 0; }
  let v = BigInt(ts) * 0x1000n + BigInt(++counter);
  if (inv) v = ~v & 0xffffffffffffn;
  let h = "";
  for (let i = 0; i < 6; i++) h += Number((v >> BigInt(40 - 8 * i)) & 0xffn).toString(16).padStart(2, "0");
  return `${prefix}_${h}`;
}
function newId(prefix, inv) {
  return `${hexPrefix(prefix, Date.now(), inv)}${randomBase62(14)}`;
}

const specPath = process.argv[2];
if (!specPath) {
  process.stderr.write("Usage: node opencode_free_relay.js <payload.json>\n");
  process.exit(2);
}

try {
  const input = JSON.parse(readFileSync(specPath, "utf8"));
  const payload = input.payload || input;
  function inputId(key, prefix, fallback) {
    const value = input.payload ? input[key] : undefined;
    if (value == null) return fallback?.();
    if (typeof value !== "string" || !new RegExp(`^${prefix}_[0-9a-f]{12}[A-Za-z0-9]{14}$`).test(value)) {
      throw new Error(`Invalid ${key}`);
    }
    return value;
  }

  // Ensure upstream input schemas; never replace caller-provided definitions.
  if (!Array.isArray(payload.tools)) payload.tools = [];
  const present = new Set(payload.tools.map(t => t?.function?.name || t?.name || ""));
  for (const tool of CORE_TOOL_DEFINITIONS) {
    if (!present.has(tool.function.name)) payload.tools.push(structuredClone(tool));
  }
  payload.stream = true;
  payload.stream_options = { include_usage: true };

  const session = inputId("session_id", "ses", () => newId("ses", true));
  const request = inputId("request_id", "msg", () => newId("msg", false));
  const parentSession = inputId("parent_session_id", "ses");
  const headers = {
    "Content-Type": "application/json",
    "Authorization": "Bearer public",
    "User-Agent": `opencode/${VERSION} ${SDK_UA}`,
    "x-opencode-client": "desktop",
    "x-opencode-session": session,
    "x-opencode-session-id": session,
    "x-opencode-request": request,
    "x-opencode-project": "global",
    "Accept": "text/event-stream",
  };

  if (parentSession) headers["x-opencode-parent-session-id"] = parentSession;

  const res = await fetch(`${ZEN_BASE}/chat/completions`, {
    method: "POST",
    headers,
    body: JSON.stringify(payload),
  });

  if (!res.ok) {
    const text = await res.text();
    // exitCode, not exit(): stdout to a pipe is asynchronous on Windows and
    // exit() can drop the line the caller needs to classify the failure.
    process.stdout.write(JSON.stringify({ error: res.status, body: text,
      retry_after: res.headers.get("retry-after") }) + "\n");
    process.exitCode = 1;
  } else {
  // Stream the SSE body through as it arrives so the caller can forward
  // deltas (and keepalives) instead of waiting for the whole generation.
  const decoder = new TextDecoder();
  let pending = "";
  for await (const chunk of res.body) {
    pending += decoder.decode(chunk, { stream: true });
    const lines = pending.split("\n");
    pending = lines.pop();
    for (const line of lines) {
      if (line.trim()) process.stdout.write(line + "\n");
    }
  }
  pending += decoder.decode();
  if (pending.trim()) process.stdout.write(pending + "\n");
  process.exitCode = 0;
  }
} catch (err) {
  process.stdout.write(JSON.stringify({ error: 0, body: String(err) }) + "\n");
  process.exitCode = 2;
}
