"""Locked name lines: what the rules have settled and no model may change.

The pipeline's rules run before any model is asked. Some of them settle a name
line completely: "Accounts Payable" in Name 2 is the canonical spelling of
that desk and stays where it is; a "DBA ..." line is the record's own declared
trading name; a line a registry wrote is the registry's.

A model that is shown the whole record can still form an opinion about such a
line ("this is an attention line, move it to Care Of"). That opinion must not
reach the record. So the rule is enforced in code, twice:

* a locked line is shown to the model as context and is never offered to it
  as a line to judge (``enrichment.pipeline.sol_resolver`` builds the prompt from
  :func:`open_lines`);
* whatever the model answers about a locked line is dropped before it is
  applied (:func:`is_locked` is checked again at the point of the write).

This module only reads. It adds no rule of its own: every lock is an existing
rule's verdict, asked through that rule's own function, so the locks and the
rules cannot drift apart.
"""

from __future__ import annotations

import re
from typing import Any
from collections.abc import Mapping

from enrichment.names.rules.dba import dba_payload
from enrichment.web.search_terms import has_no_canonical_form
from enrichment.names.name_slots import DEPT_SLOTS

#: A back-office desk or a phrase that names no unit ("Accounts Payable",
#: "Office of Purchasing", "Central Warehouse"). It has no canonical form.
LOCK_ADMIN_DESK = "admin_desk"
#: A "doing business as" line: the record's declared trading name.
LOCK_DBA = "dba"
#: A registry wrote the line (a ROR child match).
LOCK_REGISTRY = "registry"

#: A line that opens with a word saying it is a unit of the organisation.
#: The rules can tell what such a line is without asking anyone: it is a
#: department, and the department lanes look up its official name.
_UNIT_HEAD_RE = re.compile(
    r"^\s*(?:the\s+)?(?:dep(?:ar)?t(?:ment)?\.?|div(?:ision)?\.?|school|college|"
    r"faculty|institut(?:e)?|inst\.?|cent(?:er|re)|ctr\.?|lab(?:oratory|oratories|s)?\.?|"
    r"office|section|branch|bureau|unit|program(?:me)?)\s+(?:of|for|f(?:ue|ü)r)\b",
    re.IGNORECASE,
)
#: ...or ends with one ("Chemistry Department", "Materials Sciences Div").
_UNIT_TAIL_RE = re.compile(
    r"\b(?:department|dept\.?|division|div\.?|faculty|laborator(?:y|ies)|labs?)\s*$",
    re.IGNORECASE,
)


def lock_reason(
    slot: str,
    value: str | None,
    result: Mapping[str, Any] | None = None,
) -> str | None:
    """Why the line in *slot* is locked, or None when it is open.

    *result* is the record's working result dict; it carries which slots a
    registry wrote and which hold a DBA value. Without it only the value's
    own shape is judged.
    """
    if not value or not str(value).strip():
        return None
    text = str(value).strip()
    result = result or {}
    if slot in (result.get("_registry_name_fields") or ()):
        return LOCK_REGISTRY
    if slot in (result.get("_dba_values") or {}) or dba_payload(text) is not None:
        return LOCK_DBA
    if slot in DEPT_SLOTS and has_no_canonical_form(text, result if result else None):
        return LOCK_ADMIN_DESK
    return None


def is_locked(
    slot: str,
    value: str | None,
    result: Mapping[str, Any] | None = None,
) -> bool:
    return lock_reason(slot, value, result) is not None


def locked_lines(
    values: Mapping[str, str | None],
    result: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """``slot -> reason`` for every department line the rules have settled."""
    out: dict[str, str] = {}
    for slot in DEPT_SLOTS:
        reason = lock_reason(slot, values.get(slot), result)
        if reason:
            out[slot] = reason
    return out


def reads_as_unit(value: str | None) -> bool:
    """True when the rules can already tell that *value* names a unit of the
    organisation ("Dept of Chemistry", "School of Medicine", "Genetics
    Department"). Such a line needs no model to say what kind of line it is."""
    if not value or not str(value).strip():
        return False
    text = str(value).strip()
    return bool(_UNIT_HEAD_RE.search(text) or _UNIT_TAIL_RE.search(text))


def open_lines(
    values: Mapping[str, str | None],
    result: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """``slot -> value`` for the department lines a model may be asked about:
    filled, not locked, and not already recognisable as a unit by rule."""
    out: dict[str, str] = {}
    # A line the address stage already classed as a department when it took
    # it out of a street line. That question has been answered; the line goes
    # to the department lanes and is not asked about a second time.
    from_street = (result or {}).get("_street_dept_early") or {}
    for slot in DEPT_SLOTS:
        value = values.get(slot)
        if not value or not str(value).strip():
            continue
        if is_locked(slot, value, result) or reads_as_unit(value):
            continue
        placed = from_street.get(slot)
        if placed and str(placed).strip().lower() == str(value).strip().lower():
            continue
        out[slot] = str(value).strip()
    return out
