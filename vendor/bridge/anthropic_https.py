"""Tunnel-only HTTPS proxy: terminate fixed OAuth API hosts, CONNECT all others.

The relay owns the CONNECT switch, the watchdog supervises the TLS worker. No
system trust store is changed. Only the exact ssh placeholder is replaced; the
saved login travels upstream over verified TLS. A failed worker closes only the
Anthropic route, leaving other hosts' end-to-end TLS on the CONNECT switch.
"""
from __future__ import annotations

import argparse
import datetime as dt
import http.client
import http.server
import json
import os
import socket
import ssl
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

from proc_identity import code_version, process_created


class ChildStatus:
    """Local generation-addressed drain, shared by the three child entry points."""
    def __init__(self, role, source=None):
        self.role, self.pid = role, os.getpid()
        self.started, self.created = time.time(), process_created()
        self.home = Path(os.environ.get("CODEX_BRIDGE_HOME") or Path.home() / ".codex-bridge").expanduser().resolve()
        self.version = code_version(role)
        self.path = self.home / "run" / ("%s.%d.json" % (role, self.pid))
        self.drain_path = self.path.with_suffix(".drain")
        self.lock = threading.Lock()
        self.active = 0
        self.listeners = {}
        self.endpoints = []
        self.closers, self.finishers = [], []
        self.drain_ack = None
        self.dirty, self.last_write = True, float("-inf")

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.publish()
        return self

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)
        self.path.with_suffix(".json.tmp").unlink(missing_ok=True)
        self.drain_path.unlink(missing_ok=True)

    def add_listener(self, endpoint, close, finish=lambda: None):
        with self.lock:
            self.endpoints.append(endpoint)
            self.listeners[str(endpoint)] = True
            self.closers.append(close)
            self.finishers.append(finish)
            self.dirty = True

    def connection_opened(self):
        with self.lock:
            self.active += 1
            self.dirty = True

    def connection_closed(self):
        with self.lock:
            self.active -= 1
            self.dirty = True

    def publish(self):
        with self.lock:
            now = time.monotonic()
            if not self.dirty or now - self.last_write < 1:
                return
            data = dict(role=self.role, pid=self.pid, started=self.started,
                        created=self.created, version=self.version, home=str(self.home),
                        endpoints=self.endpoints, listening=any(self.listeners.values()),
                        listening_by_endpoint=self.listeners, active=self.active,
                        drain_ack=self.drain_ack)
            temporary = self.path.with_suffix(".json.tmp")
            try:
                temporary.write_text(json.dumps(data), encoding="utf-8")
                # Windows readers can transiently deny replacement. In particular
                # the drain ACK must not kill run() after listeners were closed.
                for attempt in range(8):
                    try:
                        os.replace(temporary, self.path)
                        break
                    except OSError:
                        if attempt == 7:
                            return False  # Keep dirty; run() retries next tick.
                        time.sleep(0.01)
            except OSError:
                return False
            self.dirty, self.last_write = False, now
            return True

    def drain_requested(self):
        try:
            data = json.loads(self.drain_path.read_text(encoding="utf-8"))
            token = data.get("token")
            if (data.get("created") == self.created and isinstance(token, str) and token):
                return token
        except (OSError, ValueError, AttributeError):
            pass
        return None

    def run(self):
        while True:
            token = self.drain_requested() if self.drain_ack is None else None
            if token is not None:
                # Each close synchronizes with accept/dispatch before we inspect active.
                for close in self.closers:
                    close()
                with self.lock:
                    self.listeners = {key: False for key in self.listeners}
                    self.drain_ack, self.dirty = token, True
                print("codex-bridge %s: listeners released for drain" % self.role, flush=True)
            self.publish()
            with self.lock:
                finished = self.drain_ack is not None and self.active == 0 and not self.dirty
            if finished:
                for finish in self.finishers:
                    finish()  # Join handlers, including their final socket cleanup.
                return
            time.sleep(0.1)


def serve_child(server, role, source):
    with ChildStatus(role, source) as state:
        server.start_child(state)
        state.run()


HOST = "api.anthropic.com"
# CC 2.1.301 sends the tunnel OAuth bearer to these production HTTP APIs.
# Login/token-exchange sites and Chrome's WebSocket-payload auth are NOT these.
INTERCEPT_HOSTS = frozenset({HOST, "mcp-proxy.anthropic.com"})
DEFAULT_PORT = 4143
DEFAULT_FRONT_PORT = 4144
PLACEHOLDER = "ssh-placeholder"
# Model inference on api.anthropic.com is served by the bridge, not upstream:
# Claude Desktop's standard-mode Code tab forces the first-party base URL (it
# refuses an ANTHROPIC_BASE_URL override) but honours HTTPS_PROXY, so this is
# its only way onto bridge lanes. Everything else (login, policy, Remote
# Control, GrowthBook, MCP) still goes upstream. CODEX_BRIDGE_HTTPS_INFERENCE=0
# sends inference upstream again.
BRIDGE_PATHS = frozenset({"/v1/messages", "/v1/messages/count_tokens"})
BRIDGE_SECRET = Path(__file__).resolve().parent / ".bridge-secret"
HOP_HEADERS = {"connection", "proxy-connection", "proxy-authorization", "keep-alive",
               "transfer-encoding", "te", "trailer", "upgrade"}


def state_dir():
    return Path(os.environ.get("CODEX_BRIDGE_HTTPS_DIR") or
                Path.home() / ".codex-bridge" / "https")


def proxy_port():
    return int(os.environ.get("CODEX_BRIDGE_HTTPS_PORT", str(DEFAULT_PORT)))


def front_port():
    return int(os.environ.get("CODEX_BRIDGE_HTTPS_FRONT_PORT", str(DEFAULT_FRONT_PORT)))


def raise_inherited_priority():
    """Undo a below-normal CPU class passed down by Task Scheduler; returns the class now.

    A scheduled task runs at below normal unless told otherwise, and children
    inherit it. Every session goes through these servers: with the PC busy the
    status page took 1-11 s instead of 0.05 s, and `agy login --status`, a
    grandchild, outlasted its 15 s limit (2026-12-22). A higher class stays.
    """
    if os.name != "nt":
        return None
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.GetPriorityClass.argtypes = [wintypes.HANDLE]
    kernel.GetPriorityClass.restype = wintypes.DWORD
    kernel.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    me = kernel.GetCurrentProcess()
    if kernel.GetPriorityClass(me) in (0x4000, 0x40):  # BELOW_NORMAL, IDLE
        kernel.SetPriorityClass(me, 0x20)  # NORMAL
    return kernel.GetPriorityClass(me)


def strip_inherited_tunnel_proxy(environment):
    """Keep server traffic out of the client-facing inference tunnel.

    A watchdog launched from Claude inherits its HTTPS_PROXY. Sending bridge
    requests through that tunnel fails Python CA verification, or loops back
    into the bridge if the tunnel CA is trusted. Preserve unrelated proxies.
    """
    port = int(environment.get("CODEX_BRIDGE_HTTPS_FRONT_PORT", str(DEFAULT_FRONT_PORT)))
    for name in tuple(environment):
        if name.lower() not in ("https_proxy", "http_proxy", "all_proxy"):
            continue
        try:
            endpoint = urlsplit(environment[name])
            owned = (endpoint.scheme == "http"
                     and endpoint.hostname in ("127.0.0.1", "localhost", "::1")
                     and endpoint.port == port
                     and endpoint.username is None and endpoint.password is None)
        except ValueError:
            owned = False
        if owned:
            environment.pop(name, None)


def bridge_port():
    return int(os.environ.get("CODEX_BRIDGE_PORT", "4141"))


def bridge_route(host, path):
    return (host == HOST and urlsplit(path).path in BRIDGE_PATHS
            and os.environ.get("CODEX_BRIDGE_HTTPS_INFERENCE", "1") != "0")


def _private_directory(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    _restrict_path(path, directory=True)


def _restrict_path(path, *, directory=False):
    if path.is_symlink():
        raise RuntimeError("HTTPS certificate paths must not be symlinks")
    if os.name != "nt":
        os.chmod(path, 0o700 if directory else 0o600)
        return
    # Replace, rather than add to, the DACL. The directory is hardened BEFORE
    # any key is created; children inherit only this user's full-control ACE.
    import ctypes
    from ctypes import wintypes
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                          wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), 8, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD()
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        data = ctypes.create_string_buffer(size.value)
        if not advapi.GetTokenInformation(token, 1, data, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        sid = ctypes.c_void_p.from_buffer(data).value
        text = wintypes.LPWSTR()
        advapi.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
        if not advapi.ConvertSidToStringSidW(sid, ctypes.byref(text)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            sddl = "D:P(A;" + ("OICI" if directory else "") + ";FA;;;" + text.value + ")"
        finally:
            kernel.LocalFree(ctypes.cast(text, ctypes.c_void_p))
    finally:
        kernel.CloseHandle(token)
    descriptor = ctypes.c_void_p()
    advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.c_void_p]
    if not advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        advapi.SetFileSecurityW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
        if not advapi.SetFileSecurityW(str(path), 0x80000004, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.LocalFree(descriptor)


def _write_private(path, content):
    temporary = path.with_suffix(path.suffix + ".tmp")
    if temporary.is_symlink():
        raise RuntimeError("HTTPS certificate paths must not be symlinks")
    if temporary.exists():
        _restrict_path(temporary)
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(content)
    os.replace(temporary, path)


def ensure_certificates(directory=None, *, now=None):
    """Stable 5-year, name-constrained CA; 90-day leaf, renewed 7 days early."""
    from cryptography import x509
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
    directory = Path(directory or state_dir())
    _private_directory(directory)
    now = now or dt.datetime.now(dt.timezone.utc)
    ca_path, ca_key_path = directory / "ca.pem", directory / "ca-key.pem"
    leaf_path, key_path = directory / "api.pem", directory / "api-key.pem"
    for path in (ca_path, ca_key_path, leaf_path, key_path):
        if path.exists():
            _restrict_path(path)
    if ca_path.exists() != ca_key_path.exists():
        raise RuntimeError("HTTPS CA pair is incomplete; restore it or rotate the HTTPS directory")
    if ca_path.exists() and ca_key_path.exists():
        ca = x509.load_pem_x509_certificate(ca_path.read_bytes())
        ca_key = serialization.load_pem_private_key(ca_key_path.read_bytes(), password=None)
        public = lambda key: key.public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
        if public(ca.public_key()) != public(ca_key.public_key()):
            raise RuntimeError("HTTPS CA key does not match certificate")
        constraints = ca.extensions.get_extension_for_class(x509.NameConstraints).value
        if set(constraints.permitted_subtrees or []) != {x509.DNSName(h) for h in INTERCEPT_HOSTS}:
            raise RuntimeError("HTTPS CA host scope changed; stop tunnel sessions and rotate the HTTPS directory")
        # Do not silently replace a root trusted by still-running sessions.
        if ca.not_valid_after_utc <= now + dt.timedelta(days=7):
            raise RuntimeError("HTTPS CA expires soon; stop tunnel sessions and rotate the HTTPS directory")
    else:
        ca_key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "codex-bridge local Anthropic CA")])
        ca = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
              .public_key(ca_key.public_key()).serial_number(x509.random_serial_number())
              .not_valid_before(now - dt.timedelta(minutes=5))
              .not_valid_after(now + dt.timedelta(days=1825))
              .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
              .add_extension(x509.NameConstraints([x509.DNSName(h) for h in sorted(INTERCEPT_HOSTS)], None), critical=True)
              .add_extension(x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True)
              .sign(ca_key, hashes.SHA256()))
        _write_private(ca_key_path, ca_key.private_bytes(serialization.Encoding.PEM,
                       serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        _write_private(ca_path, ca.public_bytes(serialization.Encoding.PEM))
    if leaf_path.exists() and key_path.exists():
        leaf = x509.load_pem_x509_certificate(leaf_path.read_bytes())
        leaf_key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        try:
            leaf.verify_directly_issued_by(ca)
            valid_key = (leaf.public_key().public_numbers() == leaf_key.public_key().public_numbers())
        except (ValueError, TypeError, InvalidSignature):
            valid_key = False
        names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        if (valid_key and set(names.get_values_for_type(x509.DNSName)) == INTERCEPT_HOSTS
                and leaf.not_valid_after_utc > now + dt.timedelta(days=7)):
            return ca_path, leaf_path, key_path
    key = ec.generate_private_key(ec.SECP256R1())
    leaf = (x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HOST)]))
            .issuer_name(ca.subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(min(now + dt.timedelta(days=90), ca.not_valid_after_utc))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(h) for h in sorted(INTERCEPT_HOSTS)]), critical=False)
            .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(ca_key, hashes.SHA256()))
    _write_private(key_path, key.private_bytes(serialization.Encoding.PEM,
                   serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    _write_private(leaf_path, leaf.public_bytes(serialization.Encoding.PEM))
    return ca_path, leaf_path, key_path


def swap_headers(headers, token_provider):
    """Return header pairs, preserving real credentials and duplicate headers."""
    headers = list(headers)
    def placeholder(name, value):
        return ((name.lower() == "authorization" and value.lower().startswith("bearer ")
                 and value[7:] == PLACEHOLDER) or
                (name.lower() == "x-api-key" and value == PLACEHOLDER))
    if not any(placeholder(k, v) for k, v in headers):
        return headers
    result = [(k, v) for k, v in headers if not placeholder(k, v)]
    if not any(k.lower() in ("authorization", "x-api-key") for k, _ in result):
        token = token_provider()
        if not isinstance(token, str) or not token or "\r" in token or "\n" in token:
            raise RuntimeError("saved login unavailable")
        result.append(("Authorization", "Bearer " + token))
    return result


def _saved_token():
    from backends.claude_primary_login import fresh_access_token
    return fresh_access_token(os.environ.get("CODEX_BRIDGE_CLAUDE_CREDENTIALS") or None)


def authority(value):
    parsed = urlsplit("//" + value)
    if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("invalid CONNECT authority")
    if not parsed.hostname or not parsed.port:
        raise ValueError("CONNECT needs a host and port")
    return parsed.hostname.lower().rstrip("."), parsed.port


def _pump(source, destination):
    try:
        while True:
            block = source.read1(65536) if hasattr(source, "read1") else source.recv(65536)
            if not block:
                break
            destination.sendall(block)
    except (OSError, ValueError):
        pass
    finally:
        try:
            destination.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def duplex(client, upstream, client_reader=None, upstream_reader=None):
    thread = threading.Thread(target=_pump, args=(client_reader or client, upstream), daemon=True)
    thread.start()
    _pump(upstream_reader or upstream, client)
    thread.join()  # A half-close leaves the opposite direction available.


class LocalServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def start_child(self, state):
        self.child_status = state
        self.daemon_threads = False
        self._stopping = threading.Event()
        thread = threading.Thread(target=self._serve_resilient)
        def close():
            self.shutdown()  # Wait for accept/dispatch to stop, not for handlers.
            http.server.HTTPServer.server_close(self)
            thread.join()
        state.add_listener(self.server_port, close, self.server_close)
        thread.start()

    def shutdown(self):
        stopping = getattr(self, "_stopping", None)
        if stopping is not None:
            stopping.set()  # Before the request: a retry must not outlive it.
        super().shutdown()

    def _serve_resilient(self):
        """serve_forever, resumed after a listener error until shutdown.

        A single WinError 10055 (WSAENOBUFS) out of select() once ended the
        relay's CONNECT-switch thread: port 4144 stayed bound with nobody
        accepting, the status still said listening, and every proxied
        connection was refused until the relay was replaced (2026-12-05).
        """
        delay = 0.5
        while not self._stopping.is_set():
            started = time.monotonic()
            try:
                self.serve_forever(poll_interval=0.1)
                return
            except Exception as exc:
                if self._stopping.is_set():
                    return
                if time.monotonic() - started > 60:
                    delay = 0.5
                print("codex-bridge listener %s: serve loop failed, retrying in %.1fs: %s: %s"
                      % (self.server_port, delay, type(exc).__name__, exc), file=sys.stderr, flush=True)
                self._stopping.wait(delay)
                delay = min(delay * 2, 30)

    def process_request(self, request, client_address):
        state = getattr(self, "child_status", None)
        if state is not None:
            state.connection_opened()  # Synchronous, before ThreadingMixIn dispatch.
        try:
            super().process_request(request, client_address)
        except BaseException:
            if state is not None:
                state.connection_closed()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            state = getattr(self, "child_status", None)
            if state is not None:
                state.connection_closed()

    def handle_error(self, request, client_address):
        # Exception messages/tracebacks may include request headers. Never log them.
        pass


class ProxyServer(LocalServer):
    def __init__(self, port=DEFAULT_PORT, directory=None, *, token_provider=_saved_token):
        # Bind before first-use generation: only one worker may create/rotate
        # this machine's CA at a time, even when two watchdogs start together.
        super().__init__(("127.0.0.1", port), ProxyHandler)
        try:
            self._configure_tls(directory, token_provider)
        except Exception:
            self.server_close()
            raise

    def _configure_tls(self, directory, token_provider):
        ca, leaf, key = ensure_certificates(directory)
        self.ca_path = ca
        self.token_provider = token_provider
        self.bridge_port = bridge_port()
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.minimum_version = ssl.TLSVersion.TLSv1_2
        self.tls.load_cert_chain(leaf, key)
        self.tls.set_alpn_protocols(["http/1.1"])
        self.tls.set_servername_callback(self._sni)
        self.upstream_tls = ssl.create_default_context()
        self.upstream_tls.minimum_version = ssl.TLSVersion.TLSv1_2
        self.upstream_tls.set_alpn_protocols(["http/1.1"])
        self.directory = ca.parent
        self._cert_checked = time.monotonic()

    def service_actions(self):
        if time.monotonic() - self._cert_checked > 86400:
            _, leaf, key = ensure_certificates(self.directory)
            self.tls.load_cert_chain(leaf, key)
            self._cert_checked = time.monotonic()

    @staticmethod
    def _sni(sock, name, context):
        if name is None or name.lower().rstrip(".") not in INTERCEPT_HOSTS:
            return ssl.ALERT_DESCRIPTION_UNRECOGNIZED_NAME
        sock.intercept_host = name.lower().rstrip(".")

    def handle_error(self, request, client_address):
        # Exception messages/tracebacks may include request headers. Never log them.
        pass


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def do_CONNECT(self):
        try:
            host, port = authority(self.path)
            if host in INTERCEPT_HOSTS:
                if port != 443:
                    return self.send_error(403, "Anthropic requires HTTPS port 443")
                self.send_response_only(200, "Connection Established")
                self.end_headers()
                self.wfile.flush()
                self.connection.settimeout(30)
                with self.server.tls.wrap_socket(self.connection, server_side=True) as secured:
                    if getattr(secured, "intercept_host", None) != host:
                        return
                    TLSHandler(secured, self.client_address, self.server)
            else:
                self.send_error(403, "Host outside interception scope")
        except (OSError, ValueError):
            self.close_connection = True
        finally:
            self.close_connection = True

    def do_GET(self):
        if self.path == "/health":
            body = b"codex-bridge-https-v1\n"
            self.send_response_only(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(403, "Use CONNECT for HTTPS")


class FrontServer(LocalServer):
    """Stable CONNECT switch, owned by the socket relay; never sees TLS plaintext."""
    def __init__(self, port=None, *, interceptor_port=None):
        self.interceptor_port = interceptor_port if interceptor_port is not None else proxy_port()
        super().__init__(("127.0.0.1", front_port() if port is None else port), FrontHandler)


class FrontHandler(ProxyHandler):
    def do_GET(self):
        if self.path != "/health" or not reachable(self.server.interceptor_port):
            return self.send_error(503, "HTTPS interceptor unavailable")
        super().do_GET()

    def do_CONNECT(self):
        try:
            host, port = authority(self.path)
            if host in INTERCEPT_HOSTS:
                if port != 443:
                    return self.send_error(403, "Anthropic requires HTTPS port 443")
                destination = ("127.0.0.1", self.server.interceptor_port)
            else:
                destination = (host, port)
            with socket.create_connection(destination, timeout=20) as upstream:
                upstream.settimeout(None)
                if host in INTERCEPT_HOSTS:
                    upstream.sendall(("CONNECT %s:443 HTTP/1.1\r\nHost: %s:443\r\n\r\n" % (host, host)).encode("ascii"))
                else:
                    self.send_response_only(200, "Connection Established")
                    self.end_headers()
                    self.wfile.flush()
                duplex(self.connection, upstream, self.rfile)
        except (OSError, ValueError):
            # No direct fallback for Anthropic, including when the worker is down.
            self.send_error(502, "HTTPS route unavailable")
        finally:
            self.close_connection = True


class TLSHandler(ProxyHandler):
    def parse_request(self):
        if not super().parse_request():
            return False
        # BaseHTTPRequestHandler normalizes // before dispatch; reject the raw
        # target as well, so its normalization never hides an absolute authority.
        if self.requestline.split()[1].startswith("//"):
            self.send_error(403, "Origin-form request required")
            return False
        return True

    def do_CONNECT(self):
        self.send_error(403, "Nested CONNECT forbidden")

    def framing(self):
        lengths = self.headers.get_all("content-length", [])
        transfer = self.headers.get_all("transfer-encoding", [])
        if len(lengths) > 1 or len(transfer) > 1 or (lengths and transfer):
            raise ValueError("ambiguous request framing")
        if transfer and transfer[0].lower() != "chunked":
            raise ValueError("unsupported transfer encoding")
        if lengths and (not lengths[0].isascii() or not lengths[0].isdigit()):
            raise ValueError("invalid content length")
        return (int(lengths[0]) if lengths else 0), bool(transfer)

    def request_body(self):
        size, chunked = self.framing()
        if chunked:
            while True:
                line = self.rfile.readline(8193)
                if len(line) > 8192 or not line.endswith(b"\r\n"):
                    raise ValueError("invalid chunk")
                size = int(line.split(b";", 1)[0], 16)
                if size < 0:
                    raise ValueError("invalid chunk")
                if size == 0:
                    # Discard trailers (hop-by-hop), with a bounded total size.
                    used = 0
                    while True:
                        line = self.rfile.readline(8193)
                        used += len(line)
                        if not line or used > 65536:
                            raise ValueError("invalid trailers")
                        if line == b"\r\n":
                            return
                yield from self._read_bytes(size)
                if self.rfile.read(2) != b"\r\n":
                    raise ValueError("invalid chunk terminator")
        else:
            yield from self._read_bytes(size)

    def _read_bytes(self, size):
        while size:
            block = self.rfile.read(min(65536, size))
            if not block:
                raise ValueError("truncated body")
            size -= len(block)
            yield block

    def relay_response(self, response):
        self.send_response_only(response.status, response.reason)
        upgrade = response.status == 101
        connection_tokens = {v.strip().lower() for v in response.getheader("connection", "").split(",")}
        stripped = (HOP_HEADERS | connection_tokens) - ({"connection", "upgrade"} if upgrade else set())
        for name, value in response.getheaders():
            if name.lower() not in stripped and name.lower() != "content-length":
                self.send_header(name, value)
        no_body = self.command == "HEAD" or response.status in (101, 204, 304)
        if not no_body:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.flush()
        if no_body:
            return
        while True:
            block = response.read1(65536)
            if not block:
                break
            self.wfile.write(("%x\r\n" % len(block)).encode("ascii") + block + b"\r\n")
            self.wfile.flush()
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _forward(self):
        connection = None
        started = False
        try:
            host = getattr(self.connection, "intercept_host", None)
            hosts = self.headers.get_all("host", [])
            if (host not in INTERCEPT_HOSTS or len(hosts) != 1
                    or authority(hosts[0] if ":" in hosts[0] else hosts[0] + ":443") != (host, 443)):
                return self.send_error(403, "Host outside interception scope")
            target = urlsplit(self.path)
            if target.scheme or target.netloc or not self.path.startswith("/") or self.path.startswith("//"):
                return self.send_error(403, "Origin-form request required")
            self.framing()
            headers = swap_headers(self.headers.items(), self.server.token_provider)
            to_bridge = bridge_route(host, self.path)
            if to_bridge:
                # Loopback bridge; a queued lane may take minutes before headers.
                connection = http.client.HTTPConnection("127.0.0.1", self.server.bridge_port, timeout=600)
                try:
                    secret = BRIDGE_SECRET.read_text(encoding="utf-8").strip()
                except OSError:
                    secret = ""
                if secret:  # shared-server gate (proxy.GATE_HEADER)
                    headers = [(k, v) for k, v in headers if k.lower() != "x-codex-bridge-token"]
                    headers.append(("x-codex-bridge-token", secret))
            else:
                connection = http.client.HTTPSConnection(host, 443, timeout=120, context=self.server.upstream_tls)
            connection.connect()  # Verify upstream BEFORE sending any credentials.
            connection.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
            upgrade = self.headers.get("upgrade", "").lower() == "websocket"
            connection_tokens = {v.strip().lower() for v in self.headers.get("connection", "").split(",")}
            strip = (HOP_HEADERS | connection_tokens) - ({"connection", "upgrade"} if upgrade else set())
            for name, value in headers:
                if name.lower() not in strip and name.lower() != "content-length":
                    connection.putheader(name, value)
            body = self.request_body()
            chunked = bool(self.headers.get("transfer-encoding"))
            if chunked and to_bridge:
                # The bridge reads only Content-Length. Decode before forwarding
                # so neither chunk markers nor trailers become inference input.
                body = b"".join(body)
                connection.putheader("Content-Length", str(len(body)))
                chunked = False
            elif chunked:
                connection.putheader("Transfer-Encoding", "chunked")
            elif self.headers.get("content-length") is not None:
                connection.putheader("Content-Length", self.headers["content-length"])
            connection.endheaders(body, encode_chunked=chunked)
            response = connection.getresponse()
            if response.status == 101 or "text/event-stream" in response.getheader("content-type", ""):
                # RC's worker ingress is an SSE stream; do not impose a new
                # idle lifetime on it (the client owns reconnect/watchdogs).
                self.connection.settimeout(None)
                if connection.sock is not None:
                    connection.sock.settimeout(None)
            started = True
            self.relay_response(response)
            if response.status == 101:
                duplex(self.connection, connection.sock, self.rfile, response.fp)
                self.close_connection = True
        except Exception:
            if not started:
                self.send_error(502, "Anthropic HTTPS forwarding unavailable")
            self.close_connection = True
        finally:
            if connection is not None:
                connection.close()

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _forward


def reachable(port=None):
    connection = http.client.HTTPConnection("127.0.0.1", port or proxy_port(), timeout=1)
    try:
        connection.request("GET", "/health")
        response = connection.getresponse()
        return response.status == 200 and response.read(64) == b"codex-bridge-https-v1\n"
    except (OSError, http.client.HTTPException):
        return False
    finally:
        connection.close()


def tunnel_environment(environment):
    """Process-local proxy/CA only. Never silently displace corporate networking."""
    port = front_port()
    url = "http://127.0.0.1:%d" % port
    ca = state_dir() / "ca.pem"
    for name in ("https_proxy", "HTTPS_PROXY", "http_proxy", "HTTP_PROXY", "ALL_PROXY", "all_proxy"):
        if environment.get(name) and environment[name] != url:
            raise RuntimeError("Remote Control HTTPS conflicts with an existing proxy; use CODEX_BRIDGE_REMOTE=0")
    if environment.get("NODE_EXTRA_CA_CERTS") not in (None, "", str(ca)):
        raise RuntimeError("Remote Control HTTPS conflicts with an existing CA bundle; use CODEX_BRIDGE_REMOTE=0")
    for name in ("NO_PROXY", "no_proxy"):
        entries = environment.get(name, "").replace(",", " ").split()
        if any(item.lower() not in ("localhost", "127.0.0.1", "::1") for item in entries):
            raise RuntimeError("Remote Control HTTPS requires loopback-only NO_PROXY; use CODEX_BRIDGE_REMOTE=0")
    if environment.get("NODE_TLS_REJECT_UNAUTHORIZED") == "0":
        raise RuntimeError("Remote Control HTTPS requires certificate verification")
    if not ca.is_file() or not reachable(port):
        raise RuntimeError("Remote Control HTTPS is unavailable; start the relay/interceptor or use CODEX_BRIDGE_REMOTE=0")
    return {"HTTPS_PROXY": url, "https_proxy": url,
            "NO_PROXY": "127.0.0.1,localhost,::1", "no_proxy": "127.0.0.1,localhost,::1",
            "NODE_EXTRA_CA_CERTS": str(ca)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=proxy_port())
    parser.add_argument("--directory", type=Path, default=state_dir())
    parser.add_argument("--preflight", action="store_true")
    args = parser.parse_args()
    if args.preflight:
        from backends.claude_primary_login import fresh_access_token  # Validate runtime imports without reading credentials.
        server = ProxyServer.__new__(ProxyServer)
        server._configure_tls(args.directory, _saved_token)
        code_version("https")
        return
    with ProxyServer(args.port, args.directory) as server:
        print("codex-bridge HTTPS listener on 127.0.0.1:%d" % server.server_port, flush=True)
        serve_child(server, "https", __file__)


if __name__ == "__main__":
    main()
