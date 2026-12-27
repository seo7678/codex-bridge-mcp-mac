"""ASGI boundary for loopback smoke tests and single-owner OAuth access."""

import os
import re
from urllib.parse import urlsplit

import jwt
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import tls


SCOPE = "bridge:use"
METADATA = "/.well-known/oauth-protected-resource"
_ENV = ("BRIDGE_PUBLIC_URL", "BRIDGE_OAUTH_ISSUER", "BRIDGE_OAUTH_JWKS_URL",
        "BRIDGE_OAUTH_SUBJECT", "BRIDGE_OAUTH_CLIENT_ID")
_LOCAL = re.compile(r"(?:localhost|127\.0\.0\.1|\[::1\])(?::([0-9]{1,5}))?")
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


def _https(value: str) -> str:
    url = urlsplit(value)
    if (url.scheme != "https" or len(url.netloc) > 253
            or not all(_LABEL.fullmatch(label) for label in url.netloc.split("."))
            or not value.startswith("https://") or not value.isascii()
            or any(c in value for c in '?#"\\') or not value.isprintable()
            or " " in value):
        raise ValueError("Expected an HTTPS URL with lowercase DNS host and no query or port")
    return url.netloc


class _OAuth:
    def __init__(self):
        values = [os.environ.get(key, "") for key in _ENV]
        for name, value in zip(_ENV, values):
            if not value.strip() or value != value.strip():
                raise ValueError(f"Missing or invalid {name}")
        self.resource, self.issuer, jwks, self.subject, self.client = values
        self.host = _https(self.resource)
        if self.resource != f"https://{self.host}/mcp":
            raise ValueError("BRIDGE_PUBLIC_URL must be https://host/mcp")
        _https(self.issuer)
        _https(jwks)
        self.keys = jwt.PyJWKClient(jwks, timeout=5, ssl_context=tls.context())
        self.challenge = (
            f'Bearer resource_metadata="https://{self.host}{METADATA}/mcp", '
            f'scope="{SCOPE}"'
        )

    def verify(self, token: str) -> bool:
        header = jwt.get_unverified_header(token)
        kid = header.get("kid")
        if (not isinstance(kid, str) or not kid or header.get("alg") != "RS256"
                or header.get("typ") not in ("at+jwt", "application/at+jwt")):
            raise jwt.InvalidTokenError()
        key = self.keys.get_signing_key(kid)
        if getattr(key, "algorithm_name", None) != "RS256":
            raise jwt.InvalidTokenError()
        claims = jwt.decode(
            token, key, algorithms=["RS256"], issuer=self.issuer,
            audience=self.resource, subject=self.subject, leeway=60,
            options={"require": ["exp", "iat", "sub", "client_id"]},
        )
        if claims["client_id"] != self.client:
            raise jwt.InvalidTokenError()
        scopes = claims.get("scope")
        return isinstance(scopes, str) and SCOPE in scopes.split(" ")

    async def check(self, scope: Scope, headers: Headers):
        if scope["path"] in (METADATA, METADATA + "/mcp"):
            if scope["method"] != "GET":
                return JSONResponse({}, 405, headers={"Allow": "GET"})
            return JSONResponse({
                "resource": self.resource,
                "authorization_servers": [self.issuer],
                "scopes_supported": [SCOPE],
                "bearer_methods_supported": ["header"],
            })
        auth = headers.getlist("authorization")
        challenge = self.challenge
        if auth:
            challenge += ', error="invalid_token"'
            match = re.fullmatch(r"Bearer +([\w.-]{1,16384})", auth[0], re.ASCII | re.I)
            if len(auth) == 1 and match:
                try:
                    if await run_in_threadpool(self.verify, match[1]):
                        return None
                    return JSONResponse({}, 403, headers={
                        "WWW-Authenticate": self.challenge + ', error="insufficient_scope"'
                    })
                except jwt.PyJWKClientConnectionError:
                    return JSONResponse({"error": "temporarily_unavailable"}, 503)
                except (jwt.PyJWTError, ValueError, TypeError, OverflowError, RecursionError):
                    pass
        return JSONResponse({}, 401, headers={"WWW-Authenticate": challenge})


def protect(app: ASGIApp) -> ASGIApp:
    # Even an explicitly empty or partial configuration must fail closed.
    oauth = _OAuth() if any(key in os.environ for key in _ENV) else None

    async def wrapped(scope: Scope, receive: Receive, send: Send):
        if scope["type"] == "lifespan":
            return await app(scope, receive, send)
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 1008})
        if scope["type"] != "http":
            raise RuntimeError("Unsupported transport")
        headers = Headers(scope=scope)
        host = headers.get("host", "").lower()
        peer = scope.get("client")
        origins = headers.getlist("origin")
        allowed = peer and peer[0] in ("127.0.0.1", "::1") and len(headers.getlist("host")) == 1
        if oauth:
            allowed = (allowed and host == oauth.host
                       and origins in ([], ["https://chatgpt.com"], [f"https://{host}"]))
        else:
            local = _LOCAL.fullmatch(host)
            allowed = (allowed and local and (local[1] is None or 1 <= int(local[1]) <= 65535)
                       and not origins
                       and not any(h.startswith(("forwarded", "x-forwarded-", "sec-fetch-"))
                                   for h in headers))
        if not allowed:
            return await JSONResponse({}, 403)(scope, receive, send)
        if oauth:
            response = await oauth.check(scope, headers)
            if response is not None:
                return await response(scope, receive, send)
        return await app(scope, receive, send)

    return wrapped
