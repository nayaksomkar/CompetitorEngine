"""
Compatibility layer for the old WebHunter client.

The WebHunter microservice has been replaced by an internal research module
(app/services/research.py) using Jina AI, Firecrawl, and Crawl4AI Cloud.
This module re-exports the new ResearchClient and related types for
backward compatibility with existing code and tests.
"""
from __future__ import annotations

from app.services.research import (
    ResearchClient as WebHunterClient,
    ResearchError as WebHunterError,
    LOOKUP_HTTP_TIMEOUT_S,
)

__all__ = ["WebHunterClient", "WebHunterError", "LOOKUP_HTTP_TIMEOUT_S"]