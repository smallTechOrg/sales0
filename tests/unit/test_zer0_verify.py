"""Zer0 token verification against a local fake issuer (RSA key generated in the test, discovery + JWKS over a mock
transport): signature, iss, aud, exp/iat skew, typ, tenant, kid refetch, JWKS cache."""

from __future__ import annotations

import time

import httpx
import pytest

from sales0.integrations import zer0
from tests.support.fake_zer0 import ISSUER, TENANT, FakeZer0, rsa_key, sign_jwt


@pytest.fixture
def fake() -> FakeZer0:
    return FakeZer0()


def client(fake: FakeZer0, now=None) -> zer0.Zer0Client:  # noqa: ANN001
    return zer0.Zer0Client(ISSUER, http_factory=lambda: httpx.Client(transport=httpx.MockTransport(fake.handler)), now=now)


def verify(c: zer0.Zer0Client, token: str, **kw) -> zer0.Identity:  # noqa: ANN003
    kw.setdefault("audience", "sales0")
    kw.setdefault("tenant", TENANT)
    kw.setdefault("typ", zer0.IDENTITY_TYP)
    return c.verify(token, **kw)


def reason(c: zer0.Zer0Client, token: str, **kw) -> str:  # noqa: ANN003
    with pytest.raises(zer0.Zer0Error) as exc:
        verify(c, token, **kw)
    return exc.value.reason


def test_valid_token(fake: FakeZer0) -> None:
    c = client(fake)
    ident = verify(c, fake.mint(roles=["editor"], slack_user_id="U1"))
    assert (ident.sub, ident.email, ident.tenant, ident.role, ident.slack_user_id) == ("u_8f3a01", "priya@smalltech.in", TENANT, "editor", "U1")
    assert ident.at_least("viewer") and ident.at_least("editor") and not ident.at_least("admin")
    assert fake.discovery_fetches == 1 and fake.jwks_fetches == 1
    verify(c, fake.mint())
    assert fake.jwks_fetches == 1  # cached


def test_issuer_with_trailing_slash_matches(fake: FakeZer0) -> None:
    assert verify(client(fake), fake.mint(iss=ISSUER + "/")).sub == "u_8f3a01"


def test_wrong_aud_iss_tenant_typ(fake: FakeZer0) -> None:
    c = client(fake)
    assert reason(c, fake.mint(aud="tools0")) == "audience"
    assert reason(c, fake.mint(aud=["tools0", "cloud0"])) == "audience"
    assert verify(c, fake.mint(aud=["tools0", "sales0"])).sub  # a list containing us is fine
    assert reason(c, fake.mint(iss="https://evil.test")) == "issuer"
    assert reason(c, fake.mint(tenant="othercorp")) == "tenant"
    assert reason(c, fake.mint(tenant=None)) == "tenant"
    assert reason(c, fake.mint(typ="id_token")) == "typ"
    assert reason(c, fake.mint(typ=None)) == "typ"


def test_expired_and_skew(fake: FakeZer0) -> None:
    c = client(fake)
    now = int(time.time())
    assert reason(c, fake.mint(iat=now - 400, exp=now - 100)) == "expired"
    assert verify(c, fake.mint(iat=now - 330, exp=now - 30)).sub  # within the 60 s skew
    assert reason(c, fake.mint(iat=now + 120, exp=now + 300)) == "not_yet_valid"
    assert verify(c, fake.mint(iat=now + 30, exp=now + 300)).sub
    assert reason(c, fake.mint(iat=now, exp=now + 3600)) == "lifetime"  # exp - iat must be <= 300 s
    assert reason(c, fake.mint(exp=None)) == "claims"


def test_bad_signature_and_algorithms(fake: FakeZer0) -> None:
    c = client(fake)
    assert reason(c, fake.mint(key=rsa_key(3))) == "signature"  # right kid, another key
    good = fake.mint()
    head, body, sig = good.split(".")
    tampered = fake.mint(roles=["admin"]).split(".")[1]
    assert reason(c, f"{head}.{tampered}.{sig}") == "signature"
    assert reason(c, fake.mint(alg="HS256")) == "alg"
    assert reason(c, sign_jwt(fake.claims(), fake.signing_key, kid="k1", alg="none")) == "alg"
    assert reason(c, fake.mint(kid=None)) == "malformed"
    for junk in ("", "abc", "a.b", "a.b.c.d", "!!.??.**"):
        assert reason(c, junk) == "malformed"


def test_unknown_kid_refetches_once(fake: FakeZer0) -> None:
    c = client(fake)
    verify(c, fake.mint())
    assert fake.jwks_fetches == 1
    fake.rotate("k2")  # Zer0 rotated: the new kid is not in our cache yet
    assert verify(c, fake.mint(roles=["admin"])).role == "admin"
    assert fake.jwks_fetches == 2 and fake.kid == "k2"
    verify(c, fake.mint())
    assert fake.jwks_fetches == 2


def test_unknown_kid_never_published_is_refused_and_refetch_is_throttled(fake: FakeZer0) -> None:
    c = client(fake)
    verify(c, fake.mint())
    assert reason(c, fake.mint(kid="ghost")) == "unknown_kid"
    assert fake.jwks_fetches == 2  # one refetch
    assert reason(c, fake.mint(kid="ghost2")) == "unknown_kid"
    assert fake.jwks_fetches == 2  # not again within UNKNOWN_KID_REFETCH_S


def test_cache_expires_after_an_hour(fake: FakeZer0) -> None:
    clock = [time.time()]
    c = client(fake, now=lambda: clock[0])
    verify(c, fake.mint())
    clock[0] += zer0.CACHE_TTL_S + 1
    now = int(clock[0])
    verify(c, fake.mint(iat=now, exp=now + 300))
    assert fake.jwks_fetches == 2


def test_missing_role_and_role_order(fake: FakeZer0) -> None:
    c = client(fake)
    assert verify(c, fake.mint(roles=[])).role is None
    assert verify(c, fake.mint(roles=["owner", "unknown"])).role is None
    assert verify(c, fake.mint(roles=["viewer", "admin", "editor"])).role == "admin"
    assert zer0.has_role("editor", "viewer") and not zer0.has_role("viewer", "editor") and not zer0.has_role(None, "viewer")


def test_nonce_checked_for_id_tokens(fake: FakeZer0) -> None:
    c = client(fake)
    tok = fake.mint(typ=None, nonce="n-1", exp=int(time.time()) + 600)
    assert c.verify(tok, audience="sales0", tenant=TENANT, nonce="n-1", max_lifetime_s=600).sub
    with pytest.raises(zer0.Zer0Error) as exc:
        c.verify(tok, audience="sales0", tenant=TENANT, nonce="n-2", max_lifetime_s=600)
    assert exc.value.reason == "nonce"


def test_issuer_unreachable_is_unavailable() -> None:
    c = zer0.Zer0Client(ISSUER, http_factory=lambda: httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(503))))
    with pytest.raises(zer0.Zer0Error) as exc:
        c.verify(FakeZer0().mint(), audience="sales0", tenant=TENANT)
    assert exc.value.reason == "unavailable"


def test_error_messages_never_contain_the_token(fake: FakeZer0) -> None:
    c = client(fake)
    tok = fake.mint(aud="tools0")
    with pytest.raises(zer0.Zer0Error) as exc:
        verify(c, tok)
    assert tok not in str(exc.value) and tok.split(".")[1] not in exc.value.message
