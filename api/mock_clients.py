"""The offline doubles used when ``MOCK_EXTERNAL_CALLS=true``.

Mock mode is a local-development and test switch: the API runs with no keys and
no network. The doubles live in ``tests/mocks``, and the ``tests`` package is
not part of the deployment (see ``.funcignore``), so this is the one place in
the runtime that reaches into it, and it says so when it cannot.
"""

from __future__ import annotations

import importlib
from typing import Any


class MockModeUnavailable(RuntimeError):
    """Mock mode was requested where the ``tests`` package does not exist."""


def _load(module: str, name: str) -> Any:
    try:
        return getattr(importlib.import_module(f"tests.mocks.{module}"), name)
    except ModuleNotFoundError as exc:
        raise MockModeUnavailable(
            "MOCK_EXTERNAL_CALLS=true needs the tests/mocks package, which is "
            "not deployed. Mock mode is for local runs and the test suite; "
            "unset MOCK_EXTERNAL_CALLS on a deployed app."
        ) from exc


def enrichment_mock_clients(settings: Any) -> dict[str, Any]:
    """The client doubles the orchestrator takes as ``mock_clients``."""
    return {
        "ror": _load("ror_mock", "MockRORClient")(settings),
        "search": _load("serp_mock", "MockSearchClient")(),
        "page_fetcher": _load("page_mock", "MockPageFetcher")(),
        "llm": _load("openai_mock", "MockOpenAIClient")(),
    }


def dedup_mock_llm() -> Any:
    """The dedup adjudicator double."""
    return _load("dedup_mock", "MockDedupLLM")()
