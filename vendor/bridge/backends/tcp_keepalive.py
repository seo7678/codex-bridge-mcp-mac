"""TCP keepalive for the long-lived upstream model clients.

Upstream reads have no timeout (``read=None``): a model may stay silent for
minutes and each leg relays its own pings. But a connection whose peer went
away while this PC slept keeps reading ESTABLISHED forever - a receive-only
socket sends nothing, so the kernel never learns the peer is gone. On the Mac
(2026-11-22, idle sleep 14:19-17:16) twelve Claude streams whose clients had
long disconnected held a retiring proxy for its whole six-hour budget, and
self_update refused every handoff behind it (``restart_waiting``). The proxy
only notices a closed client on its next write, which never came.

Keepalive probes make the kernel drop a dead peer after about two minutes of
silence; a live but quiet stream answers the probes and is never cut.

``Client`` is ``httpx.Client`` with the probes on every pooled connection,
direct or through an environment proxy. httpx has no client-level socket
option, so the two transport factories are overridden; the test opens a real
connection and reads the options back, so an httpx change cannot drop them
silently.
"""
import os
import socket
import ssl
from pathlib import Path

import certifi
import httpx

IDLE_S = 60       # silence before the first probe
INTERVAL_S = 15   # between unanswered probes
COUNT = 4         # unanswered probes before the connection is reset


def _candidates():
    yield socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1
    # macOS names the idle time TCP_KEEPALIVE; Linux and Windows TCP_KEEPIDLE.
    idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)
    if idle is not None:
        yield socket.IPPROTO_TCP, idle, IDLE_S
    for name, value in (("TCP_KEEPINTVL", INTERVAL_S), ("TCP_KEEPCNT", COUNT)):
        option = getattr(socket, name, None)
        if option is not None:
            yield socket.IPPROTO_TCP, option, value


def _supported():
    """The options this OS accepts. httpcore applies them at connect time and a
    refused one would fail every upstream connection, so each is tried once on
    a throwaway socket (an older Windows refuses TCP_KEEPCNT)."""
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        return []
    kept = []
    with probe:
        for option in _candidates():
            try:
                probe.setsockopt(*option)
            except OSError:
                continue
            kept.append(option)
    return kept


SOCKET_OPTIONS = _supported()


def startup_verify(*, trust_env=True):
    """Load httpx's default CA bundle in one read on Windows.

    OpenSSL's line-by-line cafile reads can take longer than a handoff.
    Keep environment overrides and non-standard bundles on httpx's own path.
    Like codex_transport, create a fresh context per client, never a shared one.
    """
    if os.name != 'nt' or (trust_env and (os.getenv('SSL_CERT_FILE') or os.getenv('SSL_CERT_DIR'))):
        return True
    try:
        pem = Path(certifi.where()).read_text(encoding='ascii')
        count = pem.count('-----BEGIN CERTIFICATE-----')
        if not count or count != pem.count('-----BEGIN ') or count != pem.count('-----END CERTIFICATE-----'):
            return True
        return ssl.create_default_context(cadata=pem)
    except (OSError, ValueError):
        return True


class Client(httpx.Client):
    def __init__(self, **kwargs):
        if 'verify' not in kwargs and kwargs.get('transport') is None:
            kwargs['verify'] = startup_verify(trust_env=kwargs.get('trust_env', True))
        super().__init__(**kwargs)

    def _init_transport(self, transport=None, **kwargs):
        if transport is not None:
            return transport
        return httpx.HTTPTransport(socket_options=SOCKET_OPTIONS, **kwargs)

    def _init_proxy_transport(self, proxy, **kwargs):
        return httpx.HTTPTransport(proxy=proxy, socket_options=SOCKET_OPTIONS, **kwargs)
