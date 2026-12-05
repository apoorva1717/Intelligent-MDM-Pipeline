"""Sol resolver helpers: the restart signal, the per-record context and page-name windows."""

from __future__ import annotations

import dataclasses
import re
from typing import Any

from enrichment.pipeline import sol_resolver as sol


class _SolRestart(Exception):
    """The record call decided something the rules had left open and that
    changes what the registries are asked: a name line continues the line
    above it, or a line is a person's name. The record is run again from the
    top with the decision in hand, once (see :meth:`Orchestrator._enrich_single`).
    """


@dataclasses.dataclass
class _SolContext:
    """What the Sol resolver knows about one record, across both passes."""

    #: The one record call's answer, once it has been asked.
    answer: sol.SolAnswer | None = None
    #: A call with web search has been made for this record.
    search_asked: bool = False
    #: The record is on its second pass (decisions injected, no restart).
    restarted: bool = False
    #: Pairs the rule gate could not decide on this pass.
    undecided_pairs: list[tuple[str, str]] = dataclasses.field(default_factory=list)
    #: ``(upper slot, lower slot) -> one name?`` for the pairs the record
    #: call was asked about. Slots are the SUPPLIED block's, which is the same
    #: on both passes.
    overflow: dict[tuple[str, str], bool] = dataclasses.field(default_factory=dict)
    #: The plain names preprocessing could not classify on this pass.
    suspicious: list[str] = dataclasses.field(default_factory=list)
    #: ``lowercased name -> is a person`` from the record call.
    persons: dict[str, bool] = dataclasses.field(default_factory=dict)
    #: ``street-line leftover -> (class, confidence)`` from the address
    #: stage's street-line question. The stage runs early (to find a
    #: department in a street line) and again at the end; each leftover is
    #: asked about once, across both runs and both passes.
    address_memo: dict[str, tuple[str, float]] = dataclasses.field(
        default_factory=dict,
    )


#: Characters of page text kept either side of a name, as the evidence line.
_SOL_NAME_WINDOW = 120


#: Pages of one answer fetched to check it (the grounded lane's budget).
_SOL_MAX_VERIFY_FETCHES = 3


#: Characters kept of a page fetched to check an answer. The pipeline's page
#: budget cuts a page off before its footer, where a legal name usually is.
_SOL_VERIFY_PAGE_CHARS = 200_000


def _sol_page_text(page: Any) -> str:
    """Everything a fetched page says, for the "is the name written on it"
    check: title, main heading, body and footer."""
    if page is None:
        return ""
    return " ".join(
        str(part)
        for part in (
            getattr(page, "page_title", ""),
            getattr(page, "h1", ""),
            getattr(page, "body_text", ""),
            getattr(page, "footer_text", ""),
        )
        if part
    )


def _sol_name_window(text: str, name: str) -> str:
    """The passage of *text* that states *name* (case and punctuation
    ignored), or ''. This is the code check "the page names the organisation":
    the model's answer is only evidence when our own fetch finds it written."""
    words = [re.escape(w) for w in re.findall(r"\w+", name or "")]
    if not words or not text:
        return ""
    match = re.search(r"[\W_]*".join(words), text, re.IGNORECASE)
    if not match:
        return ""
    start = max(0, match.start() - _SOL_NAME_WINDOW)
    return " ".join(text[start : match.end() + _SOL_NAME_WINDOW].split())


def _sol_fold(value: Any) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", str(value or "").casefold()))
