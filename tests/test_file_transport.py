"""Offline attachment transport tests, including a real loopback TLS exchange."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import os
from pathlib import Path
import socket
import ssl
import tempfile
import threading
import time
import traceback
import unittest
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from bridge_mcp import file_transport as transport
from bridge_mcp.errors import LaneError


HOST = "files.oaiusercontent.com"
TARGET = "/opaque-object?sig=PRIVATE_SIGNATURE%2B%3D&part=1"
FILE = {"file_id": "file-PRIVATE_ID", "download_url": f"https://{HOST}{TARGET}"}
OK = b"HTTP/1.1 200 OK\r\n"
SMALL = OK + b"Content-Length: 3\r\n\r\nabc"
CHUNKED = OK + b"Transfer-Encoding: chunked\r\n\r\n"
PUBLIC = "8.8.8.8"  # Numeric fixtures only. All dials are intercepted.


def records(*ips):
    return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
            for ip in ips]


class FileTransportTests(unittest.TestCase):
    def setUp(self):
        self.env = self.enterContext(patch.object(os, "environ", {}))
        self.dns = self.enterContext(patch.object(socket, "getaddrinfo", return_value=records(PUBLIC)))
        self.dial = self.enterContext(patch.object(socket.socket, "connect"))
        self.context = self.enterContext(patch.object(transport.tls, "context"))
        self.wire = self.context.return_value.wrap_socket.return_value.__enter__.return_value
        self.wire.recv.return_value = SMALL

    def rejected(self, code, file=FILE, remaining=3):
        with self.assertRaises(LaneError) as caught:
            transport.fetch(file, remaining)
        self.assertEqual(caught.exception.code, code)
        self.assertIsNone(caught.exception.__context__)

    def test_required_fields_and_budget_checked_before_io(self):
        for item in (None, "path", {}, {"path": "local.png"}, {"download_url": FILE["download_url"]},
                     {"file_id": "id"}, {**FILE, "file_id": "  "}, {**FILE, "file_id": 7},
                     {**FILE, "download_url": [FILE["download_url"]]}):
            self.rejected("invalid_file", file=item)
        for remaining in (0, -1, True, 3.0):
            self.rejected("file_too_large", remaining=remaining)
        self.dns.assert_not_called()
        self.context.assert_not_called()
        self.dial.assert_not_called()

    def test_only_exact_https_origins_even_with_extra_hosts(self):
        self.env["BRIDGE_MCP_FILE_HOSTS"] = (
            " assets.example.test, *.example.test, .example.test, https://other.test, 127.0.0.1, "
            "8.8.8.8, [::1], localhost, a.localhost, metadata.internal, a.local, bad-.test, .test, a.test. ")
        invalid_hosts = ["chatgpt.com", "oaiusercontent.com", "foo.oaiusercontent.com", f"evil.{HOST}",
                         f"{HOST}.evil.test", HOST + ".", HOST + ":", HOST + ":80", HOST + ":0443",
                         f"user:PRIVATE_CREDENTIAL@{HOST}", f"@{HOST}", f"{HOST}@evil.test", "%66" + HOST[1:],
                         "assets.example.test.evil.test", "sub.assets.example.test", "foo.example.test",
                         "other.test", "127.0.0.1", "8.8.8.8", "[::1]", "localhost", "a.localhost", "a.local",
                         "metadata.internal", "bad-.test", ".test", "a.test."]
        urls = [f"https://{host}/file" for host in invalid_hosts] + [
            f"http://{HOST}/file", "file:///etc/passwd", "data:text/plain,test", r"C:\docs\a.txt",
            r"\\server\share\file", "/etc/passwd", f"https://{HOST}", f"https://{HOST}//evil.test/",
            f"https://{HOST}/file#secret", f"https://{HOST}/file\\private", f"\nhttps://{HOST}/file",
            f"https://{HOST}/file\r\nInjected: header", f"https://{HOST}/file\x00", f"https://{HOST}/file\t",
        ]
        for index, url in enumerate(urls):
            with self.subTest(case=index):
                self.rejected("invalid_file", file={**FILE, "download_url": url})
        self.dns.assert_not_called()
        self.dial.assert_not_called()

    def test_private_mixed_special_and_tunnel_answers_rejected_before_connect(self):
        for ip in ("0.0.0.0", "127.0.0.1", "10.0.0.1", "169.254.169.254", "172.16.0.1", "192.168.0.1",
                   "100.64.0.1", "192.0.2.1", "224.0.0.1", "::", "::1", "::ffff:127.0.0.1", "fc00::1",
                   "fe80::1", "fec0::1", "ff02::1", "64:ff9b::7f00:1", "2002:7f00:1::1", "2001::1"):
            with self.subTest(ip=ip):
                self.dns.return_value = records(PUBLIC, ip)
                self.rejected("file_download")
        self.dial.assert_not_called()

    def test_dns_is_pinned_even_if_a_second_lookup_would_rebind(self):
        ip = "2606:4700:4700::1111"
        self.dns.side_effect = [records(ip), records("::1")]
        self.assertEqual(transport.fetch(FILE, 3), (b"abc", "application/octet-stream", "attachment"))
        self.dns.assert_called_once_with(HOST + ".", 443, type=socket.SOCK_STREAM)
        self.dial.assert_called_once_with((ip, 443))
        self.context.assert_called_once_with()
        self.assertEqual(self.context.return_value.wrap_socket.call_args.kwargs["server_hostname"], HOST)

    def test_optional_metadata_is_a_hint_not_a_path(self):
        self.wire.recv.return_value = OK + (b"Content-Type: Image/PNG; x=PRIVATE_META\r\n"
                                            b"Content-Disposition: attachment; filename=PRIVATE_FILE\r\n"
                                            b"Content-Length: 3\r\n\r\nabc")
        for name in (None, "", "..", "/home/PRIVATE_NAME", r"C:\docs\PRIVATE_NAME", "../PRIVATE_NAME",
                     "PRIVATE_NAME%2fkey", "PRIVATE_NAME\x00", FILE["download_url"], "PRIVATE_NAME\u202eexe"):
            item = {**FILE, "file_name": name, "mime_type": name}
            self.assertEqual(transport.fetch(item, 3), (b"abc", "image/png", "attachment"))
        item = {**FILE, "file_name": "사진 (1).png", "mime_type": "IMAGE/PNG; name=PRIVATE_NAME"}
        self.assertEqual(transport.fetch(item, 3), (b"abc", "image/png", "사진 (1).png"))

    def test_declared_and_streamed_limits_and_exact_boundary(self):
        self.wire.recv.side_effect = [OK + b"Content-Length: 4\r\n\r\n"]
        self.rejected("file_too_large")
        self.assertEqual(self.wire.recv.call_count, 1)
        self.wire.recv.side_effect = [OK + b"Content-Length: 33554433\r\n\r\n"]
        self.rejected("file_too_large", remaining=1 << 30)
        self.wire.recv.side_effect = [CHUNKED, b"2\r\nab\r\n", b"2\r\ncd\r\n0\r\n\r\n"]
        self.rejected("file_too_large")
        self.wire.recv.side_effect = [OK + b"\r\na", b"bcd", b""]
        self.rejected("file_too_large")
        self.wire.recv.side_effect = [CHUNKED + b"1\r\na\r\n2\r\nb", b"c\r\n0\r\n\r\n"]
        self.assertEqual(transport.fetch(FILE, 3)[0], b"abc")
        self.wire.recv.side_effect = [OK + b"\r\nab", b"c", b""]
        self.assertEqual(transport.fetch(FILE, 3)[0], b"abc")

    def test_no_redirect_retry_or_partial_malformed_encoded_response(self):
        cases = [b"HTTP/1.1 302 Found\r\nLocation: https://127.0.0.1/PRIVATE_PATH\r\n\r\n",
                 b"HTTP/1.1 206 Partial Content\r\nContent-Length: 1\r\n\r\na",
                 OK + b"Content-Range: bytes 0-1/3\r\n\r\nab", OK + b"Content-Length: 3\r\n\r\nab",
                 OK + b"Content-Length: 0\r\n\r\n", OK + b"Content-Length: 1\r\n\r\nab",
                 OK + b"Content-Length: 1\r\nContent-Length: 3\r\n\r\nabc",
                 OK + b"Content-Encoding: gzip\r\nContent-Encoding: identity\r\n\r\nab",
                 CHUNKED + b"3\r\nab", CHUNKED + b"3\r\nabc\r\n",
                 OK + b"Content-Length: 1\r\nTransfer-Encoding: chunked\r\n\r\n1\r\na\r\n0\r\n\r\n"]
        for index, packet in enumerate(cases):
            with self.subTest(case=index):
                self.wire.recv.side_effect = [packet, b""]
                self.rejected("file_download")
        self.assertEqual(self.dial.call_count, len(cases))
        self.assertEqual(self.wire.sendall.call_count, len(cases))

    def test_signed_target_and_parser_errors_never_logged_or_exposed(self):
        output = io.StringIO()
        with self.assertNoLogs(level="DEBUG"), redirect_stdout(output), redirect_stderr(output):
            for error in (OSError(FILE["download_url"]), b"HTTP/1.1 PRIVATE_HEADER\r\n\r\n"):
                self.wire.recv.side_effect = [error]
                try:
                    transport.fetch(FILE, 3)
                except LaneError as exc:
                    self.assertEqual(exc.code, "file_download")
                    self.assertIsNone(exc.__context__)
                    self.assertNotIn("PRIVATE", traceback.format_exc())
                    self.assertNotIn(HOST, str(exc))
                else:
                    self.fail("malformed response accepted")
        self.assertEqual(output.getvalue(), "")

    def test_absolute_budget_not_reset_by_slow_drip(self):
        now = 0.0
        packets = iter([OK, b"Content-Length: 3\r\n\r\n", b"a", b"b", b"c"])

        def read(_):
            nonlocal now
            now += transport._TIMEOUT * 0.4
            return next(packets)

        self.wire.recv.side_effect = read
        with patch.object(transport, "monotonic", lambda: now):
            self.rejected("timeout")
        self.assertEqual(self.wire.recv.call_count, 3)

    def test_stalled_dns_cannot_hold_caller_past_deadline(self):
        release = threading.Event()
        exited = threading.Event()

        def stalled(*args, **kwargs):
            release.wait(3)
            exited.set()
            raise socket.gaierror

        self.dns.side_effect = stalled
        try:
            start = time.monotonic()
            with patch.object(transport, "_TIMEOUT", 0.1):
                self.rejected("timeout")
            self.assertLess(time.monotonic() - start, 2)
        finally:
            release.set()
        self.assertTrue(exited.wait(1))
        self.dial.assert_not_called()


class LoopbackTLSTests(unittest.TestCase):
    """Inject DNS and the TCP destination only; use the real TLS and HTTP layers."""

    @classmethod
    def setUpClass(cls):
        root = Path(cls.enterClassContext(tempfile.TemporaryDirectory()))
        cls.cert = root / "fixture.pem"
        key = ec.generate_private_key(ec.SECP256R1())
        subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "media.example.test")])
        now = datetime.now(timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                .public_key(key.public_key()).serial_number(1).not_valid_before(now - timedelta(hours=1))
                .not_valid_after(now + timedelta(hours=1))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName("media.example.test")]), critical=False)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .sign(key, hashes.SHA256()))
        cls.cert.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        keyfile = root / "fixture.key"
        keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()))
        cls.server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        cls.server.load_cert_chain(cls.cert, keyfile)

    def exchange(self, host, response):
        names = []
        self.server.set_servername_callback(lambda _, name, __: names.append(name))
        listener = self.enterContext(socket.socket())
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(3)
        original_connect = socket.socket.connect

        def loopback(sock, address):
            self.assertEqual(address, (PUBLIC, 443))
            original_connect(sock, listener.getsockname())

        def serve():
            raw, _ = listener.accept()
            with raw:
                raw.settimeout(3)
                try:
                    with self.server.wrap_socket(raw, server_side=True) as conn:
                        request = b""
                        while b"\r\n\r\n" not in request:
                            part = conn.recv(4096)
                            if not part:
                                break
                            request += part
                        conn.sendall(response)
                        return request
                except (ssl.SSLError, ConnectionResetError):
                    return b""

        env = {"BRIDGE_MCP_FILE_HOSTS": " media.EXAMPLE.test, wrong.example.test ", "SSL_CERT_FILE": str(self.cert),
               "HTTPS_PROXY": "http://user:PRIVATE_PROXY@proxy.invalid", "ALL_PROXY": "http://proxy.invalid"}
        with (ThreadPoolExecutor(1) as pool, patch.object(os, "environ", env),
              patch.object(socket, "getaddrinfo", return_value=records(PUBLIC)) as dns,
              patch.object(socket.socket, "connect", loopback)):
            server = pool.submit(serve)
            try:
                result = transport.fetch({**FILE, "download_url": f"https://{host}:443{TARGET}",
                                          "file_name": "sample.txt", "mime_type": "text/plain"}, 3)
            except LaneError as exc:
                result = exc.code
            request = server.result(timeout=4)
        dns.assert_called_once_with(host + ".", 443, type=socket.SOCK_STREAM)
        self.assertEqual(names, [host])
        return result, request

    def test_real_tls_signed_get_no_proxy_credentials_or_client_metadata(self):
        result, request = self.exchange("media.example.test", SMALL)
        self.assertEqual(result, (b"abc", "text/plain", "sample.txt"))
        self.assertEqual(request, (f"GET {TARGET} HTTP/1.1\r\nHost: media.example.test\r\n"
                                   "Accept-Encoding: identity\r\nConnection: close\r\n\r\n").encode("ascii"))

    def test_wrong_certificate_hostname_stops_before_get(self):
        self.assertEqual(self.exchange("wrong.example.test", SMALL), ("file_download", b""))

    def test_truncated_tls_body_does_not_return_partial_bytes(self):
        result, request = self.exchange("media.example.test", SMALL[:-1])
        self.assertTrue(request)
        self.assertEqual(result, "file_download")
