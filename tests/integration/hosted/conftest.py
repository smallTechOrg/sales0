"""Hosted-mode fixtures: an app booted with SALES0_MODE=hosted + a data token, and a ``DataClient`` (pull-data / push-data)
that talks to it in-process (Starlette TestClient is an httpx.Client)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from sales0.config import reset_settings
from sales0.datacopy.client import DataClient
from sales0.jobs.runner import reset_runner
from sales0.web.app import create_app
from tests.support.fake_llm import FakeLLMClient, triage_answer
from tests.support.fake_zer0 import FakeZer0, set_zer0_env

TOKEN = "t" * 40
BASE = "https://testserver"  # Secure cookies (the public URL is https) are only sent back over https


@pytest.fixture
def hosted_env(monkeypatch: pytest.MonkeyPatch) -> FakeZer0:
    """Hosted-mode settings; "Sign in with Google" via Zer0 (the only login) points at the returned fake issuer."""
    fake = FakeZer0()
    fake.install(monkeypatch)
    set_zer0_env(monkeypatch)
    for key, value in {
        "SALES0_MODE": "hosted",
        "SALES0_DATA_TOKEN": TOKEN,
        "SALES0_SECRET_KEY": "s" * 32,
        "SALES0_PUBLIC_URL": "https://sales0.example.test",
        "SALES0_SAFETY_COOLDOWN_MIN": "60",
        "SALES0_SAFETY_COOLDOWN_CHECKPOINT_MIN": "15",
    }.items():
        monkeypatch.setenv(key, value)
    reset_settings()
    return fake


@pytest.fixture
def llm() -> FakeLLMClient:
    return FakeLLMClient(responder=lambda req: triage_answer())


@pytest.fixture
def hosted(db_url: str, hosted_env: FakeZer0) -> Iterator[TestClient]:
    app = create_app()
    with TestClient(app, base_url=BASE) as client:
        client.zer0 = hosted_env  # type: ignore[attr-defined] - sign in with tests.support.fake_zer0.sign_in
        yield client
    reset_runner()


@pytest.fixture
def data_client(hosted: TestClient) -> DataClient:
    return DataClient(BASE, TOKEN, http=hosted, sleep=lambda _s: None)
