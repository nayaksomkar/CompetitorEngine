"""Contract tests for the orchestrator's wire-level integration with
LLMPing.

These run a small in-process FastAPI fake, send a real request through
the production client, and assert that the payload hit the wire in the
shape the upstream expects. The point is to lock the contract: if
anyone changes the client's payload shape, these tests fail before the
container blackholes.
"""
from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from app.services.llmping_client import (
    LLMPingClient,
    LLMPingError,
    _adapt_response,
)


# ── Fake LLMPing ────────────────────────────────────────────
def _make_llmping_fake(captured: dict[str, Any]) -> FastAPI:
    app = FastAPI()

    @app.post("/chat")
    async def chat(payload: dict):
        captured["payload"] = payload
        return {
            "answer": "Scentra is a mid-range DTC fragrance brand.",
            "provider": "test",
            "model": "test-model",
        }

    return app


def _start_fake(app: FastAPI) -> tuple[httpx.ASGITransport, str]:
    """Start a fake FastAPI server in-process; return (transport, url)."""
    transport = httpx.ASGITransport(app=app)
    url = "http://fake-upstream"
    return transport, url


# ── LLMPing contract ────────────────────────────────────────
@pytest.mark.asyncio
async def test_llmping_wire_payload_has_query_and_session_id():
    captured: dict[str, Any] = {"payloads": []}
    fake = _make_llmping_fake(captured)
    transport, _ = _start_fake(fake)

    client = httpx.AsyncClient(
        transport=transport,
        base_url="http://fake-upstream",
    )
    # Use the production LLMPingClient with explicit URL and a fake
    # transport so the request never leaves the process.
    llmp = LLMPingClient(base_url="http://fake-upstream")
    llmp._client = client

    # Inside the production chat() call, _get_client() returns the
    # already-set client (and skips creating a new one).
    reply = await llmp.chat({
        "task": "answer_question",
        "session_id": "abc-123",
        "message": "Tell me about Scentra",
    })

    await client.aclose()

    assert captured["payload"] == {
        "query": "Tell me about Scentra",
        "session_id": "abc-123",
    }, f"unexpected wire payload: {captured['payload']!r}"
    assert reply["answer"] == "Scentra is a mid-range DTC fragrance brand."
    assert "business_summary" not in reply
    assert "executive_summary" not in reply


@pytest.mark.asyncio
async def test_llmping_full_analysis_builds_query_from_business():
    """When there is no user message (full_analysis task), the wire
    `query` field must still be populated from the business profile."""
    captured: dict[str, Any] = {}
    fake = _make_llmping_fake(captured)
    transport, _ = _start_fake(fake)

    client = httpx.AsyncClient(
        transport=transport, base_url="http://fake-upstream"
    )
    llmp = LLMPingClient(base_url="http://fake-upstream")
    llmp._client = client

    reply = await llmp.chat({
        "task": "full_analysis",
        "session_id": "s1",
        "context": {
            "business": {
                "business_name": "Scentra",
                "industry": "Fragrance",
                "competitors": ["Forest Essentials", "Kama Ayurveda"],
            },
            "research": {
                "results": {
                    "competitor_research": {
                        "sources": [{
                            "url": "https://evidence.example/fragrance",
                            "title": "Indian fragrance competitors",
                            "snippet": "Published evidence on fragrance brands.",
                        }],
                    },
                },
            },
        },
    })

    await client.aclose()

    payload = captured["payload"]
    assert "query" in payload
    assert payload["session_id"] == "s1"
    # Query mentions Scentra and at least one competitor.
    assert "Scentra" in payload["query"]
    assert "Forest Essentials" in payload["query"] or "competitor" in payload["query"].lower()
    assert "https://evidence.example/fragrance" in payload["query"]
    assert "Published evidence" in payload["query"]
    assert "JSON object only" in payload["query"]
    assert "Do not invent" in payload["query"]
    assert reply["_structured_output_error"] is True
    assert "report" not in reply
    assert "executive_summary" not in reply


def test_full_analysis_adapter_accepts_structured_json_and_rejects_markdown():
    prose = _adapt_response(
        {
            "answer": "# Executive Summary\nA long narrative report.",
            "provider": "test",
            "model": "test-model",
        },
        task="full_analysis",
    )
    assert prose["_structured_output_error"] is True
    assert "answer" not in prose
    assert "executive_summary" not in prose
    assert "report" not in prose

    structured = _adapt_response(
        {
            "answer": (
                '```json\n{"executive_summary":"Evidence-backed summary",'
                '"competitors":[]}\n```'
            ),
            "provider": "test",
            "model": "test-model",
        },
        task="full_analysis",
    )
    assert structured["executive_summary"] == "Evidence-backed summary"
    assert structured["competitors"] == []
    assert structured["_evidence_required"] is True
    assert "answer" not in structured


@pytest.mark.asyncio
async def test_llmping_decide_research_need_includes_context():
    captured: dict[str, Any] = {}
    fake = _make_llmping_fake(captured)
    transport, _ = _start_fake(fake)
    client = httpx.AsyncClient(
        transport=transport, base_url="http://fake-upstream"
    )
    llmp = LLMPingClient(base_url="http://fake-upstream")
    llmp._client = client

    await llmp.chat({
        "task": "decide_research_need",
        "session_id": "s2",
        "message": "Compare X and Y?",
        "current_context": {"profile": {"name": "TestCo"}},
    })
    await client.aclose()

    q = captured["payload"]["query"]
    assert "Compare X and Y?" in q
    assert "TestCo" in q


# ── §5.1 LLMPing extraction & explain adapters ──
def _extract_app(captured: dict):
    app = FastAPI()

    @app.post("/chat")
    async def chat(payload: dict):
        captured["payload"] = payload
        return {
            "answer": (
                '{"name": "Fragante", '
                '"description": "Mid-range Indian fragrance.", '
                '"pricingTier": "Mid-range", '
                '"marketPosition": "Emerging", '
                '"confidence": 78, "sourceCount": 5}'
            )
        }

    return app


@pytest.mark.asyncio
async def test_llmping_extract_profile_wire_and_parse():
    captured: dict[str, Any] = {}
    transport = httpx.ASGITransport(app=_extract_app(captured))
    client = httpx.AsyncClient(
        transport=transport, base_url="http://fake-upstream"
    )
    llmp = LLMPingClient(base_url="http://fake-upstream")
    llmp._client = client

    profile = await llmp.extract_profile(
        "Fragante",
        "Fragrance",
        [
            {
                "url": "https://example.com/a",
                "title": "A",
                "snippet": "s",
            }
        ],
        session_id="s1",
    )
    await client.aclose()

    # Wire: task-scoped query carrying company, industry,
    # sources and session id.
    assert captured["payload"]["session_id"] == "s1"
    assert "Fragante" in captured["payload"]["query"]
    assert "Fragrance" in captured["payload"]["query"]
    assert "https://example.com/a" in captured["payload"]["query"]
    # Parsing: JSON extracted from the answer text.
    assert profile["name"] == "Fragante"
    assert profile["pricingTier"] == "Mid-range"
    assert profile["confidence"] == 78
    assert profile["sourceCount"] == 5


@pytest.mark.asyncio
async def test_llmping_extract_profile_raises_on_garbage():
    app = FastAPI()

    @app.post("/chat")
    async def chat(payload: dict):
        return {"answer": "no json here at all"}

    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(
        transport=transport, base_url="http://fake-upstream"
    )
    llmp = LLMPingClient(base_url="http://fake-upstream")
    llmp._client = client
    with pytest.raises(LLMPingError):
        await llmp.extract_profile("Fragante", "Fragrance", [])
    await client.aclose()


@pytest.mark.asyncio
async def test_llmping_explain_wire_and_parse():
    captured: dict[str, Any] = {}
    app = FastAPI()

    @app.post("/chat")
    async def chat(payload: dict):
        captured["payload"] = payload
        return {
            "answer": (
                '{"explanation": "Because reasons.", '
                '"evidence": [{"label": "Share", '
                '"detail": "40%"}]}'
            )
        }

    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(
        transport=transport, base_url="http://fake-upstream"
    )
    llmp = LLMPingClient(base_url="http://fake-upstream")
    llmp._client = client

    result = await llmp.explain(
        "Why is CompA a leader?",
        {"competitors": [{"name": "CompA"}]},
        session_id="s2",
    )
    await client.aclose()

    assert captured["payload"]["session_id"] == "s2"
    assert "Why is CompA a leader?" in captured["payload"]["query"]
    assert result["explanation"] == "Because reasons."
    assert result["evidence"][0]["label"] == "Share"


@pytest.mark.asyncio
async def test_llmping_compare_wire():
    captured: dict[str, Any] = {}
    app = FastAPI()

    @app.post("/chat")
    async def chat(payload: dict):
        captured["payload"] = payload
        return {"answer": "A is stronger than B."}

    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(
        transport=transport, base_url="http://fake-upstream"
    )
    llmp = LLMPingClient(base_url="http://fake-upstream")
    llmp._client = client

    summary = await llmp.compare(
        [
            {
                "id": "a",
                "name": "CompA",
                "source": "context",
                "profile": {"description": "Established"},
            },
            {
                "id": "b",
                "name": "CompB",
                "source": "web",
                "profile": {"description": "Growing"},
            },
        ],
        session_id="s3",
    )
    await client.aclose()

    assert captured["payload"]["session_id"] == "s3"
    assert "CompA" in captured["payload"]["query"]
    assert "CompB" in captured["payload"]["query"]
    assert summary == "A is stronger than B."
