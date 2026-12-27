"""Local claude.ai-only Desktop model catalog proxy; never installs trust.

The CA signing key exists only during provision(). Missing/invalid leaf material
leaves CONNECT end-to-end encrypted. No authentication headers are substituted.
"""
from __future__ import annotations

import argparse
import copy
import datetime as dt
import http.client
import json
import os
import re
import socket
import ssl
import threading
import time
import urllib.request
import zlib
from pathlib import Path
from urllib.parse import urlsplit

from anthropic_https import (
    HOP_HEADERS, LocalServer, ProxyHandler, TLSHandler as HTTPFraming,
    _private_directory, _restrict_path, _write_private, authority, duplex, serve_child,
)
from proc_identity import code_version

LISTEN_PORT = 4146
STATE_DIR = Path(os.environ.get("CODEX_BRIDGE_DESKTOP_PICKER_DIR") or
                 Path.home() / ".codex-bridge" / "desktop-picker")
HOST = "claude.ai"
LEAF_FILE = "claude.ai.pem"
KEY_FILE = "claude.ai-key.pem"
HEALTH_BODY = b"codex-bridge-desktop-picker-v1\n"
MAX_BODY = 8 * 1024 * 1024
MODELS_URL = "http://127.0.0.1:4141/v1/models"
REMOVED_FIELDS = frozenset({
    "disabled", "disabled_reason", "notice", "selection_notice", "badge",
    "badge_tooltip", "tooltip", "minimum_tier", "is_default",
})
# Local Code surfaces only. The live Desktop Code tab reads `ccd` (measured
# 2026-10-21: its 12 rows matched `ccd`; injecting `code` alone showed nothing).
# `ccr` (cloud) and `cowork` (VM) cannot reach the bridge, so they stay native.
CODE_SURFACES = ("code", "ccd")
SELECTOR = re.compile(r"^/api/organizations/[^/]+/model_selector/(?:code|ccd)$")
SELECTION_STATE = re.compile(r"^/api/organizations/[^/]+/model_selector_state/(?:code|ccd)$")
INJECTED_FILE = "injected-ids.json"
MAX_INJECTED_IDS = 1024
# Failures that prove a reused keep-alive socket was already closed upstream
# before any response status arrived (RemoteDisconnected is a BadStatusLine).
STALE_ERRORS = (http.client.BadStatusLine, BrokenPipeError, ConnectionResetError,
                ConnectionAbortedError, ssl.SSLEOFError, ssl.SSLZeroReturnError)


def pac_url():
    return "http://127.0.0.1:%d/proxy.pac" % LISTEN_PORT


def enabled(state_dir=STATE_DIR):
    directory = Path(state_dir)
    return all((directory / name).is_file() for name in ("enabled", LEAF_FILE, KEY_FILE))


def provision(state_dir):
    """Rotate a constrained public CA and leaf; persist ONLY the leaf's key."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    directory = Path(state_dir)
    _private_directory(directory)
    now = dt.datetime.now(dt.timezone.utc)
    start, end = now - dt.timedelta(minutes=5), now + dt.timedelta(days=824)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,
        "codex-bridge local claude.ai CA (%s)" % socket.gethostname())])
    ca = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
          .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
          .not_valid_before(start).not_valid_after(end)
          .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
          .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
          .add_extension(x509.NameConstraints([x509.DNSName(HOST)], None), critical=True)
          .sign(ca_key, hashes.SHA256()))
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)]))
            .issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(start).not_valid_after(end)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    pem = ca.public_bytes(serialization.Encoding.PEM)
    _write_private(directory / KEY_FILE, key.private_bytes(serialization.Encoding.PEM,
                   serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    _restrict_path(directory / KEY_FILE)
    _write_private(directory / LEAF_FILE, leaf.public_bytes(serialization.Encoding.PEM))
    _write_private(directory / "ca.pem", pem)
    return pem, ca.fingerprint(hashes.SHA1()).hex().upper()


def catalog_path(path):
    path = urlsplit(path).path
    return (any(path == base or path.startswith(base + "/")
                for base in ("/api/bootstrap", "/edge-api/bootstrap"))
            or SELECTOR.fullmatch(path) is not None)


def _surfaces(obj, implicit=False):
    """Recognize bootstrap lists and selector catalog wrappers, not arbitrary rows."""
    if isinstance(obj, list):
        for surface in obj:
            yield from _surfaces(surface)
    elif isinstance(obj, dict):
        if obj.get("id") in CODE_SURFACES or (implicit and "id" not in obj and "models" in obj):
            if isinstance(obj.get("models"), list):
                yield obj
        for key in ("model_selector_config", "catalog"):
            if key in obj:
                yield from _surfaces(obj[key], implicit=key == "catalog")


def inject_code_surface(obj, models):
    """Pure catalog transform. Preserve original order, append sorted bridge IDs.

    Thinking is deliberately inherited unchanged: bridge lanes clamp effort.
    Only bridge rows are sorted, so the first eligible original template stays
    stable and server ordering/defaults are not changed.
    """
    result = copy.deepcopy(obj)
    ordered = sorted((m for m in models if isinstance(m, dict)
                      and isinstance(m.get("id"), str) and m["id"]),
                     key=lambda m: (m["id"], json.dumps(m, sort_keys=True)))
    for surface in _surfaces(result, implicit=True):
        rows = surface["models"]
        candidates = [r for r in rows if isinstance(r, dict)
                      and isinstance(r.get("id"), str) and r["id"].startswith("claude-")]
        if not candidates:
            continue
        template = next((r for r in candidates if r.get("section") not in ("deprecated", "legacy")
                         and not r.get("disabled") and not r.get("disabled_reason")), candidates[0])
        ids = {r.get("id") for r in rows if isinstance(r, dict)}
        for model in ordered:
            if model["id"] in ids:
                continue
            row = copy.deepcopy(template)
            for field in REMOVED_FIELDS:
                row.pop(field, None)
            row.update(id=model["id"], name=model.get("display_name") or model["id"], section="main")
            if model.get("context_window") is not None:
                row["context_window"] = model["context_window"]
            else:
                row.pop("context_window", None)
            rows.append(row)
            ids.add(model["id"])
    return result


def _code_ids(obj):
    return {row["id"] for surface in _surfaces(obj, implicit=True)
            for row in surface["models"] if isinstance(row, dict) and isinstance(row.get("id"), str)}


def _surface_summary(raw, response):
    """Diagnostics: surface ids and row counts only (no account data)."""
    try:
        obj = json.loads(_decode(raw, response.getheader("content-encoding", "")))
        config = obj.get("model_selector_config") if isinstance(obj, dict) else None
        if isinstance(obj, dict) and config is None and isinstance(obj.get("catalog"), (list, dict)):
            config = obj["catalog"]
        if isinstance(config, dict):
            config = [config]
        return [[s.get("id"), len(s.get("models") or [])] for s in config or [] if isinstance(s, dict)]
    except Exception:
        return None


def _contains_id(obj, ids):
    if isinstance(obj, str):
        return obj in ids
    if isinstance(obj, dict):
        return any(_contains_id(value, ids) for value in obj.values())
    if isinstance(obj, list):
        return any(_contains_id(value, ids) for value in obj)
    return False


def _load_injected(directory):
    try:
        ids = json.loads((Path(directory) / INJECTED_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [i for i in ids if isinstance(i, str)][-MAX_INJECTED_IDS:] if isinstance(ids, list) else []


class ModelCache:
    def __init__(self, url=MODELS_URL, ttl=60):
        self.url, self.ttl = url, ttl
        self.lock = threading.Lock()
        self.expires, self.models = 0, None

    def get(self):
        with self.lock:
            if time.monotonic() < self.expires:
                return self.models
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(self.url, timeout=3) as response:
                    raw = response.read(MAX_BODY + 1)
                if len(raw) > MAX_BODY:
                    raise ValueError("models too large")
                models = json.loads(raw)["data"]
                if not isinstance(models, list):
                    raise ValueError("invalid models")
                self.models = models
                self.expires = time.monotonic() + self.ttl
            except Exception:
                self.models = None
                self.expires = time.monotonic() + min(3, self.ttl)
            return self.models


def _decode(body, encoding):
    if len(body) > MAX_BODY:
        raise ValueError("catalog too large")
    encoding = encoding.strip().lower()
    if encoding in ("", "identity"):
        return body
    if encoding not in ("gzip", "deflate"):
        raise ValueError("unknown encoding")
    formats = [31] if encoding == "gzip" else [15, -15]
    for window in formats:
        try:
            decoder = zlib.decompressobj(window)
            decoded = decoder.decompress(body, MAX_BODY + 1)
            if len(decoded) > MAX_BODY or not decoder.eof or decoder.unused_data:
                raise ValueError("oversize or incomplete compressed catalog")
            return decoded
        except zlib.error:
            if window == formats[-1]:
                raise
    raise ValueError("invalid compression")


class PickerServer(LocalServer):
    def __init__(self, port=LISTEN_PORT, state_dir=STATE_DIR, *, bind_and_activate=True):
        super().__init__(("127.0.0.1", port), PickerHandler, bind_and_activate=bind_and_activate)
        self.directory = Path(state_dir)
        self.models = ModelCache()
        self.injected_ids = set()
        self.ids_lock = threading.Lock()
        self.upstream_tls = ssl.create_default_context()
        self.upstream_tls.set_alpn_protocols(["http/1.1"])

    def remember_ids(self, added):
        """Persist injected IDs so the PATCH block survives a listener restart."""
        with self.ids_lock:
            self.injected_ids.update(added)
            known = _load_injected(self.directory)
            new = sorted(set(added) - set(known))
            if new:
                try:
                    _write_private(self.directory / INJECTED_FILE,
                                   json.dumps((known + new)[-MAX_INJECTED_IDS:]).encode("utf-8"))
                except OSError:
                    pass

    def bridge_ids(self):
        """Persisted ∪ in-memory injected IDs ∪ current bridge /v1/models IDs."""
        models = self.models.get() or []
        ids = {m["id"] for m in models if isinstance(m, dict) and isinstance(m.get("id"), str)}
        with self.ids_lock:
            return ids | self.injected_ids | set(_load_injected(self.directory))

    def tls_context(self):
        # Load on each CONNECT so picker on/off and rotation need no restart.
        if not enabled(self.directory):
            return None
        try:
            from cryptography import x509

            pem = (self.directory / LEAF_FILE).read_bytes()
            cached = getattr(self, "_leaf_validity", None)
            if cached is None or cached[0] != pem:
                leaf = x509.load_pem_x509_certificate(pem)
                cached = (pem, leaf.not_valid_before_utc, leaf.not_valid_after_utc)
                self._leaf_validity = cached
            # Cache only the parsed window: a running picker must notice expiry,
            # clock changes and renewed leaf material without a restart.
            now = dt.datetime.now(dt.timezone.utc)
            if not cached[1] <= now <= cached[2]:
                if not getattr(self, "_leaf_validity_warned", False):
                    self._leaf_validity_warned = True
                    print("Picker leaf outside validity window; using direct tunnel", flush=True)
                return None
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(self.directory / LEAF_FILE, self.directory / KEY_FILE)
            context.set_alpn_protocols(["http/1.1"])
            def sni(sock, name, ctx):
                if name != HOST:
                    return ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME
            context.set_servername_callback(sni)
            return context
        except (OSError, ValueError, ssl.SSLError):
            return None


class PickerHandler(ProxyHandler):
    def send_response_only(self, code, message=None):
        # Only method, query-free path (CONNECT: host:port), status. JSON quoting prevents log injection.
        target = urlsplit(self.path).path
        if self.command == "CONNECT":
            try:
                target = "%s:%d" % authority(self.path)
            except ValueError:
                target = "?"
        print("%s %s %d" % (self.command, json.dumps(target), code), flush=True)
        super().send_response_only(code, message)

    def do_GET(self):
        if self.path == "/health":
            body, kind = HEALTH_BODY, "text/plain"
        elif self.path == "/proxy.pac":
            body = ('function FindProxyForURL(url, host) { return host == "claude.ai" '
                    '? "PROXY 127.0.0.1:%d; DIRECT" : "DIRECT"; }\n' % self.server.server_port).encode("ascii")
            kind = "application/x-ns-proxy-autoconfig"
        else:
            return self.send_error(404)
        self.send_response_only(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_CONNECT(self):
        try:
            host, port = authority(self.path)
            context = self.server.tls_context() if (host, port) == (HOST, 443) else None
            if context is None:
                with socket.create_connection((host, port), timeout=20) as upstream:
                    upstream.settimeout(None)
                    self.send_response_only(200, "Connection Established")
                    self.end_headers()
                    self.wfile.flush()
                    duplex(self.connection, upstream, self.rfile)
            else:
                self.send_response_only(200, "Connection Established")
                self.end_headers()
                self.wfile.flush()
                self.connection.settimeout(30)
                with context.wrap_socket(self.connection, server_side=True) as secured:
                    PickerTLSHandler(secured, self.client_address, self.server)
        except (OSError, ValueError):
            self.close_connection = True
        finally:
            self.close_connection = True


class PickerTLSHandler(PickerHandler):
    framing = HTTPFraming.framing
    request_body = HTTPFraming.request_body
    _read_bytes = HTTPFraming._read_bytes

    def setup(self):
        super().setup()
        self.upstream = None

    def finish(self):
        try:
            super().finish()
        finally:
            if self.upstream is not None:
                self.upstream.close()

    def do_CONNECT(self):
        self.send_error(403)

    def relay_response(self, response, prefix=b"", replacement=None):
        self.send_response_only(response.status, response.reason)
        upgrade = response.status == 101
        tokens = {v.strip().lower() for v in response.getheader("connection", "").split(",")}
        stripped = (HOP_HEADERS | tokens) - ({"connection", "upgrade"} if upgrade else set())
        if replacement is not None:
            stripped |= {"etag", "last-modified", "content-encoding", "cache-control"}
        for name, value in response.getheaders():
            if name.lower() not in stripped and name.lower() != "content-length":
                self.send_header(name, value)
        no_body = self.command == "HEAD" or response.status in (101, 204, 304) or response.status < 200
        if replacement is not None:
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(replacement)))
        elif not no_body:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.flush()
        if no_body:
            if not upgrade:
                # Drain (closes) a bodyless 204/304/HEAD reply; an unclosed one
                # makes the next request on this keep-alive raise ResponseNotReady.
                response.read()
            return
        if replacement is not None:
            self.wfile.write(replacement)
            self.wfile.flush()
            return
        block = prefix
        while True:
            if block:
                self.wfile.write(("%x\r\n" % len(block)).encode("ascii") + block + b"\r\n")
                self.wfile.flush()
            block = response.read1(65536)
            if not block:
                break
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _forward(self):
        started = False
        try:
            hosts = self.headers.get_all("host", [])
            target = urlsplit(self.path)
            if (len(hosts) != 1 or authority(hosts[0] if ":" in hosts[0] else hosts[0] + ":443") != (HOST, 443)
                    or target.scheme or target.netloc or not self.path.startswith("/")
                    or self.requestline.split()[1].startswith("//")):
                return self.send_error(403)
            size, chunked = self.framing()
            body = self.request_body()
            # Only an absent or fully buffered body may be resent on a fresh connection.
            replayable = not chunked and size == 0
            if replayable:
                body = []
            if self.command == "PATCH" and SELECTION_STATE.fullmatch(target.path):
                # Selection writes must never leak bridge IDs, even when larger
                # than the catalog rewrite cap. Buffer this one narrow endpoint.
                original = b"".join(body)
                body, replayable = [original], True
                try:
                    state = json.loads(original)
                except (ValueError, UnicodeError):
                    state = None
                # Independent of process lifetime: persisted and live bridge IDs too.
                if state is not None and _contains_id(state, self.server.bridge_ids()):
                    # Successful local-only selection; no server-side preference mutation.
                    self.send_response_only(204)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            catalog = self.command == "GET" and catalog_path(self.path)
            upgrade = self.headers.get("upgrade", "").lower() == "websocket"
            tokens = {v.strip().lower() for v in self.headers.get("connection", "").split(",")}
            stripped = (HOP_HEADERS | tokens) - ({"connection", "upgrade"} if upgrade else set())
            if catalog:
                stripped |= {"accept-encoding", "if-none-match", "if-modified-since"}
            for attempt in (1, 2):
                if self.upstream is None:
                    self.upstream = http.client.HTTPSConnection(HOST, 443, timeout=120,
                                                               context=self.server.upstream_tls)
                connection = self.upstream
                reused = connection.sock is not None
                if not reused:
                    connection.connect()  # Verified TLS before any credentials leave.
                try:
                    connection.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
                    for name, value in self.headers.items():
                        if name.lower() not in stripped and name.lower() != "content-length":
                            connection.putheader(name, value)
                    if catalog:
                        connection.putheader("Accept-Encoding", "gzip, deflate")
                    if chunked:
                        connection.putheader("Transfer-Encoding", "chunked")
                    elif self.headers.get("content-length") is not None:
                        connection.putheader("Content-Length", self.headers["content-length"])
                    connection.endheaders(body, encode_chunked=chunked)
                    response = connection.getresponse()
                    break
                except STALE_ERRORS:
                    # No status received: an idle socket claude.ai already closed.
                    connection.close()
                    if attempt == 2 or not reused or not replayable:
                        raise
            if response.status == 101 or "text/event-stream" in response.getheader("content-type", ""):
                self.connection.settimeout(None)
                if connection.sock is not None:
                    connection.sock.settimeout(None)
            prefix, replacement = b"", None
            media = response.getheader("content-type", "").split(";", 1)[0].strip().lower()
            if catalog and response.status == 200 and (media == "application/json" or media.endswith("+json")):
                prefix = response.read(MAX_BODY + 1)
                try:
                    obj = json.loads(_decode(prefix, response.getheader("content-encoding", "")))
                    models = self.server.models.get()
                    if models is None:
                        raise ValueError("models unavailable")
                    modified = inject_code_surface(obj, models)
                    added = _code_ids(modified) - _code_ids(obj)
                    if added:
                        replacement = json.dumps(modified, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
                        self.server.remember_ids(added)
                except Exception:
                    replacement = None
            if catalog:
                print("catalog %s surfaces=%s injected=%s" % (
                    json.dumps(urlsplit(self.path).path), json.dumps(_surface_summary(prefix, response)),
                    replacement is not None), flush=True)
            started = True
            self.relay_response(response, prefix, replacement)
            if response.status == 101:
                duplex(self.connection, connection.sock, self.rfile, response.fp)
                self.close_connection = True
            elif not response.isclosed():
                # Never reuse a connection whose last reply was not fully consumed.
                connection.close()
        except Exception as exc:
            # Class name only: exception text may carry request details.
            print("error %s %s %s" % (self.command, json.dumps(urlsplit(self.path).path),
                                      type(exc).__name__), flush=True)
            if not started:
                self.send_error(502)
            self.close_connection = True

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _forward


def reachable(port=LISTEN_PORT):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        connection.request("GET", "/health")
        response = connection.getresponse()
        return response.status == 200 and response.read(64) == HEALTH_BODY
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=LISTEN_PORT)
    parser.add_argument("--directory", type=Path, default=STATE_DIR)
    parser.add_argument("--preflight", action="store_true")
    args = parser.parse_args()
    with PickerServer(args.port, args.directory, bind_and_activate=not args.preflight) as server:
        if args.preflight:
            if enabled(args.directory) and server.tls_context() is None:
                raise RuntimeError("Desktop picker TLS material is invalid")
            code_version("picker")
            return
        serve_child(server, "picker", __file__)


if __name__ == "__main__":
    main()
