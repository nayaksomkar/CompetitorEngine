"""Unit tests for task routing and provider fallback in the model graph."""
from types import SimpleNamespace

import pytest

from app.services.langgraph_client import LangGraphClient, LLMError


class FakeModel:
    def __init__(self, answer="ok", error=None):
        self.answer = answer
        self.error = error
        self.messages = []

    async def ainvoke(self, messages):
        self.messages.append(messages)
        if self.error:
            raise self.error
        return SimpleNamespace(content=self.answer)


class QueuedModel:
    def __init__(self, answers):
        self.answers = list(answers)
        self.messages = []

    async def ainvoke(self, messages):
        self.messages.append(messages)
        return SimpleNamespace(content=self.answers.pop(0))


def make_client(primary, fallback=None):
    client = object.__new__(LangGraphClient)
    client.timeout = 1
    client.provider_order = ["primary", "fallback"] if fallback else ["primary"]
    client.models = {"primary": primary}
    client.model_names = {"primary": "test-primary"}
    if fallback:
        client.models["fallback"] = fallback
        client.model_names["fallback"] = "test-fallback"
    client.graph = client._build_graph()
    return client


@pytest.mark.asyncio
async def test_task_graph_routes_prompt_to_model_node():
    model = FakeModel("Here is the answer.")
    client = make_client(model)
    result = await client.chat({
        "task": "answer_question",
        "message": "Tell me about Scentra",
    })
    assert result["answer"] == "Here is the answer."
    assert result["provider"] == "primary"
    assert "Tell me about Scentra" in model.messages[0][1][1]


@pytest.mark.asyncio
async def test_graph_falls_back_to_next_configured_provider():
    primary = FakeModel(error=RuntimeError("provider unavailable"))
    fallback = FakeModel("Recovered response")
    client = make_client(primary, fallback)
    result = await client.chat({"task": "answer_question", "message": "Question"})
    assert result["provider"] == "fallback"
    assert result["answer"] == "Recovered response"
    assert len(primary.messages) == 1
    assert len(fallback.messages) == 1


@pytest.mark.asyncio
async def test_graph_reports_failure_when_every_provider_fails():
    client = make_client(FakeModel(error=RuntimeError("unavailable")))
    with pytest.raises(LLMError, match="All configured model providers failed"):
        await client.chat({"task": "answer_question", "message": "Question"})


def test_full_analysis_adapter_accepts_json_and_rejects_unstructured_text():
    from app.services.langgraph_client import _adapt_response

    parsed = _adapt_response(
        {"answer": '{"executive_summary":"Evidence-backed","competitors":[]}'},
        task="full_analysis",
    )
    assert parsed["executive_summary"] == "Evidence-backed"
    assert parsed["_evidence_required"] is True

    rejected = _adapt_response(
        {"answer": "A prose response without structured fields"},
        task="full_analysis",
    )
    assert rejected["_structured_output_error"] is True
    assert "answer" not in rejected


def test_full_analysis_adapter_rejects_wrong_field_types():
    from app.services.langgraph_client import _adapt_response

    repaired = _adapt_response(
        {"answer": '{"competitors":"Forest Essentials"}'},
        task="full_analysis",
    )
    assert repaired["competitors"][0]["name"] == "Forest Essentials"
    assert repaired["_evidence_required"] is True


@pytest.mark.asyncio
async def test_full_analysis_uses_typed_evidence_fallback_after_repair_failure():
    primary = QueuedModel(["The market grew by 20%.", "still prose"])
    client = make_client(primary)

    result = await client.chat({"task": "full_analysis", "context": {}})

    assert result["_structured_fallback"] is True
    assert result["_fallback_reason"].startswith("providers could not repair")
    assert result["competitors"] == []
    assert result["_evidence_required"] is True


@pytest.mark.asyncio
async def test_full_analysis_without_providers_returns_typed_fallback():
    client = object.__new__(LangGraphClient)
    client.models = {}

    result = await client.chat({"task": "full_analysis"})

    assert result["_structured_fallback"] is True
    assert result["_fallback_reason"] == "no model providers are configured"


@pytest.mark.asyncio
async def test_malformed_analysis_falls_back_and_repairs_to_typed_json():
    primary = QueuedModel([
        "Forest Essentials is a premium brand with annual sales of ₹500 crore.",
        '{"business_summary":"Supported summary","competitors":[]}',
    ])
    fallback = QueuedModel(["A prose answer that is not JSON."])
    client = make_client(primary, fallback)

    result = await client.chat({
        "task": "full_analysis",
        "context": {"business": {"business_name": "Forest Essentials"}},
    })

    assert result["business_summary"] == "Supported summary"
    assert result["competitors"] == []
    assert result["_evidence_required"] is True
    assert len(primary.messages) == 2
    assert len(fallback.messages) == 1
    assert "Draft response to convert" in primary.messages[1][1][1]
