"""Gmail access borrowed from Zer0 (SMA-235): the token exchange sales0 sends and how answers map to errors."""

from __future__ import annotations

import base64
from urllib.parse import parse_qs

import httpx
import pytest

from sales0.integrations.gmail.errors import GmailAuthError, GmailTransientError
from sales0.integrations.gmail.zer0 import TYPE_MAILBOX, Zer0TokenProvider


class FakeZer0:
    def __init__(self, response: httpx.Response) -> None:
        self.response = response
        self.requests: list[httpx.Request] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        return self.response


def _provider(fake: FakeZer0, now: list[float]) -> Zer0TokenProvider:
    http = httpx.Client(transport=httpx.MockTransport(fake))
    return Zer0TokenProvider("ann@team.example", "https://zer0.example/", "sales0", "s3cret", http,
                             clock=lambda: now[0])


def test_asks_zer0_for_the_members_mailbox_and_reuses_the_token_until_near_expiry() -> None:
    fake = FakeZer0(httpx.Response(200, json={"access_token": "ya29.x", "expires_in": 300}))
    now = [1000.0]
    p = _provider(fake, now)

    assert p.access_token() == "ya29.x"
    assert p.access_token() == "ya29.x"
    assert len(fake.requests) == 1
    req = fake.requests[0]
    assert str(req.url) == "https://zer0.example/oauth2/token"
    assert req.headers["Authorization"] == "Basic " + base64.b64encode(b"sales0:s3cret").decode()
    form = {k: v[0] for k, v in parse_qs(req.content.decode()).items()}
    assert form["subject_token"] == "ann@team.example"
    assert form["subject_token_type"] == TYPE_MAILBOX
    assert form["audience"] == "google"
    assert form["scope"] == "google:gmail.modify"
    assert p.token.email == "ann@team.example"

    now[0] += 250  # within a minute of expiry: asks again
    p.access_token()
    assert len(fake.requests) == 2


def test_a_refusal_is_an_auth_error_with_zer0s_reason() -> None:
    fake = FakeZer0(httpx.Response(400, json={"error": "invalid_grant",
                                              "error_description": "Ann has no access to sales0 in smalltech."}))
    with pytest.raises(GmailAuthError, match="has no access to sales0"):
        _provider(fake, [0.0]).access_token()


@pytest.mark.parametrize("response", [
    httpx.Response(503, text="down"),
    httpx.Response(400, json={"error": "temporarily_unavailable", "error_description": "Google is busy"}),
])
def test_zer0_or_google_being_down_is_transient(response: httpx.Response) -> None:
    with pytest.raises(GmailTransientError):
        _provider(FakeZer0(response), [0.0]).access_token()
