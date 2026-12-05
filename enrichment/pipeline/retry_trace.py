"""The Stage 5 Tier 1 retry trace: one slot per record, and why a retry was skipped."""

from __future__ import annotations

from typing import Any

#: The mutually exclusive reasons Stage 5 did not query a registry for a
#: record. ``not_called_on_this_path`` is the one that can only mean a wiring
#: defect: the retry was never reached at all, so no decision was taken.
RETRY_SKIP_NOT_CALLED = "not_called_on_this_path"


RETRY_SKIP_ALREADY_ATTEMPTED = "already_attempted"


RETRY_SKIP_ALREADY_HAS_ID = "already_has_id"


RETRY_SKIP_NO_TIER1_QUERY = "other:tier1_never_ran"


RETRY_SKIP_NO_CANONICAL = "other:no_name1"


RETRY_SKIP_NORMALIZE_KEY_EQUAL = "normalize_key_equal"


def _retry_trace_new(record_id: str | None) -> dict[str, Any]:
    """A fresh Stage 5 trace slot for one record.

    Always allocated (it is a handful of keys on a dict that already exists)
    so the emission site can distinguish "the retry ran and decided to skip"
    from "the retry was never reached" — which is precisely the wiring defect
    the trace exists to detect, and which a flag-gated allocation could not
    tell apart from tracing being off.
    """
    return {
        "record_id": record_id,
        "called": False,
        "skipped_reason": None,
        "query_original": None,
        "query_canonical": None,
        "fired": False,
        "registries_queried": [],
        "guard_rejections": [],
        "hit": None,
    }


def _retry_trace(result: Any, record_id: str | None = None) -> dict[str, Any]:
    """The record's Stage 5 trace slot, created on first use."""
    slot = result.get("_retry_trace")
    if slot is None:
        slot = _retry_trace_new(record_id or result.get("record_id"))
        result["_retry_trace"] = slot
    return slot


def _retry_trace_guards(
    trace: dict[str, Any],
    registry: str,
    res: dict[str, Any] | None,
) -> None:
    """Copy a registry client's guard rejections into the trace.

    Reads the same ``guard_rejections`` payload ``_log_registry_rejections``
    writes to the provenance log — the trace is a second projection of it, not
    a second source, so a guard named here is the guard that actually ran.
    """
    if not res or not isinstance(res, dict):
        return
    for raw in res.get("guard_rejections") or ():
        trace["guard_rejections"].append(
            {
                "registry": registry,
                "guard": raw.get("guard"),
                "candidate": raw.get("candidate_name"),
                "score": raw.get("score"),
                "threshold": raw.get("threshold"),
                "detail": raw.get("detail"),
            }
        )
