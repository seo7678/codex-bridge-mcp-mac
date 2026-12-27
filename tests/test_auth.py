"""Offline tests. The key lookup is mocked, the JWT signatures are real."""

import os
import time
import unittest
from unittest.mock import patch

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.responses import JSONResponse

from bridge_mcp.auth import METADATA, protect


PUBLIC = {
    "BRIDGE_PUBLIC_URL": "https://mcp.example.com/mcp",
    "BRIDGE_OAUTH_ISSUER": "https://id.example.com/",
    "BRIDGE_OAUTH_JWKS_URL": "https://id.example.com/keys",
    "BRIDGE_OAUTH_SUBJECT": "owner",
    "BRIDGE_OAUTH_CLIENT_ID": "chatgpt",
}


async def endpoint(scope, receive, send):
    await JSONResponse({"reached": True})(scope, receive, send)


class AuthTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        self.lookup = self.enterContext(patch.object(jwt.PyJWKClient, "get_signing_key"))
        # A real RSA JWK with no alg defaults to RS256 in PyJWT.
        self.jwk = jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key(), as_dict=True)
        self.lookup.return_value = jwt.PyJWK(self.jwk)

    def token(self, typ="at+jwt", **override):
        claims = dict(iss=PUBLIC["BRIDGE_OAUTH_ISSUER"], aud=PUBLIC["BRIDGE_PUBLIC_URL"],
                      sub="owner", client_id="chatgpt", iat=1600000000, exp=4102444800,
                      scope="other bridge:use")
        return "Bearer " + jwt.encode({**claims, **override}, self.key, algorithm="RS256",
                                      headers={"kid": "one", "typ": typ})

    async def request(self, path="/mcp", headers=None, local=False, peer="127.0.0.1"):
        with patch.dict(os.environ, {} if local else PUBLIC, clear=True):
            app = protect(endpoint)
        url = "http://localhost:8765" if local else "https://mcp.example.com"
        transport = httpx.ASGITransport(app=app, client=(peer, 1234))
        async with httpx.AsyncClient(base_url=url, transport=transport) as client:
            return await client.request("POST" if path == "/mcp" else "GET", path,
                                        headers=headers)

    async def test_local_boundary(self):
        self.assertEqual((await self.request(local=True)).status_code, 200)
        for host in ("[::1]:8765", "localhost:1", "127.0.0.1:65535"):
            self.assertEqual((await self.request(headers={"Host": host}, local=True)).status_code, 200)
        for host in ("localhost:0", "localhost:99999", "[::1]:65536", "localhost:"):
            self.assertEqual((await self.request(headers={"Host": host}, local=True)).status_code, 403)
        for headers in ({"Host": "other"}, {"Origin": "http://localhost:8765"},
                        {"Forwarded": "for=other"}, {"X-Forwarded-For": "other"},
                        {"Sec-Fetch-Mode": "navigate"}):
            self.assertEqual((await self.request(headers=headers, local=True)).status_code, 403)
        self.assertEqual((await self.request(local=True, peer="192.0.2.2")).status_code, 403)

    def test_startup(self):
        for bad in ({"BRIDGE_PUBLIC_URL": ""}, {**PUBLIC, "BRIDGE_OAUTH_ISSUER": "http://id"},
                    {**PUBLIC, "BRIDGE_OAUTH_JWKS_URL": "http://id"},
                    {**PUBLIC, "BRIDGE_PUBLIC_URL": "https://mcp.example.com/"}):
            with patch.dict(os.environ, bad, clear=True), self.assertRaises(ValueError):
                protect(endpoint)

    def test_dns_labels(self):
        for host in ("-", "-id.example", "id-.example", ".id", "id.", "id..example",
                     "a" * 64 + ".example", ".".join(["a" * 63] * 4)):
            with self.subTest(host=host), patch.dict(os.environ, {
                **PUBLIC, "BRIDGE_OAUTH_ISSUER": f"https://{host}"
            }, clear=True), self.assertRaises(ValueError):
                protect(endpoint)

    def test_jwks_uses_shared_context(self):
        with patch.dict(os.environ, PUBLIC, clear=True), patch("bridge_mcp.auth.tls.context") as tls, \
                patch.object(jwt, "PyJWKClient") as client:
            protect(endpoint)
            client.assert_called_once_with(PUBLIC["BRIDGE_OAUTH_JWKS_URL"], timeout=5,
                                           ssl_context=tls.return_value)

    async def test_clock_skew_and_signing_key_algorithm(self):
        now = int(time.time())
        for seconds, expected in ((30, 200), (120, 401)):
            response = await self.request(headers={"Authorization": self.token(iat=now + seconds)})
            self.assertEqual(response.status_code, expected)
        self.lookup.return_value = jwt.PyJWK({**self.jwk, "alg": "RS512"})
        response = await self.request(headers={"Authorization": self.token()})
        self.assertEqual(response.status_code, 401)

    async def test_discovery(self):
        response = await self.request()
        self.assertEqual(response.status_code, 401)
        self.assertIn("https://mcp.example.com" + METADATA + "/mcp",
                      response.headers["www-authenticate"])
        for path in (METADATA, METADATA + "/mcp"):
            metadata = (await self.request(path)).json()
            self.assertEqual(metadata["resource"], PUBLIC["BRIDGE_PUBLIC_URL"])
            self.assertEqual(metadata["authorization_servers"], [PUBLIC["BRIDGE_OAUTH_ISSUER"]])
            self.assertEqual(metadata["scopes_supported"], ["bridge:use"])
        self.lookup.assert_not_called()

    async def test_public_boundary(self):
        auth = {"Authorization": self.token()}
        response = await self.request(headers={**auth, "Origin": "https://chatgpt.com"})
        self.assertTrue(response.json()["reached"])
        for other in ({"Host": "localhost"}, {"Origin": "https://untrusted.example.com"}):
            self.assertEqual((await self.request(headers={**auth, **other})).status_code, 403)
        self.assertEqual((await self.request(headers=list(auth.items()) * 2)).status_code, 401)

    async def test_token_checks(self):
        for changes in ({"sub": "someone"}, {"client_id": "other"}, {"typ": "JWT"},
                        {"iss": "https://id.example.com"}, {"aud": "other"}, {"exp": 1}):
            with self.subTest(changes=changes):
                response = await self.request(headers={"Authorization": self.token(**changes)})
                self.assertEqual(response.status_code, 401)
        response = await self.request(headers={"Authorization": self.token(scope="bridge:useX")})
        self.assertEqual(response.status_code, 403)
        self.assertIn("insufficient_scope", response.headers["www-authenticate"])
        token = self.token()
        prefix, signature = token.rsplit(".", 1)
        damaged = prefix + "." + ("a" if signature[0] != "a" else "b") + signature[1:]
        self.assertEqual((await self.request(headers={"Authorization": damaged})).status_code, 401)
        self.lookup.side_effect = jwt.PyJWKClientConnectionError("offline")
        self.assertEqual((await self.request(headers={"Authorization": token})).status_code, 503)
