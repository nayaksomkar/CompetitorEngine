"""Tests for lazy URL resolution in LLMPingClient and the internal
research client.

LLMPing still resolves lazily; research runs in-process and no longer
has an upstream URL to discover. The legacy "webhunter" observability
key is retained for compatibility.
"""
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.services.llmping_client import LLMPingClient, LLMPingError
from app.services.webhunter_client import WebHunterClient


# ── LLMPingClient ───────────────────────────────────────────
@pytest.mark.asyncio
async def test_llmping_client_constructs_without_url():
    """No more init-time raise."""
    c = LLMPingClient(base_url="")
    assert c.base_url == ""


@pytest.mark.asyncio
async def test_llmping_client_resolves_lazily_on_first_call():
    c = LLMPingClient(base_url="")

    mock_response = MagicMock(spec=httpx.Response)
    mock_response.status_code = 200
    mock_response.json = MagicMock(return_value={"ok": True})
    mock_response.raise_for_status = MagicMock()

    with patch.object(
        c, "resolve", new=AsyncMock(return_value="http://llm:8000")
    ) as resolve:
        with patch.object(c, "_get_client") as gc:
            client = MagicMock()
            client.post = AsyncMock(return_value=mock_response)
            gc.return_value = client
            data = await c.chat({"task": "test"})

    assert data == {"ok": True}
    # resolve() called exactly once during the request.
    assert resolve.await_count == 1


@pytest.mark.asyncio
async def test_llmping_client_raises_when_discovery_fails():
    c = LLMPingClient(base_url="")
    with patch.object(c, "resolve", new=AsyncMock(return_value=None)):
        with pytest.raises(LLMPingError, match="not configured"):
            await c.chat({"task": "test"})


@pytest.mark.asyncio
async def test_llmping_client_caches_resolved_url():
    c = LLMPingClient(base_url="")

    # Pre-warm by calling resolve directly.
    with patch(
        "app.services.llmping_client.discovery.discover",
        new=AsyncMock(return_value="http://llm:8000"),
    ) as probe:
        url = await c.resolve()
    assert url == "http://llm:8000"
    assert c.base_url == "http://llm:8000"
    assert probe.await_count == 1

    # Second resolve should NOT re-probe.
    with patch(
        "app.services.llmping_client.discovery.discover",
        new=AsyncMock(return_value="http://OTHER:9000"),
    ) as probe2:
        url2 = await c.resolve()
    assert url2 == "http://llm:8000"  # cached
    assert probe2.await_count == 0


@pytest.mark.asyncio
async def test_llmping_client_connection_error_clears_cache():
    c = LLMPingClient(base_url="http://llm:8000")

    mock_response = MagicMock(spec=httpx.Response)
    mock_response.status_code = 500  # not used, request will fail before

    mock_client = MagicMock()
    mock_client.post = AsyncMock(side_effect=httpx.ConnectError("nope"))
    with patch.object(c, "_get_client", return_value=mock_client):
        with pytest.raises(LLMPingError):
            await c.chat({"task": "test"})

    # Cache cleared — next resolve will retry discovery.
    assert c.base_url == ""


# ── Internal research client ────────────────────────────────
@pytest.mark.asyncio
async def test_research_client_is_internal_and_resolves_to_itself():
    c = WebHunterClient(base_url="")
    assert c.base_url == "internal (research module)"
    assert await c.resolve() == "internal (research module)"


# ── Orchestrator upstream bookkeeping ───────────────────────
@pytest.mark.asyncio
async def test_orchestrator_records_resolved_upstreams(monkeypatch):
    from app.orchestrator import Orchestrator, _resolved_upstreams

    # Reset module-level state for the test.
    monkeypatch.setitem(_resolved_upstreams, "llmping", None)
    monkeypatch.setitem(_resolved_upstreams, "webhunter", None)

    llm = AsyncMock()
    llm.base_url = ""
    llm.resolve = AsyncMock(return_value="http://llm:8000")

    wh = AsyncMock()
    wh.base_url = ""
    wh.resolve = AsyncMock(return_value="http://should-not-be-used:8765")

    orch = Orchestrator(llmping=llm, webhunter=wh)
    await orch._resolve_upstreams()

    from app.orchestrator import get_resolved_upstreams
    assert get_resolved_upstreams() == {
        "llmping": "http://llm:8000",
        "webhunter": "internal (research module)",
    }
    wh.resolve.assert_not_called()


@pytest.mark.asyncio
async def test_orchestrator_handles_unresolved_without_raising(monkeypatch):
    """Discovery failure should not break orchestrator construction."""
    from app.orchestrator import Orchestrator, _resolved_upstreams

    monkeypatch.setitem(_resolved_upstreams, "llmping", None)
    monkeypatch.setitem(_resolved_upstreams, "webhunter", None)

    llm = AsyncMock()
    llm.base_url = ""
    llm.resolve = AsyncMock(return_value=None)

    wh = AsyncMock()
    wh.base_url = ""

    orch = Orchestrator(llmping=llm, webhunter=wh)
    # Must not raise.
    await orch._resolve_upstreams()

    from app.orchestrator import get_resolved_upstreams
    assert get_resolved_upstreams() == {
        "llmping": None,
        "webhunter": "internal (research module)",
    }


def test_orchestrator_uses_explicit_urls_without_resolution(monkeypatch):
    """When clients have URLs already, no discovery pass runs."""
    from app.orchestrator import Orchestrator, _resolved_upstreams

    monkeypatch.setitem(_resolved_upstreams, "llmping", None)
    monkeypatch.setitem(_resolved_upstreams, "webhunter", None)

    llm = AsyncMock()
    llm.base_url = "http://explicit-llm:8000"
    llm.resolve = AsyncMock(return_value="http://should-not-be-used:1")

    wh = AsyncMock()
    wh.base_url = "http://explicit-research:8765"
    wh.resolve = AsyncMock(return_value="http://should-not-be-used:2")

    Orchestrator(llmping=llm, webhunter=wh)

    from app.orchestrator import get_resolved_upstreams
    resolved = get_resolved_upstreams()
    # Explicit URLs win and are recorded immediately.
    assert resolved["llmping"] == "http://explicit-llm:8000"
    assert resolved["webhunter"] == "http://explicit-research:8765"
    llm.resolve.assert_not_called()
    wh.resolve.assert_not_called()
