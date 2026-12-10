"""Tests for LLM provider selection (scripts/summarize.py)."""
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
    for k in ("LLM_PROVIDER", "LOCAL_API_KEY", "LOCAL_BASE_URL", "LOCAL_MODEL", "ANTHROPIC_API_KEY", "LOCAL_THINKING_BUDGET"):
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def local_server(env, reachable=True):
    env.setenv("LLM_PROVIDER", "local")
    env.setenv("LOCAL_BASE_URL", "http://localhost:1234")
    probes = []

    def fake_get(url, timeout):
        probes.append(url)
        if not reachable:
            raise httpx.ConnectError("refused")

    env.setattr(summarize.httpx, "get", fake_get)
    return probes


# --- anthropic (default) ----------------------------------------------------


def test_default_provider_is_anthropic(env):
    env.setenv("ANTHROPIC_API_KEY", "sk-test")
    client = summarize.load_anthropic_client()

    summarize.call_anthropic(client, "p", model="claude-haiku-4-5")

    assert client.kwargs == {"api_key": "sk-test"}
    assert client.sent_models == ["claude-haiku-4-5"]


def test_anthropic_ignores_local_settings(env):
    """A deploy that happens to carry LOCAL_* vars still uses the Claude API
    and never probes a local server unless LLM_PROVIDER=local."""
    env.setenv("ANTHROPIC_API_KEY", "sk-test")
    env.setenv("LOCAL_BASE_URL", "http://localhost:1234")
    env.setenv("LOCAL_MODEL", "google/gemma-4-26b-a4b-qat")
    env.setattr(summarize.httpx, "get", lambda *a, **k: pytest.fail("must not probe local server"))
    client = summarize.load_anthropic_client()

    summarize.call_anthropic(client, "p", model="claude-haiku-4-5")

    assert "base_url" not in client.kwargs
    assert client.sent_models == ["claude-haiku-4-5"]


def test_anthropic_without_key_raises(env):
    with pytest.raises(summarize.LLMUnavailable, match="ANTHROPIC_API_KEY"):
        summarize.load_anthropic_client()


def test_unknown_provider_raises(env):
    env.setenv("LLM_PROVIDER", "openai")
    with pytest.raises(summarize.LLMUnavailable, match="LLM_PROVIDER"):
        summarize.load_anthropic_client()


def test_provider_name_is_case_insensitive(env):
    local_server(env)
    env.setenv("LLM_PROVIDER", " Local ")
    assert summarize.load_anthropic_client().kwargs["base_url"] == "http://localhost:1234"


# --- local ------------------------------------------------------------------


def test_local_client_sends_local_model(env):
    local_server(env)
    env.setenv("LOCAL_MODEL", "google/gemma-4-26b-a4b-qat")
    client = summarize.load_anthropic_client()

    summarize.call_anthropic(client, "p", model="claude-haiku-4-5")

    assert client.kwargs["base_url"] == "http://localhost:1234"
    assert client.sent_models == ["google/gemma-4-26b-a4b-qat"]


def test_local_without_local_model_keeps_requested_name(env):
    local_server(env)
    client = summarize.load_anthropic_client()

    summarize.call_anthropic(client, "p", model="claude-haiku-4-5")

    assert client.sent_models == ["claude-haiku-4-5"]


def test_local_does_not_need_anthropic_key(env):
    local_server(env)
    client = summarize.load_anthropic_client()
    assert client.kwargs["api_key"] == "local"  # placeholder; SDK requires a value


def test_unreachable_local_server_raises_instead_of_using_paid_api(env):
    env.setenv("ANTHROPIC_API_KEY", "sk-test")  # available, but must not be used
    local_server(env, reachable=False)

    with pytest.raises(summarize.LLMUnavailable, match="not reachable"):
        summarize.load_anthropic_client()


def test_local_without_base_url_raises(env):
    env.setenv("LLM_PROVIDER", "local")
    with pytest.raises(summarize.LLMUnavailable, match="LOCAL_BASE_URL"):
        summarize.load_anthropic_client()


# --- LOCAL_THINKING_BUDGET ------------------------------------------------------------


class KwargsClient(FakeClient):
    def _create(self, model, **kwargs):
        self.sent_models.append(model)
        self.last = kwargs
        return "ok"


def test_local_thinking_budget_is_sent_and_capped(env):
    local_server(env)
    env.setenv("LOCAL_THINKING_BUDGET", "1024")
    env.setattr(summarize.anthropic, "Anthropic", KwargsClient)
    client = summarize.load_anthropic_client()
    summarize.call_anthropic(client, "p", max_tokens=8000)
    assert client.last["thinking"] == {"type": "enabled", "budget_tokens": 1024}
    summarize.call_anthropic(client, "p", max_tokens=1000)
    assert client.last["thinking"]["budget_tokens"] == 500  # stays below max_tokens


@pytest.mark.parametrize("value", ["", "0", "-5", "lots"])
def test_no_thinking_without_a_valid_budget(env, value):
    local_server(env)
    env.setenv("LOCAL_THINKING_BUDGET", value)
    env.setattr(summarize.anthropic, "Anthropic", KwargsClient)
    client = summarize.load_anthropic_client()
    summarize.call_anthropic(client, "p", max_tokens=2048)
    assert "thinking" not in client.last


def test_thinking_budget_never_sent_to_claude_api(env):
    env.setenv("ANTHROPIC_API_KEY", "sk-test")
    env.setenv("LOCAL_THINKING_BUDGET", "1024")
    env.setattr(summarize.anthropic, "Anthropic", KwargsClient)
    client = summarize.load_anthropic_client()
    summarize.call_anthropic(client, "p", max_tokens=2048)
    assert "thinking" not in client.last
