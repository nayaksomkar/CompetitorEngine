"""Legacy research contracts, retained for backward compatibility.

The WebHunter microservice was replaced by the internal research
module (app/services/research.py); these models keep the old
request/response vocabulary importable for older callers.
"""
from typing import Any

from pydantic import BaseModel, Field


class ResearchRequest(BaseModel):
    """Legacy research request (old WebHunter wire vocabulary)."""

    business: dict[str, Any] = Field(
        description="Business profile (FormInput shape) to research"
    )
    research_types: list[str] = Field(
        default_factory=list,
        description="Areas of research, e.g. competitor_research",
    )


class ResearchResponse(BaseModel):
    """Legacy research response (old WebHunter wire vocabulary)."""

    results: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Research data keyed by research_type",
    )
