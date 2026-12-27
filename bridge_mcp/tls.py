"""Verified TLS contexts shared by the parent and isolated provider workers."""
import os
from pathlib import Path
import ssl
import sys

from .errors import LaneError


def _check_path(value: str, *, directory: bool = False) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError
    path = Path(value)
    if not (path.is_dir() if directory else path.is_file()) or not os.access(path, os.R_OK):
        raise ValueError
    return value


def context() -> ssl.SSLContext:
    try:
        options = {}
        if "SSL_CERT_FILE" in os.environ:
            options["cafile"] = _check_path(os.environ["SSL_CERT_FILE"])
        if "SSL_CERT_DIR" in os.environ:
            options["capath"] = _check_path(os.environ["SSL_CERT_DIR"], directory=True)
        if not options and sys.platform == "darwin":
            import certifi

            options["cafile"] = _check_path(certifi.where())
        ctx = ssl.create_default_context(**options)
        if hasattr(ctx, "set_alpn_protocols"):
            ctx.set_alpn_protocols(["http/1.1"])
        return ctx
    except (ImportError, AttributeError, OSError, TypeError, ValueError):
        raise LaneError("tls_error", "TLS 인증서 경로(SSL_CERT_FILE/SSL_CERT_DIR)를 확인하세요.") from None
