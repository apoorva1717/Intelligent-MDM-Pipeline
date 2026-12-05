"""UC 0 — Detect a name field overflowing into the one below it.

One LLM call per adjacent name pair, zero SerpAPI. Runs as the very first
step of the pipeline. If the LLM judges an upper Name + the Name below it
to read as one continuous organisation name, the run is REPAIRED rather
than merely reported: :func:`enrichment.names.name_repack.merge_split_runs` joins
the fragments back into the one name they were cut from, enrichment runs on
that name like any other record's, and the settled result is written back
across the block in column-width pieces.

This module only decides *whether* a pair is one value. It does not merge,
does not rewrite, and raises no flag of its own — a repaired split is not a
defect the reviewer has to act on, so a merged record carries only the flags
its enrichment earns.

The check is not specific to Name 1 / Name 2. The SAP field split can drop
a continuation into any slot boundary — a long institution name spilling
Name 2 → Name 3, a department spilling Name 3 → Name 4 — so every adjacent
pair in ``NAME_SLOTS`` is checked, upper slot first.

A pair only triggers when BOTH its fields are non-blank — there is nothing
to check otherwise.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from clients.llm.openai_client import OpenAIClient
from enrichment.prompts import (
    OVERFLOW_CHECK_SYSTEM_PROMPT,
    OVERFLOW_CHECK_USER_PROMPT_TEMPLATE,
)
from enrichment.names.name_slots import ADJACENT_NAME_PAIRS, slot_label

logger = logging.getLogger(__name__)

_CONFIDENCE_RANK = {"none": 0, "low": 1, "medium": 2, "high": 3}


@dataclass
class OverflowCheckResult:
    is_overflow: bool = False
    confidence: str = "none"
    reasoning: str = ""
    # The slot pair the verdict concerns, e.g. ("name2", "name3"). Empty
    # when nothing overflowed.
    fields: tuple[str, ...] = ()


@dataclass
class OverflowBlockResult:
    """Every overflowing pair found across the name block."""

    overflows: list[OverflowCheckResult] = field(default_factory=list)

    @property
    def is_overflow(self) -> bool:
        return bool(self.overflows)

    @property
    def confidence(self) -> str:
        """The strongest confidence across the overflowing pairs."""
        if not self.overflows:
            return "none"
        return max(
            (o.confidence for o in self.overflows),
            key=lambda c: _CONFIDENCE_RANK.get(c, 0),
        )

    @property
    def reasoning(self) -> str:
        return " | ".join(o.reasoning for o in self.overflows if o.reasoning)

    @property
    def pairs(self) -> list[tuple[str, ...]]:
        """The ``(upper, lower)`` slot pair of each overflowing pair.

        What :func:`enrichment.names.name_repack.merge_split_runs` consumes: the
        flat ``fields`` list below loses which slot continues into which,
        and two separate spills are not one four-slot name.
        """
        return [o.fields for o in self.overflows if len(o.fields) == 2]

    @property
    def fields(self) -> list[str]:
        """Every slot involved, in block order, without duplicates."""
        seen: list[str] = []
        for overflow in self.overflows:
            for slot in overflow.fields:
                if slot not in seen:
                    seen.append(slot)
        return seen


def _norm(value: str | None) -> str:
    return re.sub(r"\s+", " ", (value or "").strip()).lower()


# ---------------------------------------------------------------------------
# The rule gate (the Sol resolver design)
# ---------------------------------------------------------------------------
#
# Whether a name was split across two fields decides what the registries are
# asked, so it has to be decided before Tier 1. In the Sol resolver design the
# rules decide every pair they can, with no model call:
#
#   RULE_SPLIT      the lower line cannot stand alone ("of Technology", "Inc.")
#   RULE_NOT_SPLIT  the lower line is plainly its own thing (a department, a
#                   desk, an e-mail, an address, a c/o line), or the upper line
#                   is plainly complete (it ends in a legal form)
#   RULE_UNDECIDED  neither — the one record call is asked
#
# The gate is deliberately conservative in both directions: a pair it is not
# sure about is UNDECIDED, never guessed.

RULE_SPLIT = "split"
RULE_NOT_SPLIT = "not_split"
RULE_UNDECIDED = "undecided"

#: A lower line that opens with one of these continues the line above.
_CONNECTOR_HEAD_RE = re.compile(r"^\s*(?:of|and|und|&)\s+\S", re.IGNORECASE)
#: Something that is never part of an organisation's name.
_NOT_A_NAME_RE = re.compile(r"@|https?://|\bwww\.", re.IGNORECASE)
#: A person's title at the start of the line.
_PERSON_TITLE_RE = re.compile(
    r"^\s*(?:dr|prof|professor|mr|mrs|ms|miss|rev|hon)\b\.?\s+\S",
    re.IGNORECASE,
)


def _legal_form_tokens() -> frozenset[str]:
    from dedup.clustering.candidates import LEGAL_SUFFIXES

    return frozenset(t.strip().strip(".,").lower() for t in LEGAL_SUFFIXES)


def _is_only_legal_form(value: str) -> bool:
    """ "Inc.", "GmbH", "Co. Ltd", "GmbH & Co. KG": nothing but legal forms."""
    tokens = [t.strip(".,").lower() for t in re.split(r"[\s&]+", value.strip()) if t.strip(".,")]
    forms = _legal_form_tokens()
    return bool(tokens) and all(t in forms for t in tokens)


def _ends_in_legal_form(value: str) -> bool:
    tokens = [t.strip(".,").lower() for t in value.strip().split() if t.strip(".,")]
    return len(tokens) >= 2 and tokens[-1] in _legal_form_tokens()


def _reads_as_address(value: str) -> bool:
    from enrichment.names.rules.common import _ADDRESS_PATTERNS

    return any(p.search(value) for p in _ADDRESS_PATTERNS)


def rule_verdict(upper: str | None, lower: str | None) -> str:
    """What the rules alone can say about one adjacent pair.

    ``RULE_SPLIT``, ``RULE_NOT_SPLIT`` or ``RULE_UNDECIDED``. A blank or
    duplicate pair is ``RULE_NOT_SPLIT`` (there is nothing to join).
    """
    from enrichment.pipeline.locks import reads_as_unit
    from enrichment.names.rules.opaque_codes import _is_opaque_code
    from enrichment.names.rules.care_of import _strip_co_attn_prefix
    from enrichment.names.rules.dba import dba_payload
    from enrichment.names.text_utils import is_admin_unit

    up = (upper or "").strip()
    low = (lower or "").strip()
    if not up or not low or _norm(up) == _norm(low):
        return RULE_NOT_SPLIT

    # ── The lower line is plainly its own thing ─────────────────────────
    if _NOT_A_NAME_RE.search(low) or _NOT_A_NAME_RE.search(up):
        return RULE_NOT_SPLIT
    if _strip_co_attn_prefix(low)[1] or _PERSON_TITLE_RE.match(low):
        return RULE_NOT_SPLIT
    if dba_payload(low) is not None or is_admin_unit(low):
        return RULE_NOT_SPLIT
    if _is_opaque_code(low) or _is_opaque_code(up):
        return RULE_NOT_SPLIT
    if _reads_as_address(low) or _reads_as_address(up):
        return RULE_NOT_SPLIT

    # ── The lower line cannot stand alone ───────────────────────────────
    # Before the unit test below: "of Technology" is a continuation even
    # though no unit word opens it, and "Inc." is nothing on its own.
    if _CONNECTOR_HEAD_RE.match(low) or _is_only_legal_form(low):
        return RULE_SPLIT

    if reads_as_unit(low):
        return RULE_NOT_SPLIT
    # The upper line already ends in a legal form: the name is complete.
    if _ends_in_legal_form(up):
        return RULE_NOT_SPLIT
    return RULE_UNDECIDED


def rule_gate(names: dict[str, str | None]) -> dict[tuple[str, str], str]:
    """``(upper slot, lower slot) -> verdict`` for every adjacent pair with
    both lines filled and different. Pairs with nothing to check are absent."""
    out: dict[tuple[str, str], str] = {}
    for upper, lower in ADJACENT_NAME_PAIRS:
        up, low = names.get(upper), names.get(lower)
        if not (up and up.strip()) or not (low and low.strip()):
            continue
        if _norm(up) == _norm(low):
            continue
        out[(upper, lower)] = rule_verdict(up, low)
    return out


def block_from_decisions(
    names: dict[str, str | None],
    decisions: dict[tuple[str, str], bool],
    *,
    reasoning: str = "",
) -> OverflowBlockResult:
    """The :class:`OverflowBlockResult` for pairs already decided — by the
    rule gate, or by the record call's answer on a pair the gate left open.
    *decisions* maps a slot pair to "this pair is one name"."""
    block = OverflowBlockResult()
    for upper, lower in ADJACENT_NAME_PAIRS:
        if not decisions.get((upper, lower)):
            continue
        if not (names.get(upper) or "").strip() or not (names.get(lower) or "").strip():
            continue
        block.overflows.append(
            OverflowCheckResult(
                is_overflow=True,
                confidence="high",
                reasoning=reasoning,
                fields=(upper, lower),
            )
        )
    return block


async def run_overflow_check(
    record_id: str,
    name1: str,
    name2: str,
    llm_client: OpenAIClient,
    upper_slot: str = "name1",
    lower_slot: str = "name2",
) -> OverflowCheckResult:
    """Check one adjacent pair. *name1* is the upper slot, *name2* the lower."""
    result = OverflowCheckResult()

    if not (name1 and name1.strip()) or not (name2 and name2.strip()):
        return result

    user_prompt = OVERFLOW_CHECK_USER_PROMPT_TEMPLATE.format(
        name1=name1,
        name2=name2,
        upper_label=slot_label(upper_slot),
        lower_label=slot_label(lower_slot),
    )

    try:
        extraction = await llm_client.extract_json(
            OVERFLOW_CHECK_SYSTEM_PROMPT,
            user_prompt,
        )
    except Exception as exc:
        logger.info("[%s] Overflow check: LLM failed: %s", record_id, exc)
        return result

    is_overflow = bool(extraction.get("is_overflow"))
    confidence = (extraction.get("confidence") or "low").lower()
    reasoning = str(extraction.get("reasoning") or "")

    # Only flag on medium/high confidence — low confidence is too
    # noisy given the spec explicitly accepts false negatives.
    if is_overflow and confidence in ("high", "medium"):
        result.is_overflow = True
        result.confidence = confidence
        result.reasoning = reasoning
        result.fields = (upper_slot, lower_slot)
        logger.info(
            "[%s] Overflow detected: %s=%r, %s=%r, conf=%s",
            record_id,
            upper_slot,
            name1,
            lower_slot,
            name2,
            confidence,
        )
    else:
        logger.info(
            "[%s] Overflow check %s→%s: not flagged (is_overflow=%s, conf=%s)",
            record_id,
            upper_slot,
            lower_slot,
            is_overflow,
            confidence,
        )
    return result


async def run_overflow_check_block(
    record_id: str,
    names: dict[str, str | None],
    llm_client: OpenAIClient,
) -> OverflowBlockResult:
    """Check every adjacent name pair in the block.

    *names* maps slot name → value. A pair whose two values are equal once
    case- and whitespace-normalised is skipped: two equal strings are
    duplicates, not an overflow split (UC 12 dedup in preprocess handles
    them).
    """
    block = OverflowBlockResult()

    for upper, lower in ADJACENT_NAME_PAIRS:
        upper_val = names.get(upper)
        lower_val = names.get(lower)
        if not (upper_val and upper_val.strip()):
            continue
        if not (lower_val and lower_val.strip()):
            continue
        if _norm(upper_val) == _norm(lower_val):
            continue

        outcome = await run_overflow_check(
            record_id=record_id,
            name1=upper_val,
            name2=lower_val,
            llm_client=llm_client,
            upper_slot=upper,
            lower_slot=lower,
        )
        if outcome.is_overflow:
            block.overflows.append(outcome)

    return block
