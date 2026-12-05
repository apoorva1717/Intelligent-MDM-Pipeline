"""Address step 4: LLM classification of residual address text."""

from __future__ import annotations

import logging
import re

from clients.llm.openai_client import OpenAIClient
from enrichment.address.address_result import AddressResult
from enrichment.address.cross_field import _looks_like_street
from enrichment.prompts import ADDRESS_RESIDUAL_SYSTEM_PROMPT, ADDRESS_RESIDUAL_USER_PROMPT_TEMPLATE

logger = logging.getLogger(__name__)

_RESIDUAL_CONFIDENCE_THRESHOLD = 0.85


async def _classify_residual(
    value: str,
    name1: str | None,
    street: str | None,
    city: str | None,
    country: str | None,
    llm_client: OpenAIClient,
) -> tuple[str | None, float]:
    """Return ``(classification, confidence)`` or ``(None, 0.0)`` on error."""
    prompt = ADDRESS_RESIDUAL_USER_PROMPT_TEMPLATE.format(
        value=value,
        name1=name1 or "",
        street=street or "",
        city=city or "",
        country=country or "",
    )
    try:
        extraction = await llm_client.extract_json(
            ADDRESS_RESIDUAL_SYSTEM_PROMPT,
            prompt,
            max_tokens=200,
        )
    except Exception as exc:  # noqa: BLE001
        logger.info("Address residual LLM call failed: %s", exc)
        return None, 0.0
    cls = extraction.get("classification")
    raw_conf = extraction.get("confidence")
    try:
        conf = float(raw_conf) if raw_conf is not None else 0.0
    except (TypeError, ValueError):
        conf = 0.0
    if not isinstance(cls, str):
        return None, conf
    return cls.strip().upper(), conf


def _looks_unambiguous(value: str | None) -> bool:
    """A residual is unambiguous (no LLM needed) when it already looks
    like a street address: contains a house number AND a street-type
    word."""
    return _looks_like_street(value)


def residual_memo_key(value: str | None) -> str:
    """The key one street-line leftover is remembered under: its text, with
    case and spacing ignored."""
    return re.sub(r"\s+", " ", str(value or "").strip()).lower()


def _residual_may_relocate(value: str | None) -> bool:
    """False when a residual must NOT be moved out of a street slot into a
    name slot.

    A name slot holds what a body is CALLED. A residual carrying a digit is
    carrying an address token — a house number, a building number, a room, a
    bare desk code — and those identify a PLACE. "1 Frick Chemistry" is a
    building at 120 Washington Road; "Department of Chemistry" is the unit.
    The first is not a worse spelling of the second, and Name 3 is not where
    it goes.

    The classifier is not wrong about these values in the sense it is asked
    about: they DO name a department, somewhere inside them. It is the
    RELOCATION that is wrong, because the value it would move is a street
    line with a department's name in it, not a department. So the test is on
    the value, at the two sites that relocate, and the classifier is left
    exactly as it is — the same shape as the MAIL_CODE fix (`f3f5dd7`), where
    the label was allowed to stand and only the placement was withdrawn.

    Six rows across S1-S5 + dedup_STRESS_200_v1 shipped a name slot holding a
    digit-bearing street residual at origin `preprocess:street`, on five
    distinct shapes:

        1 Frick Chemistry              leading house number      (13225557)
        3400 Biological Sciences III   leading building number   (13349146)
        Lot 20 Princeton Neuroscience  marker + number + name    (13337493)
        NPIC 203                       name + trailing number    (13147518)
        CHIEF SUPP SVC 90              name + trailing number    (13335915)
        Rm Calibr 125                  room marker + number      (13336447)

    A digit is the whole test, deliberately. Every narrower rule considered —
    leading-number only, bare-trailing-token only, a marker list — admits at
    least one of the six, and a name slot has no legitimate use for a digit
    that arrived out of a street line: the department names the pipeline is
    built to produce ("Department of Chemistry") carry none. A digit-free
    residual is untouched and still relocates, which is what keeps this from
    being a blanket ban on the DEPARTMENT branch.

    A blank value is not relocatable either — there is nothing to move.

    A/B over S1-S5 + dedup_STRESS_200_v1 (CACHE_FROZEN), same-code control
    first, `retrieved_at` wall-clock flake subtracted (64 cells): 683 records
    compared, 6 changed — exactly the six above, no more and no fewer. Zero
    change to Building, Room, Suite, Mail Code, Mail Stop, Floor, Unit, PO
    Box, Unloading Point, House Number or Name 1. No digit-free name value
    moved.

    Three consequences to expect in a diff, all intended:

      * THE STREET SLOT CHANGES, and that is the fix, not collateral. A
        declined value stays where the record put it, so Street 2 goes from
        blank (the control deleted it) to holding the value. On 13336447 it
        goes 'Rm Calibr' -> 'Rm Calibr 125': the control relocated the whole
        residual and then `uc9:address-in-name-extracted` pulled 'Rm Calibr'
        back out to the street, stranding a bare '125' in Name 2. One whole
        value in one slot now, instead of two half-values in two.
      * `relocated-unverified` / G6-CONFIRM-001, the `input:low` provenance
        and the derived Search Term 2 drop away WITH the value on the two
        rows that carried them (13337493, 13335915) — the origin invariant
        working: provenance leaves with the value it described. 13337493
        leaves review entirely (`flag_for_review` True -> False), correctly:
        there is no longer a relocated value to confirm.
      * G1-ADDR-011 stops firing on all six. It reports a department label
        taken OUT of a street field; nothing is taken out any more. The
        shipped Issues column is byte-identical on all six rows either way —
        the code is raw-side (`issue_detection.py`) and never reached it.
    """
    if not value or not str(value).strip():
        return False
    return not any(char.isdigit() for char in str(value))


async def _apply_residual_llm(
    res: AddressResult,
    secondary: dict[str, str | None],
    name1: str | None,
    street: str | None,
    city: str | None,
    country: str | None,
    llm_client: OpenAIClient | None,
    residual_memo: dict[str, tuple[str, float]] | None = None,
) -> dict[str, str | None]:
    """Run residual classification on whatever remains in the secondary
    street slots (street_2 … street_5) after extraction. ``secondary``
    maps slot name → value; returns the same dict, possibly mutated
    (a slot reclassified as department/mail-code/logistics is blanked).

    ``residual_memo`` (leftover text -> answer) lets a caller that runs the
    stage twice on one record ask about each leftover once: an answer found
    in it is used as it stands, and a new answer is added to it. ``None``
    (the default) asks every time, as before."""
    if llm_client is None:
        return secondary

    for slot_name, current in list(secondary.items()):
        if not current or not current.strip():
            continue
        if _looks_unambiguous(current):
            continue
        memo_key = residual_memo_key(current)
        if residual_memo is not None and memo_key in residual_memo:
            cls, conf = residual_memo[memo_key]
        else:
            cls, conf = await _classify_residual(
                current,
                name1,
                street,
                city,
                country,
                llm_client,
            )
            if residual_memo is not None and cls is not None:
                residual_memo[memo_key] = (cls, conf)
        if cls is None:
            res.issue("G1-ADDR-009")
            continue
        if conf < _RESIDUAL_CONFIDENCE_THRESHOLD:
            res.issue("G1-ADDR-009")
            continue

        if cls == "DEPARTMENT":
            # A residual carrying a digit is a street line, not a unit name.
            # Declined BEFORE the flag and before the clear, in that order and
            # for two separate reasons:
            #
            #   * before `res.issue` — G1-ADDR-011 says "department label in a
            #     street field", and it is the steward's cue that the value
            #     was taken out of the street block. Raising it on a value
            #     that stays put reports a move that did not happen.
            #   * before `secondary[slot_name] = None` — this is the same trap
            #     the MAIL_CODE branch below documents. Blanking the slot
            #     while declining the write does not decline anything; it
            #     deletes the value. Declining means the value STAYS where the
            #     record put it, so the reject has to precede the clear.
            #
            # `_reduce_primary_street` and `_extract_care_of` reach the
            # addendum by their own deterministic routes; the fallback in
            # `merge_into_result` is where those are caught.
            if not _residual_may_relocate(current):
                continue
            res.issue("G1-ADDR-011")
            if res.department_addendum is None:
                res.department_addendum = current.strip()
            secondary[slot_name] = None
        elif cls == "PERSON_NAME":
            res.issue("G1-CROSS-003")
        elif cls == "ORG_NAME":
            res.issue("G1-CROSS-002")
        elif cls == "MAIL_CODE":
            # DETECT-ONLY. The label may flag; it may not move.
            #
            # `_extract_mail_code` is the deterministic owner of Mail Code and
            # it already ran on this slot and DECLINED the value. Letting the
            # classifier then perform the placement is the model inventing a
            # field assignment behind a rule that said no — "Dow 268" (a
            # building and a room) was taken into Mail Code at 0.95 on row
            # 13185613, and "Acct No. 44157", "AP" and "Mary Moody Northern
            # CODE:" the same way. 31 rows across S1-S5 + dedup_STRESS_200_v1
            # had a Mail Code no deterministic rule would produce.
            #
            # This also closes a silent data loss: the branch used to blank
            # `secondary[slot_name]` even when `res.mail_code` was ALREADY set
            # — the guard was only on the write, not on the clear — so a
            # second labelled value was deleted outright rather than declined.
            # Two records in the evaluation set were losing content this way:
            # S4 13363820 (Mail Code already `MS1800`, `.262` deleted) and
            # S5 13336204 (already `FM4819`, `325 MDG SGSL` deleted). They are
            # invisible to a scan that looks for classifier-sourced Mail Code
            # output, because they never produced any. Leaving the slot alone
            # is what fixes them. Do NOT "re-optimise" the clear back in.
            #
            # The value stays where the record put it. No code is raised: a
            # bare-digit building/room shape was measured as a flag that is
            # right once in six and would fire on five rows outside this
            # population, so it was dropped rather than shipped (RUNS.md).
            #
            # Two consequences a later diff reader will meet, both expected:
            #
            #   * A returning value LEFT-PACKS. Where Street 1 was empty it
            #     lands there, not in Street 2-5 — existing, documented
            #     behaviour (nothing is overwritten; the pack only fills
            #     blanks). 5 rows in the gate run. Not a regression.
            #   * A returning value is CASED. Street slots go through
            #     `_CASE_TEXT_FIELDS`; `mail_code` does not, so "FCDD-GVS-ES"
            #     comes back "FCDD-GVS-Es". That is the caser's existing
            #     treatment of every street value — a value that reached
            #     Street 2 without ever meeting the classifier is cased
            #     identically today — so it is this branch EXPOSING a general
            #     weakness, not introducing one. Tracked in RUNS.md.
            pass
        elif cls == "LOGISTICS":
            if not res.unloading_point:
                res.unloading_point = current.strip()
            secondary[slot_name] = None
        elif cls == "STREET_ADDRESS":
            pass
        elif cls == "UNCLEAR":
            res.issue("G1-ADDR-009")
            if not res.unclear_address_info:
                res.unclear_address_info = current.strip()
        else:
            res.issue("G1-ADDR-009")

    return secondary
