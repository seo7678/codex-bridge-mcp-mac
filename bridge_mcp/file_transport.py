"""Receive an Apps SDK file in memory, without passing its signed URL downstream.

The Apps SDK reference specifies fields, not a stable set of download hosts.
Only the exact host in OpenAI's public Actions sending-files example is enabled
by default. BRIDGE_MCP_FILE_HOSTS adds comma-separated exact DNS names, not
suffixes, wildcards, URLs or IPs. Only add trusted attachment origins.
"""

from concurrent.futures import Future
import ipaddress
import os
import re
import socket
import threading
from time import monotonic

import h11

from . import tls
from .errors import LaneError


_TIMEOUT = 30.0
_MAX_BYTES = 32 * 1024 * 1024
_LOOKUPS = threading.BoundedSemaphore(8)
_URL = re.compile(r"https://([a-z0-9.-]+)(?::443)?(/(?!/)[a-z0-9._~!$&'()*+,;=:@%/?-]+)", re.I | re.ASCII)
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def _target(file: dict) -> tuple[str, str]:
    key = file.get("file_id") if isinstance(file, dict) else None
    url = file.get("download_url") if isinstance(file, dict) else None
    match = isinstance(url, str) and len(url) <= 16384 and _URL.fullmatch(url)
    if not isinstance(key, str) or not key.strip() or not match:
        raise LaneError("invalid_file", "ChatGPT 첨부 파일을 확인하세요.")
    host = match[1].lower()
    extra = os.environ.get("BRIDGE_MCP_FILE_HOSTS", "").split(",")
    if (len(host) > 253 or "." not in host or not host.rsplit(".", 1)[1][0:1].isalpha()
            or not all(_LABEL.fullmatch(part) for part in host.split("."))
            or host.endswith((".localhost", ".local", ".internal"))
            or (host != "files.oaiusercontent.com" and host not in {item.strip().lower() for item in extra})):
        raise LaneError("invalid_file", "허용된 ChatGPT 첨부 파일 호스트가 아닙니다.")
    return host, match[2]  # Preserve the signed origin-form path and query verbatim.


def _left(deadline: float) -> float:
    left = deadline - monotonic()
    if left <= 0:
        raise TimeoutError
    return left


def _prepare(host: str, deadline: float):
    # getaddrinfo and loading the trust store have no socket timeout. Bound both
    # the caller's wait and the number of stuck lookups. No URL or socket here.
    result = Future()

    def lookup():
        try:
            records = socket.getaddrinfo(host + ".", 443, type=socket.SOCK_STREAM)
            addresses = [ipaddress.ip_address(record[4][0]) for record in records]
            for ip in addresses:
                if (not ip.is_global or ip.is_multicast or ip.is_reserved
                        or ip.version == 6 and (ip.is_site_local or ip.scope_id or ip.sixtofour or ip.teredo)):
                    raise ValueError
            _left(deadline)
            ctx = tls.context()
            ctx.keylog_filename = None
            result.set_result((addresses, ctx))
        except Exception as exc:
            result.set_exception(exc)
        finally:
            _LOOKUPS.release()

    if not _LOOKUPS.acquire(timeout=_left(deadline)):
        raise TimeoutError
    try:
        threading.Thread(target=lookup, daemon=True).start()
    except Exception:
        _LOOKUPS.release()
        raise
    return result.result(timeout=_left(deadline))


def _too_large() -> LaneError:
    return LaneError("file_too_large", "첨부 파일의 전체 용량 한도를 초과했습니다.")


def _exchange(sock, host: str, target: str, remaining: int, deadline: float) -> tuple[bytes, str]:
    # h11 (already used by httpx/uvicorn) handles framing, not I/O, URL logging,
    # proxy discovery, cookies, redirects, credentials or automatic decompression.
    http = h11.Connection(h11.CLIENT)
    request = h11.Request(method="GET", target=target, headers=[
        ("Host", host), ("Accept-Encoding", "identity"), ("Connection", "close")])
    sock.settimeout(_left(deadline))
    sock.sendall(http.send(request) + http.send(h11.EndOfMessage()))
    body = bytearray()
    content_type = ""
    while True:
        left = _left(deadline)
        event = http.next_event()
        if event is h11.NEED_DATA:
            sock.settimeout(left)
            http.receive_data(sock.recv(16384))
        elif isinstance(event, h11.Response):
            headers = dict(event.headers)
            if (event.status_code != 200 or b"content-range" in headers
                    or b"content-length" in headers and b"transfer-encoding" in headers
                    or any(k == b"content-encoding" and v.lower() != b"identity" for k, v in event.headers)):
                raise ValueError
            if int(headers.get(b"content-length", b"0")) > remaining:
                raise _too_large()
            content_type = headers.get(b"content-type", b"").decode("latin1")
        elif isinstance(event, h11.Data):
            if len(body) + len(event.data) > remaining:
                raise _too_large()
            body.extend(event.data)
        elif isinstance(event, h11.EndOfMessage):
            if not body or http.trailing_data[0]:
                raise ValueError
            return bytes(body), content_type
        else:
            raise ValueError


def _download(host: str, target: str, remaining: int, deadline: float) -> tuple[bytes, str]:
    addresses, ctx = _prepare(host, deadline)
    for ip in addresses:
        # Connect only to an already validated numeric address. The original DNS
        # name is still required for Host, SNI and certificate verification.
        with socket.socket(socket.AF_INET if ip.version == 4 else socket.AF_INET6) as raw:
            raw.settimeout(min(5, _left(deadline)))
            try:
                raw.connect((str(ip), 443))
            except OSError:
                continue
            raw.settimeout(_left(deadline))
            with ctx.wrap_socket(raw, server_hostname=host, suppress_ragged_eofs=False) as sock:
                return _exchange(sock, host, target, remaining, deadline)
    raise OSError


def _mime(declared, received: str) -> str:
    for value in (declared, received):
        if isinstance(value, str):
            mime = value.partition(";")[0].strip().lower()
            if mime != "application/octet-stream" and re.fullmatch(
                    r"(?:application|audio|font|image|message|model|multipart|text|video)/[a-z0-9][a-z0-9._+-]{0,126}", mime):
                return mime
    return "application/octet-stream"


def _display_name(name) -> str:
    # Never derive a name from the URL, file_id, Content-Disposition or a path.
    if (not isinstance(name, str) or not 1 <= len(name) <= 255 or not name.isprintable()
            or name.startswith((".", "-")) or name.endswith((" ", ".")) or any(c in name for c in '<>:"/\\|?*%#')):
        return "attachment"
    return name


def fetch(file: dict, remaining: int) -> tuple[bytes, str, str]:
    """Download once. The MIME type and display name are hints, not trusted paths or format checks."""
    deadline = monotonic() + _TIMEOUT
    host, target = _target(file)
    if type(remaining) is not int or remaining <= 0:
        raise _too_large()
    try:
        data, received = _download(host, target, min(remaining, _MAX_BYTES), deadline)
        _left(deadline)
        return data, _mime(file.get("mime_type"), received), _display_name(file.get("file_name"))
    except LaneError as exc:
        failure = LaneError(exc.code, exc.message)
    except TimeoutError:
        failure = LaneError("timeout", "첨부 파일 다운로드 시간이 초과됐습니다.")
    except Exception:
        failure = LaneError("file_download", "첨부 파일을 다운로드할 수 없습니다. 다시 첨부하세요.")
    # Do not retain a network or parser exception (possibly including secrets) as context.
    raise failure
