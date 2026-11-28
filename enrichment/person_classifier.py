"""Is a titled name-block value a person or an organisation?

A value that opens with a title — "Dr. Jane Whitfield", "Ms Laura Pennington"
— used to be moved to Contact on the pattern alone. The same pattern is the
shape of "Dr. Maisch GmbH" and "MS Technologies Inc", and those lost their
Name 1.

Two steps, in this order:

1. ``preprocess._names_an_organisation`` — a legal form or an organisation
   word settles it without a call.
2. The helper model (``ENRICHMENT_HELPER_MODEL``, reasoning "none", at most
   150 output tokens) for what the rule cannot decide: "Dr. Brenner
   Analytik", "MS Bioanalytical".

The classes are the VAT person classifier's (``vat/person_classifier.py``),
with a prompt written for a name-block value from any country rather than for
a German VAT lookup. Only a confident PERSON moves to Contact. A confident
ORGANISATION or PERSON_BUSINESS — a person trading under their own name is
the customer, not a contact — stays where it is. Anything else (below
:data:`MIN_CONFIDENCE`, an unusable answer, a failed call) also stays, and
the record is flagged ``person-unclassified``.
"""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger(__name__)

PERSON = "person"
PERSON_BUSINESS = "person_business"
ORGANISATION = "organisation"
UNSURE = "unsure"

MIN_CONFIDENCE = 0.8
MAX_OUTPUT_TOKENS = 150
EFFORT = "none"
SCHEMA_NAME = "titled_name"

SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False,
    "required": ["class", "confidence", "reason"],
    "properties": {
        "class": {"type": "string", "enum": ["PERSON", "PERSON_BUSINESS", "ORGANISATION"]},
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
    },
}

SYSTEM_PROMPT = (
    "You read one value from the name block of a customer master record and "
    "say whether it names a private person, a person trading under their own "
    "name, or an organisation. Records come from any country. A title such as "
    "Dr., Prof., Mr or Ms does not decide it: many companies carry a founder's "
    "title and name, and MS is also mass spectrometry and Microsoft. You never "
    "look anything up. Return valid JSON only. No markdown."
)

#: Invented records (no customer data), labelled by hand.
EXAMPLES = (
    ("Dr. Jane Whitfield | Department of Chemistry | AUSTIN", "Dr. Jane Whitfield",
     "PERSON", 0.95, "a title, a first name and a surname"),
    ("Northfield University | Prof. Marcus Hale | BOSTON", "Prof. Marcus Hale",
     "PERSON", 0.95, "a professor named below the university"),
    ("Ms Laura Pennington | ORLANDO", "Ms Laura Pennington",
     "PERSON", 0.9, "a salutation and a personal name, nothing else"),
    ("Dr. med. Anna Vogelsang | Family Practice | KIEL", "Dr. med. Anna Vogelsang",
     "PERSON_BUSINESS", 0.9, "a doctor's own practice"),
    ("Prof. Kessler Consulting | ZURICH", "Prof. Kessler Consulting",
     "PERSON_BUSINESS", 0.85, "a person's name with a trade"),
    ("Dr. Brenner Analytik | TUEBINGEN", "Dr. Brenner Analytik",
     "ORGANISATION", 0.9, "a company named after its founder"),
    ("MS Bioanalytical | CLEVELAND", "MS Bioanalytical",
     "ORGANISATION", 0.9, "MS is mass spectrometry here, not a salutation"),
    ("Mr Clean Supply | DAYTON", "Mr Clean Supply",
     "ORGANISATION", 0.9, "a brand name"),
    ("Dr. Hollis | Building 4 | TOLEDO", "Dr. Hollis",
     "PERSON", 0.6, "a title and one name; could be a person or a firm"),
)


def _example(record: str, value: str, cls: str, conf: float, why: str) -> str:
    answer = json.dumps({"class": cls, "confidence": conf, "reason": why})
    return f"Record: {record}\nValue: {value}\nAnswer: {answer}".replace("{", "{{").replace("}", "}}")


USER_PROMPT_TEMPLATE = (
    "class: PERSON (a private person), PERSON_BUSINESS (a person trading under "
    "their own name: a sole trader, a consultant, a doctor's or lawyer's own "
    "practice) or ORGANISATION (a company, a brand, an institute, a "
    "department, or a firm of several people). Classify the Value; the Record "
    "is the name block and city it sits in. confidence: 0 to 1. reason: at "
    "most 15 words.\n\nExamples:\n"
    + "\n\n".join(_example(*e) for e in EXAMPLES)
    + "\n\nRecord: {record}\nValue: {value}\nAnswer:"
)


def record_text(names, city: str | None) -> str:
    parts = [" ".join(str(n).split()) for n in names if n and str(n).strip()]
    return " | ".join([*parts, *([city.strip()] if city and city.strip() else [])])


def verdict_of(answer: Any) -> str:
    """The model's answer as one of the four verdicts; UNSURE when unusable."""
    if not isinstance(answer, dict):
        return UNSURE
    cls = str(answer.get("class") or "").strip().lower()
    if cls not in (PERSON, PERSON_BUSINESS, ORGANISATION):
        return UNSURE
    try:
        confidence = float(answer.get("confidence"))
    except (TypeError, ValueError):
        return UNSURE
    return cls if confidence >= MIN_CONFIDENCE else UNSURE


async def classify_titled_names(
    llm_client: Any,
    candidates: list[str],
    *,
    names,
    city: str | None,
    model: str | None,
) -> dict[str, str]:
    """``value.lower() -> verdict`` for every candidate.

    Every candidate gets an entry: a call that failed is UNSURE, so the caller
    cannot mistake "not asked" for "asked and got nothing".
    """
    out: dict[str, str] = {}
    if not candidates:
        return out
    record = record_text(names, city)
    ask = getattr(llm_client, "classify_json", None)
    for value in candidates:
        user = USER_PROMPT_TEMPLATE.format(record=record, value=value)
        try:
            if ask is not None and model:
                answer = await ask(
                    SYSTEM_PROMPT, user, model=model, schema=SCHEMA,
                    schema_name=SCHEMA_NAME, max_tokens=MAX_OUTPUT_TOKENS,
                    reasoning_effort=EFFORT,
                )
            else:
                answer = await llm_client.extract_json(SYSTEM_PROMPT, user)
        except Exception as exc:  # noqa: BLE001 — no answer is a verdict too
            logger.info("Titled-name classifier failed for %r: %s", value, exc)
            answer = None
        out[value.lower()] = verdict_of(answer)
    return out
