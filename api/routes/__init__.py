"""The API's routes, one module per area, gathered into a single router.

A route reads the request, calls ``services`` and shapes the response; the
work itself lives in ``services`` so the command-line scripts can call the
same code. VAT routes are in ``api/vat_routes.py``.
"""

from __future__ import annotations

from fastapi import APIRouter

from api.routes import dedup, enrichment, health, issues, preprocess

router = APIRouter()
router.include_router(health.router)
router.include_router(enrichment.router)
router.include_router(issues.router)
router.include_router(preprocess.router)
router.include_router(dedup.router)
