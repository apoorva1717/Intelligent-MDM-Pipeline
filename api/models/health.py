"""Response models for the health and configuration routes."""

from __future__ import annotations

from typing import List

from pydantic import BaseModel, Field


class HealthResponse(BaseModel):
    """GET /health response."""

    status: str = "healthy"
    version: str = "1.0.0"
    env: str = "production"
    mock_mode: bool = False
    tiers_available: List[int] = Field(default_factory=lambda: [1, 2, 3])


class TierConfigResponse(BaseModel):
    """GET /tiers response with current thresholds."""

    # FIX(Bug 1): single ROR threshold for all record types
    ror_confidence_threshold: float
    fuzzy_match_threshold: int
    max_page_content_chars: int
    page_fetch_timeout_seconds: int
    default_max_concurrency: int
    serp_provider: str
    mock_mode: bool
