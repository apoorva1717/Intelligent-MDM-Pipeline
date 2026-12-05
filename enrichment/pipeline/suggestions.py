"""Names the pipeline proposed and did not write: completed-name promotion, suggestions, legal-entity and site-qualifier tests."""

from __future__ import annotations

import logging
import re
from typing import Any

from dedup.clustering.candidates import LEGAL_SUFFIXES
from enrichment.names import name_gate
from enrichment.names.name_identity import UNDECIDABLE as VERDICT_UNDECIDABLE
from enrichment.names.name_identity import is_additive_completion
from enrichment.names.rules.dba import dba_payload
from enrichment.names.title_case import smart_title_case
from enrichment.output.provenance import derived_scalar, llm_evidence
from enrichment.pipeline.record import _write

logger = logging.getLogger(__name__)

#: A SUGGESTION is a name that survived an identity comparison and was refused
#: on authority — never a dissimilarity, shape, or evidence-absence refusal.
#:
#: That definition is the whole filter. `not_exact` is dissimilarity: the
#: registry itself could not match the name, so it is not a candidate anyone
#: compared. `address_like` is shape: the value is not a name at all.
#: `not_in_evidence` is evidence-absence: nothing read it anywhere. None of
#: the three tells a steward what this record should be called; only a
#: proposal that passed the comparison and lost to a policy does.
_IDENTITY_REFUSALS: frozenset[str] = frozenset(
    {
        # The gate's verdict on two names it compared, on any lane. Also the
        # `undecidable`-not-written case: that branch carries this same reason.
        name_gate.REASON_DIFFERENT_ENTITY,
        # The grounded lane's own comparison, before the gate sees it.
        "identity_not_preserved",
        # A registry match that disagreed with the record on BOTH its name and its
        # region — see `_refuse_region_contradicted_registry_match`.
        "registry_region_mismatch",
        # A registry match written into a DEPARTMENT slot that nothing tied to the
        # record — see `_dept_registry_match_anchored`.
        "registry_unanchored",
        # The Sol resolver: a name the record call found and the checks held back.
        # Whatever the reason, the reviewer is shown what was found.
        "sol_cited_page_did_not_load",
        "sol_name_not_on_cited_page",
        "sol_refused_address_like",
    }
)


#: Lane precedence. Refusal strength is COMPARISON strength, not source
#: prestige: the grounded lane refused a name it had read and compared against
#: evidence, a model refused one it had recalled and compared, and a registry
#: refusal is dominated by fuzzy near-misses its own scorer produced. The
#: strongest comparison goes first, which is the reverse of how authoritative
#: the three sources are for WRITING a value.
_SUGGESTION_RANK: dict[str, int] = {
    "grounded": 0,
    "page": 0,
    "llm": 1,
    "ror": 2,
    "gleif": 2,
    "wikidata": 2,
}


#: Refusals that are never promoted: the candidate was judged not to be a
#: name at all, which no comparison of its words can answer.
_NEVER_PROMOTED: frozenset[str] = frozenset({"sol_refused_address_like"})


def _promote_completed_name(result: Any) -> None:
    """Write a refused Name 1 that only completes the supplied one.

    The Sol resolver only (`_promote_completed_name` is set by its finalise
    wrapper from ``ENRICHMENT_SOL_PROMOTE_COMPLETED_NAME``). Most refused
    Name 1 proposals are the record's own name with its missing words put
    back, and a reviewer was confirming them one by one. The rule that
    separates those from the rest is :func:`is_additive_completion`; nothing
    here judges a name any other way.

    What is written is a model-only name and is treated as one: the record is
    flagged `unverified-inference` with the supplied value named, the
    provenance is the model's, and no registry identifier comes with it — a
    registry match refused on region stays refused, only its spelling of the
    record's own name is taken.

    Name 1 only, and only while Name 1 still holds what the record supplied:
    a name a registry or a page wrote is not overruled by a refused one.
    Department lines are never promoted.
    """
    if not result.pop("_promote_completed_name", False):
        return
    shipped = str(result.get("name1_enriched") or "").strip()
    if not shipped:
        return
    _log = getattr(result, "provenance", None)
    if isinstance(_log, list):
        _log = log_from_dicts(_log)
    _scalar = derived_scalar(_log, "name1_enriched", result) if _log else None
    if not _scalar or _scalar.split(":", 1)[0] != "input":
        return

    def _fold(text: Any) -> str:
        return "".join(ch for ch in str(text or "").casefold() if ch.isalnum())

    context = (result.get("city"), result.get("region"))
    for s in sorted(
        (result.get("_ev_suggestions") or ()),
        key=lambda s: (s["rank"], s["seq"]),
    ):
        if s.get("field") != "name1" or s.get("reason") in _NEVER_PROMOTED:
            continue
        value = smart_title_case(s["value"]) or s["value"]
        # Punctuation and case alone are the output rules' business.
        if _fold(value) == _fold(shipped):
            continue
        if not is_additive_completion(shipped, value, context):
            continue
        _write(
            result,
            "name1_enriched",
            value,
            llm_evidence(
                ("llm_grounded",),
                tier=3,
                prompt_version="suggestion-promoted",
                deployment=str(s.get("lane") or ""),
                rule_id="suggestion:completed-name-promoted",
                extra={
                    "input_value": shipped,
                    "lane": s.get("lane"),
                    "refused_as": s.get("reason"),
                },
            ),
        )
        # The flag layer reads these, and all of them were settled for the
        # name this replaces. `undecidable` is the verdict that always
        # raises `unverified-inference`, which is the standing this has.
        result["name1_changed"] = True
        result.setdefault("_ev_name_verdict", {})["name1"] = VERDICT_UNDECIDABLE
        result.setdefault("_ev_name_was", {})["name1"] = str(
            result.get("name1_original") or shipped
        )
        _repairs = result.get("_ev_pure_repair")
        if _repairs:
            _repairs.discard("name1")
        _unchanged = result.get("_ev_low_conf_unchanged")
        if _unchanged:
            _unchanged.discard("name1")
        if result.get("unchanged_name1_state"):
            result["unchanged_name1_state"] = None
        logger.info(
            {
                "record_id": result.get("record_id"),
                "step": "suggestion_promoted",
                "was": shipped,
                "written": value,
                "lane": s.get("lane"),
                "refused_as": s.get("reason"),
            }
        )
        return


def _note_suggestion(
    result: Any,
    *,
    field: str,
    value: Any,
    lane: str,
    reason: str,
) -> None:
    """Record a name this record's pipeline proposed and did not write.

    Collected at the refusal sites that already exist, and nowhere else: this
    makes no judgement of its own, it reports one that was already made. The
    value is NEVER written to a name column and carries no provenance — it is
    steward-facing text, so that a reviewer confirming a flagged row is handed
    what the pipeline refused instead of having to research it.
    """
    if not value or not str(value).strip():
        return
    if reason not in _IDENTITY_REFUSALS:
        return
    result.setdefault("_ev_suggestions", []).append(
        {
            "field": field,
            "value": str(value).strip(),
            "lane": lane,
            "reason": reason,
            "rank": _SUGGESTION_RANK.get(lane, 3),
            "seq": len(result.get("_ev_suggestions") or ()),
        }
    )


#: A trailing site qualifier: "X at Y", "X - Y", "X, Y". The head is what a
#: registry indexes; the tail names which of that organisation's sites the
#: record is about, and no registry publishes it as part of the name.
#: A head made only of these is not a name — refusing it is what stops a
#: one-word or article-only query from colliding with everything in ROR.
_STOPWORD_HEAD_TOKENS: frozenset[str] = frozenset(
    {
        "of",
        "and",
        "for",
        "the",
        "in",
        "at",
        "a",
        "an",
        "&",
    }
)


#: Legal forms, lowercased and stripped of punctuation. A tail that is one of
#: these is not a site — see `_site_qualifier_head`.
_LEGAL_TAILS: frozenset[str] = frozenset(t.strip().strip(".,").lower() for t in LEGAL_SUFFIXES)


#: Legal forms that are also ordinary words or abbreviations in a unit name —
#: "Dept of Ag Economics", "Facilities SE". Read as a legal form only when
#: another legal form stands before them ("GmbH & Co. KG").
_AMBIGUOUS_LEGAL_TAILS: frozenset[str] = frozenset({"ag", "sa", "se", "ab", "kg"})


def _names_a_legal_entity(value: str | None) -> bool:
    """True when *value* ends in a legal form or carries a DBA marker.

    "Billerud Quinnesec LLC", "Flagship Pioneering Co", "DBA Microsemi
    Lowell". A value like that names a company — a subsidiary, a trading
    name, the rest of Name 1 — not a unit of the organisation, so it has no
    department web home. Trailing only: a legal form is a suffix.
    """
    if not value or not value.strip():
        return False
    if dba_payload(value) is not None:
        return True
    tokens = [t.strip(".,;:()").lower() for t in value.split() if t.strip(".,;:()&")]
    if not tokens:
        return False
    last = tokens[-1]
    if last in _LEGAL_TAILS and last not in _AMBIGUOUS_LEGAL_TAILS:
        return True
    return last in _AMBIGUOUS_LEGAL_TAILS and len(tokens) >= 2 and tokens[-2] in _LEGAL_TAILS


_SITE_QUALIFIER_RE = re.compile(
    r"^(?P<head>.+?)\s*(?:\s+at\s+|\s+[-\u2013\u2014]\s+|,\s*)(?P<tail>\S.*)$",
    re.IGNORECASE,
)


def _site_qualifier_head(name: str | None) -> str | None:
    """The head of a site-qualified name, or None.

    "UCSF Health at Mission Bay" -> "UCSF Health". A qualifier defeats the
    LOOKUP, not the identity: ROR indexes the organisation, not the building,
    so the full string misses and the head resolves.

    Returns None where stripping would not leave something worth querying —
    a single token, or a run of stopwords — because a one-word head is exactly
    the query that collides with everything.
    """
    if not name or not str(name).strip():
        return None
    m = _SITE_QUALIFIER_RE.match(str(name).strip())
    if not m:
        return None
    head = m.group("head").strip(" ,;-")
    if not m.group("tail").strip():
        return None
    tokens = [t for t in re.split(r"\s+", head) if t]
    if len(tokens) < 2:
        return None
    if all(t.lower() in _STOPWORD_HEAD_TOKENS for t in tokens):
        return None
    # "Belharra Therapeutics, Inc." is not a site-qualified name — the tail is
    # a LEGAL FORM, and stripping it would re-query the same organisation
    # under a shorter name the ladder already normalises for itself. Only the
    # comma shape needs this: nobody writes "Acme at Inc".
    tail = m.group("tail").strip().strip(".,")
    if tail.lower() in _LEGAL_TAILS:
        return None
    return head
