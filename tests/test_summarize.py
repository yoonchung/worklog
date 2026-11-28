"""Tests for local-LLM model selection (scripts/summarize.py)."""
from types import SimpleNamespace

import httpx
import pytest

import summarize


class FakeClient:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.sent_models = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, model, **kwargs):
        self.sent_models.append(model)
        return "ok"


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr(summarize, "load_dotenv", lambda: None)  # ignore the real .env
    monkeypatch.setattr(summarize.anthropic, "Anthropic", FakeClient)
    for k in ("LOCAL_API_KEY", "LOCAL_BASE_URL", "LOCAL_MODEL"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    return monkeypatch


def local_server(env, reachable=True):
    env.setenv("LOCAL_BASE_URL", "http://localhost:1234")
    env.setenv("LOCAL_API_KEY", "x")

    def fake_get(url, timeout):
        if not reachable:
            raise httpx.ConnectError("refused")

    env.setattr(summarize.httpx, "get", fake_get)


def test_local_client_sends_local_model(env):
    local_server(env)
    env.setenv("LOCAL_MODEL", "google/gemma-4-26b-a4b-qat")
    client = summarize.load_anthropic_client()

    summarize.call_anthropic(client, "p", model="claude-haiku-4-5")

    assert client.kwargs["base_url"] == "http://localhost:1234"
    assert client.sent_models == ["google/gemma-4-26b-a4b-qat"]


def test_local_client_without_local_model_keeps_requested_name(env):
    local_server(env)
    client = summarize.load_anthropic_client()

    summarize.call_anthropic(client, "p", model="claude-haiku-4-5")

    assert client.sent_models == ["claude-haiku-4-5"]


def test_production_client_ignores_local_model(env):
    env.setenv("LOCAL_MODEL", "google/gemma-4-26b-a4b-qat")  # set, but no local server configured
    client = summarize.load_anthropic_client()

    summarize.call_anthropic(client, "p", model="claude-haiku-4-5")

    assert "base_url" not in client.kwargs
    assert client.sent_models == ["claude-haiku-4-5"]


def test_unreachable_local_server_falls_back_without_local_model(env):
    local_server(env, reachable=False)
    env.setenv("LOCAL_MODEL", "google/gemma-4-26b-a4b-qat")
    client = summarize.load_anthropic_client()

    summarize.call_anthropic(client, "p", model="claude-haiku-4-5")

    assert "base_url" not in client.kwargs
    assert client.sent_models == ["claude-haiku-4-5"]
