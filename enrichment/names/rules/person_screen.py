"""Async screening of plain names that may be people, used by the orchestrator."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from clients.llm.openai_client import OpenAIClient

import logging

from enrichment.names.name_slots import DEPT_SLOTS, NAME_SLOTS
from enrichment.names.rules.care_of import strip_co_attn_prefix, strip_parenthetical_noise
from enrichment.names.rules.contacts import (
    ATTN_RE,
    ORG_SIGNAL_RE,
    PLAIN_NAME_RE,
    TITLE_PREFIX_RE,
    person_candidate,
    titlecase_person,
)
from enrichment.names.rules.opaque_codes import strip_leading_opaque_code

logger = logging.getLogger(__name__)


def find_suspicious_plain_names(*names: str | None) -> list[str]:
    """Return distinct plain-name candidates that need LLM classification.

    A candidate is a value that:
      - has no known title prefix (Dr., Prof., ...),
      - matches the 2-3 word capitalised pattern,
      - contains NO organisation signal words.

    *names* are the name-block values in slot order (Name 1 first).

    Every department slot — every slot below Name 1 — is read through the
    c/o / ATTN prefix stripper, so payloads like "Attn: Victoria Babinetz"
    surface "Victoria Babinetz" as a candidate for UC 15 Case A wherever
    they were entered. UC 15 itself runs across the same slots, so the two
    have to agree on which fields can carry a routing prefix.
    """
    out: list[str] = []
    seen: set[str] = set()

    def _maybe_add(candidate: str) -> None:
        if not candidate:
            return
        # Strip a trailing comma ("JOHN F FLOREK," → "JOHN F FLOREK") before the
        # shape checks so a stray SAP comma doesn't block detection.
        candidate = candidate.strip().rstrip(",").strip()
        if not candidate:
            return
        if TITLE_PREFIX_RE.match(candidate):
            return
        if ORG_SIGNAL_RE.search(candidate):
            return
        if not PLAIN_NAME_RE.match(candidate):
            return
        # Title-case ALL-CAPS / all-lower candidates before the LLM sees them
        # and before they key the verdict map (so the Contact write is clean).
        normalised = titlecase_person(candidate)
        key = normalised.lower()
        if key in seen:
            return
        seen.add(key)
        out.append(normalised)

    for field_name, val in zip(NAME_SLOTS, names):
        if not val:
            continue
        stripped = val.strip()
        if not stripped:
            continue
        # Strip c/o / ATTN prefix and parenthetical noise for the department
        # slots so UC 15 Case A can resolve the inner person name via the
        # LLM verdict map.
        if field_name in DEPT_SLOTS:
            # Read the line as preprocessing will leave it: a leading opaque
            # code and the separator behind it are removed there ("Lb169 -
            # Manesh Gopinadhan" → "Manesh Gopinadhan", 13210802). Checked
            # raw, the name was never a candidate and stayed in the name block.
            decoded = (strip_leading_opaque_code(stripped) or "").lstrip(" -–—:,;").strip()
            if decoded and decoded != stripped:
                stripped = decoded
            payload, _had_prefix = strip_co_attn_prefix(stripped)
            payload = strip_parenthetical_noise(payload)
            # Drop a slash-separated tail so "John Smith/Some Lab" still
            # surfaces "John Smith" for classification.
            if "/" in payload:
                payload = payload.split("/", 1)[0].strip()
            _maybe_add(payload)
            # Also surface the normalised form ("Smith, John" → "John Smith")
            # so a reversed or credentialed person name behind a c/o prefix
            # reaches the classifier too — the same courtesy Name 1 gets.
            cand = person_candidate(payload)
            if cand:
                _maybe_add(cand)
            continue
        # name1 — legacy behaviour: skip if attn-prefixed.
        if ATTN_RE.search(stripped):
            continue
        _maybe_add(stripped)
        # Also surface a normalised candidate ("Smith, John" → "John Smith",
        # "John Anderson, PhD" → "John Anderson") so credentialed / reversed
        # person names reach the classifier.
        cand = person_candidate(stripped)
        if cand:
            _maybe_add(cand)
    return out


PERSON_CLASSIFIER_SYSTEM_PROMPT = (
    "You classify a short text as either a person's name or an "
    "organisation/department/other. Return valid JSON only."
)


PERSON_CLASSIFIER_USER_PROMPT_TEMPLATE = (
    "Text: {text}\n\n"
    "Return JSON:\n"
    "{{\n"
    '  "kind": "person" | "organisation" | "other",\n'
    '  "confidence": "high" | "medium" | "low"\n'
    "}}\n\n"
    "Return 'person' only if you are confident this is a human name. "
    "Anything that could plausibly be a company, department, lab, "
    "research group, or product → 'organisation' or 'other'."
)


async def llm_classify_plain_names_async(
    llm_client: OpenAIClient, candidates: list[str]
) -> dict[str, str]:
    """Classify each candidate as person / organisation / other.

    Returns a dict mapping ``text.lower()`` → ``"person"`` for
    high-confidence person verdicts only. Low-confidence or org
    verdicts are NOT included (safer to leave the field untouched).
    """
    out: dict[str, str] = {}
    if not candidates:
        return out

    for text in candidates:
        try:
            extraction = await llm_client.extract_json(
                PERSON_CLASSIFIER_SYSTEM_PROMPT,
                PERSON_CLASSIFIER_USER_PROMPT_TEMPLATE.format(text=text),
            )
        except Exception as exc:
            logger.info("Preprocess: plain-name LLM failed for %r: %s", text, exc)
            continue
        kind = (extraction.get("kind") or "").lower()
        conf = (extraction.get("confidence") or "").lower()
        if kind == "person" and conf == "high":
            out[text.lower()] = "person"
    return out
