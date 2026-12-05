"""Health, configuration and diagnostic routes."""

from __future__ import annotations

from fastapi import APIRouter

from api.models.health import HealthResponse, TierConfigResponse
from config import get_settings
from dedup.clustering.llm import DedupLLM

router = APIRouter()


@router.get("/health", response_model=HealthResponse)
async def health_check() -> HealthResponse:
    """Health check endpoint for ADF and monitoring."""
    settings = get_settings()
    return HealthResponse(
        status="healthy",
        version="1.0.0",
        env=settings.env,
        mock_mode=settings.mock_external_calls,
        tiers_available=[1, 2, 3],
    )


@router.get("/tiers", response_model=TierConfigResponse)
async def get_tier_config() -> TierConfigResponse:
    """Return current tier thresholds and configuration."""
    settings = get_settings()
    # FIX(Bug 1): single ROR threshold for all record types
    return TierConfigResponse(
        ror_confidence_threshold=settings.ror_confidence_threshold,
        fuzzy_match_threshold=settings.fuzzy_match_threshold,
        max_page_content_chars=settings.max_page_content_chars,
        page_fetch_timeout_seconds=settings.page_fetch_timeout_seconds,
        default_max_concurrency=settings.default_max_concurrency,
        serp_provider="serpapi" if settings.serpapi_key else "duckduckgo",
        mock_mode=settings.mock_external_calls,
    )


@router.get("/diag/llm")
async def diag_llm() -> dict:
    """Diagnostic: make one LLM call and return the raw outcome.

    Use this on Azure when you can't see logs — the actual exception
    string is returned in the HTTP response body.
    """
    import os

    env_snapshot = {
        "AZURE_OPENAI_ENDPOINT": os.getenv("AZURE_OPENAI_ENDPOINT", "<unset>"),
        "AZURE_OPENAI_DEPLOYMENT": os.getenv("AZURE_OPENAI_DEPLOYMENT", "<unset>"),
        "AZURE_OPENAI_API_KEY_present": bool(os.getenv("AZURE_OPENAI_API_KEY")),
        "AZURE_OPENAI_API_KEY_length": len(os.getenv("AZURE_OPENAI_API_KEY", "")),
    }
    try:
        from clients.llm.openai_client import call_openai

        raw = await call_openai(
            system_prompt="Return valid JSON only.",
            user_prompt='Return {"ok": true}',
            max_tokens=50,
        )
        return {"status": "ok", "raw": raw, "env": env_snapshot}
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "failed",
            "error_type": type(exc).__name__,
            "error_message": str(exc),
            "env": env_snapshot,
        }


@router.get("/diag/dedup-llm")
async def diag_dedup_llm() -> dict:
    """Diagnostic: make one real dedup adjudication call and return the raw
    outcome. Use this when /api/dedup/cluster-block returns everything as
    manual_review with errors>0 — it surfaces the actual Azure error string
    (e.g. an unsupported api-version or reasoning_effort rejection) that the
    per-block handler swallows to keep the batch alive.
    """
    import os

    env_snapshot = {
        "AZURE_OPENAI_ENDPOINT": os.getenv("AZURE_OPENAI_ENDPOINT", "<unset>"),
        "AOAI_DEPLOYMENT_DEDUP": os.getenv("AOAI_DEPLOYMENT_DEDUP", "<unset>"),
        "AOAI_API_VERSION_DEDUP": os.getenv("AOAI_API_VERSION_DEDUP", "<unset>"),
        "DEDUP_REASONING_EFFORT": os.getenv("DEDUP_REASONING_EFFORT", "<unset>"),
        "AZURE_OPENAI_API_KEY_present": bool(os.getenv("AZURE_OPENAI_API_KEY")),
    }
    llm = DedupLLM(get_settings())
    try:
        result = await llm.adjudicate(
            "Return valid JSON only.",
            'Return STRICT JSON: {"ok": true}',
            max_tokens=200,
        )
        return {
            "status": "ok" if result.error is None else "failed",
            "raw": result.raw,
            "error": result.error,
            "model_version": result.model_version,
            "prompt_tokens": result.prompt_tokens,
            "completion_tokens": result.completion_tokens,
            "api_version": llm._api_version,
            "reasoning_effort_used": llm._use_reasoning_effort,
            "env": env_snapshot,
        }
    finally:
        await llm.aclose()
