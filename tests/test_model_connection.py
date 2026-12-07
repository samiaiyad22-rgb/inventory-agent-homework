from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage

from inventory_agent import graph


def test_openai_client_uses_clean_config_and_closes_after_failed_preflight(monkeypatch):
    transport = graph.httpx.Client()
    model_kwargs = {}
    original_client_factory = graph.httpx.Client

    def make_transport(**kwargs):
        assert kwargs == {"trust_env": False, "timeout": graph.MODEL_TIMEOUT_SECONDS}
        return transport

    def make_model(**kwargs):
        model_kwargs.update(kwargs)
        return SimpleNamespace(
            bind_tools=lambda *args, **kwargs: SimpleNamespace(invoke=lambda _: AIMessage(content="no tool call")),
            root_client=SimpleNamespace(close=transport.close),
        )

    monkeypatch.setattr(graph.httpx, "Client", make_transport)
    monkeypatch.setattr(graph, "ChatOpenAI", make_model)
    with pytest.raises(RuntimeError, match="did not produce a valid"):
        graph.initialize_model(" model-id \n", "\t fake-test-value ")
    assert transport.is_closed
    assert model_kwargs["model"] == "model-id"
    assert model_kwargs["api_key"] == "fake-test-value"
    assert model_kwargs["base_url"] == "https://api.openai.com/v1"
    assert model_kwargs["http_client"] is transport
    assert model_kwargs["max_retries"] == graph.MODEL_RETRIES

    transport = original_client_factory()

    def fail_constructor(**_):
        raise ValueError("provider details")

    monkeypatch.setattr(graph, "ChatOpenAI", fail_constructor)
    with pytest.raises(RuntimeError, match="Could not initialize"):
        graph.initialize_model("model-id", "fake-test-value")
    assert transport.is_closed
