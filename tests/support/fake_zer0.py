"""A local fake Zer0 issuer (contract "Testing without Zer0"): RSA keys generated in the test, OIDC discovery + JWKS +
token endpoint served through ``httpx.MockTransport`` (installed as ``sales0.integrations.zer0.HTTP_FACTORY``), token
minting, and an ``authorize`` step that plays Zer0's consent screen and returns the callback URL.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from functools import lru_cache
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from sales0.integrations import zer0

ISSUER = "https://zer0.test"
TENANT = "smalltech"
CLIENT_ID = "sales0"
CLIENT_SECRET = "zer0-client-secret-for-tests"


@lru_cache(maxsize=4)
def rsa_key(n: int) -> rsa.RSAPrivateKey:
    """Generated once per worker per slot (2048-bit generation is the slow part)."""
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _int(value: int) -> str:
    return b64url(value.to_bytes((value.bit_length() + 7) // 8, "big"))


def jwk(kid: str, key: rsa.RSAPrivateKey) -> dict[str, str]:
    numbers = key.public_key().public_numbers()
    return {"kty": "RSA", "kid": kid, "use": "sig", "alg": "RS256", "n": _int(numbers.n), "e": _int(numbers.e)}


def sign_jwt(claims: dict[str, Any], key: rsa.RSAPrivateKey, *, kid: str | None, alg: str = "RS256") -> str:
    header: dict[str, Any] = {"alg": alg, "typ": "JWT"}
    if kid is not None:
        header["kid"] = kid
    signing_input = f"{b64url(json.dumps(header).encode())}.{b64url(json.dumps(claims).encode())}"
    signature = key.sign(signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{b64url(signature)}"


class FakeZer0:
    def __init__(self, issuer: str = ISSUER) -> None:
        self.issuer = issuer
        self.kid = "k1"
        self.signing_key = rsa_key(1)
        self.published: dict[str, rsa.RSAPrivateKey] = {"k1": self.signing_key}
        self.discovery_fetches = 0
        self.jwks_fetches = 0
        self.token_requests: list[dict[str, Any]] = []
        self.codes: dict[str, dict[str, Any]] = {}
        self.token_status: int | None = None  # force a failing token endpoint
        self.id_token_overrides: dict[str, Any] = {}

    # ------------------------------------------------------------------ keys
    def rotate(self, kid: str = "k2") -> None:
        """Zer0 starts signing with a NEW key and publishes it (the old one stays published)."""
        self.kid = kid
        self.signing_key = rsa_key(2)
        self.published[kid] = self.signing_key

    # ------------------------------------------------------------------ minting
    def claims(self, **overrides: Any) -> dict[str, Any]:
        now = int(time.time())
        base = {
            "iss": self.issuer, "aud": "sales0", "sub": "u_8f3a01", "email": "priya@smalltech.in", "name": "Priya Rao",
            "tenant": TENANT, "roles": ["viewer"], "typ": "zer0-identity", "iat": now, "exp": now + 300,
            "jti": secrets.token_hex(8),
        }
        base.update(overrides)
        return {k: v for k, v in base.items() if v is not None}

    def mint(self, *, key: rsa.RSAPrivateKey | None = None, kid: str | None = "", alg: str = "RS256", **overrides: Any) -> str:
        return sign_jwt(self.claims(**overrides), key or self.signing_key, kid=self.kid if kid == "" else kid, alg=alg)

    # ------------------------------------------------------------------ HTTP
    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path == "/.well-known/openid-configuration":
            self.discovery_fetches += 1
            return httpx.Response(200, json={
                "issuer": self.issuer,
                "authorization_endpoint": f"{self.issuer}/authorize",
                "token_endpoint": f"{self.issuer}/token",
                "jwks_uri": f"{self.issuer}/.well-known/jwks.json",
                "code_challenge_methods_supported": ["S256"],
            })
        if request.method == "GET" and path == "/.well-known/jwks.json":
            self.jwks_fetches += 1
            return httpx.Response(200, json={"keys": [jwk(kid, key) for kid, key in self.published.items()]})
        if request.method == "POST" and path == "/token":
            return self._token(request)
        return httpx.Response(404, json={"error": "not_found"})

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        auth = request.headers.get("authorization", "")
        self.token_requests.append({"form": form, "authorization": auth})
        if self.token_status is not None:
            return httpx.Response(self.token_status, json={"error": "server_error"})
        expected_auth = "Basic " + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
        if auth != expected_auth:
            return httpx.Response(401, json={"error": "invalid_client"})
        grant = self.codes.pop(form.get("code", ""), None)
        if form.get("grant_type") != "authorization_code" or grant is None:
            return httpx.Response(400, json={"error": "invalid_grant"})
        if form.get("redirect_uri") != grant["redirect_uri"]:
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "redirect_uri"})
        verifier = form.get("code_verifier", "")
        if b64url(hashlib.sha256(verifier.encode()).digest()) != grant["code_challenge"]:
            return httpx.Response(400, json={"error": "invalid_grant", "error_description": "PKCE"})
        now = int(time.time())
        claims = {
            "iss": self.issuer, "aud": CLIENT_ID, "sub": grant["sub"], "email": grant["email"], "email_verified": True,
            "name": grant["name"], "picture": "https://example.test/p.png", "nonce": grant["nonce"],
            "tenant": grant["tenant"], "roles": grant["roles"], "iat": now, "exp": now + 600,
        }
        claims.update(self.id_token_overrides)
        id_token = sign_jwt({k: v for k, v in claims.items() if v is not None}, self.signing_key, kid=self.kid)
        return httpx.Response(200, json={"id_token": id_token, "token_type": "Bearer", "expires_in": 600})

    def authorize(
        self, location: str, *, sub: str = "u_8f3a01", email: str = "priya@smalltech.in", name: str = "Priya Rao",
        roles: list[str] | None = None, tenant: str = TENANT,
    ) -> str:
        """Zer0's authorize step: checks the request and returns the redirect back to the agent (with a code)."""
        parts = urlsplit(location)
        assert f"{parts.scheme}://{parts.netloc}{parts.path}" == f"{self.issuer}/authorize", location
        q = {k: v[0] for k, v in parse_qs(parts.query).items()}
        assert q["response_type"] == "code" and q["client_id"] == CLIENT_ID and q["scope"] == "openid email profile"
        assert q["code_challenge_method"] == "S256" and q["state"] and q["nonce"] and q["code_challenge"]
        code = secrets.token_urlsafe(16)
        self.codes[code] = {
            "redirect_uri": q["redirect_uri"], "code_challenge": q["code_challenge"], "nonce": q["nonce"],
            "sub": sub, "email": email, "name": name, "roles": roles if roles is not None else ["editor"], "tenant": tenant,
        }
        self.last_authorize = q
        return f"{q['redirect_uri']}?{urlencode({'code': code, 'state': q['state']})}"

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(zer0, "HTTP_FACTORY", lambda: httpx.Client(transport=httpx.MockTransport(self.handler)))
        zer0.reset_clients()


ZER0_ENV = {
    "SALES0_ZER0_ISSUER": ISSUER,
    "SALES0_ZER0_CLIENT_ID": CLIENT_ID,
    "SALES0_ZER0_CLIENT_SECRET": CLIENT_SECRET,
    "SALES0_ZER0_TENANT": TENANT,
}


def set_zer0_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turn "Sign in with Google" via Zer0 (the only login) on, pointed at the fake issuer."""
    for key, value in ZER0_ENV.items():
        monkeypatch.setenv(key, value)


def sub_for(email: str) -> str:
    """A stable Zer0 user id per e-mail address (one person = one sub)."""
    return "u_" + hashlib.sha256(email.strip().lower().encode()).hexdigest()[:12]


def sign_in(client: Any, fake: FakeZer0, email: str, *, role: str = "editor", name: str | None = None,
            next_: str = "/inbox") -> Any:
    """The whole browser round trip: /auth/zer0/start -> Zer0 authorize -> /auth/zer0/callback. Returns the callback
    response (303 to ``next_`` on success; the session cookie is then on ``client``)."""
    r = client.get("/auth/zer0/start", params={"next": next_}, follow_redirects=False)
    assert r.status_code == 303, r.text
    callback = fake.authorize(r.headers["location"], sub=sub_for(email), email=email,
                              name=name or email.split("@", 1)[0].title(), roles=[role])
    return client.get(callback, follow_redirects=False)
