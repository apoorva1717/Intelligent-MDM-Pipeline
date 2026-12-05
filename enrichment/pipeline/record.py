"""The result record: its blank form, the batch settings on it, and the single field write."""

from __future__ import annotations

from typing import Any

from api.models.enrichment import EnrichmentRecord
from enrichment.names import dept_block
from enrichment.names.name_slots import DEPT_ENRICHED_FIELDS, NAME_SLOTS
from enrichment.output.provenance import EnrichedRecord, Evidence


def _init_result(record: EnrichmentRecord) -> EnrichedRecord:
    """Create a blank result record with originals populated.

    The six Phase 1 scoped fields (``name1_enriched``, ``name2_enriched``,
    ``domain``, ``record_type``, ``ror_id``, ``lei_id``) are seeded empty and
    are write-locked from here on: the only way any of them takes a value is
    ``result.write(field, value, evidence)``. Seeding is not writing — an empty
    field asserts nothing and so has nothing to attribute.
    """
    # Map the legacy single 'street' input into street1 if street1 is blank.
    street1_original = record.street1 or record.street
    return EnrichedRecord.initialise(
        {
            "record_id": record.record_id,
            # SAP master-data columns carried through verbatim (not enriched).
            "ecc_customer_number": record.ecc_customer_number,
            "central_deletion_flag": record.central_deletion_flag,
            "comments": record.comments,
            "account_group": record.account_group,
            "company_code": record.company_code,
            "sales_organization": record.sales_organization,
            "distribution_channel": record.distribution_channel,
            "division": record.division,
            "country_region_key": record.country_region_key,
            "postal_code": record.postal_code,
            "city": record.city,
            "region": record.region,
            "language_key": record.language_key,
            "reconciliation_acct": record.reconciliation_acct,
            "tax_jurisdiction": record.tax_jurisdiction,
            "central_delivery_block": record.central_delivery_block,
            "delivery_priority": record.delivery_priority,
            "shipping_conditions": record.shipping_conditions,
            "delivering_plant": record.delivering_plant,
            "created_on": record.created_on,
            "created_by": record.created_by,
            "vat_registration_no": record.vat_registration_no,
            "terms_of_payment": record.terms_of_payment_contact,
            **{f"{slot}_original": getattr(record, slot, None) for slot in NAME_SLOTS},
            **{f"{slot}_enriched": None for slot in NAME_SLOTS},
            **{f"{slot}_changed": False for slot in NAME_SLOTS},
            # Both derived in finalise(), from enriched values only. The input's
            # own Search Term 1/2 are deliberately not carried here: they are
            # pre-enrichment customer text and must not survive into the output
            # of a record whose names we just corrected.
            "search_term_1": None,
            "search_term_2": None,
            "department_domain": None,
            # Internal carrier — populated when ROR returns an acronym variant.
            # Stripped out in finalise() so it doesn't leak into the response.
            "_ror_acronym": None,
            "care_of_original": record.care_of,
            "care_of_enriched": None,
            "care_of_changed": False,
            "contact_original": record.contact,
            "contact_enriched": None,
            "contact_changed": False,
            "email_original": record.email,
            "email_enriched": None,
            "email_changed": False,
            "street1_original": street1_original,
            "street1_changed": False,
            # Passed through verbatim — enrichment never alters the house number.
            "house_number": record.house_number,
            "street2_original": record.street2,
            "street2_changed": False,
            "street3_original": record.street3,
            "street3_changed": False,
            "street4_original": record.street4,
            "street4_changed": False,
            "street5_original": record.street5,
            "street5_changed": False,
            # Address Stage 1 outputs — populated by _run_address_stage.
            "street_cleaned": None,
            "street_2_cleaned": None,
            "street_3_cleaned": None,
            "street_4_cleaned": None,
            "street_5_cleaned": None,
            "suite": None,
            "building": None,
            "floor": None,
            "room": None,
            "unit": None,
            "mail_stop": None,
            "po_box_extracted": None,
            "unloading_point": None,
            "mail_code": None,
            "unclear_address_info": None,
            "address_issues": [],
            "record_type": "unknown",
            # Provisional type. Drives branch selection and tier gating during the
            # run; internal only, never serialised. The final `record_type` is
            # decided once in finalise() by enrichment.names.classifier — see the module
            # docstring there for why the two cannot be the same value.
            "routing_type": "unknown",
            "tier_used": 1,
            "tier2_mode": None,
            "confidence": "none",
            "source": "none",
            "ror_id": None,
            "lei_id": None,
            "source_url": None,
            "domain": None,
            "website_url": None,
            "contact_used": False,
            "name2_match_result": "not_applicable",
            "use_cases_triggered": [],
            # Written once, by enrichment.output.flags.compute_flags, at the end of
            # finalise. No tier touches them; tiers leave `_ev_*` evidence behind
            # and finalisation decides what it means.
            "flag_for_review": False,
            "flag_codes": [],
            "flagged_fields": [],
            "flag_reason": None,
            "enrichment_status": "failed",
            "duration_ms": 0,
            "error": None,
        }
    )


def _settings_for(result: dict[str, Any]) -> Any:
    """The batch Settings, stashed on the result by the orchestrator.

    `_write_registry_name` is a module function with no orchestrator in hand,
    and the gate needs to know which acceptance policy is in force. Returns
    None when absent, which the gate reads as the default (authoritative).
    """
    return result.get("_settings")


#: Which producer means which origin, for `_slot_origin`. Read off the
#: evidence the write already carries, so the origin cannot disagree with the
#: provenance log — the two are derived from one fact.
_ORIGIN_BY_PRODUCER: dict[str, str] = {
    "ror": dept_block.ORIGIN_REGISTRY,
    "gleif": dept_block.ORIGIN_REGISTRY,
    "wikidata": dept_block.ORIGIN_REGISTRY,
    "grounded": dept_block.ORIGIN_GROUNDED,
    "input": dept_block.ORIGIN_INPUT,
    "batch_consensus": dept_block.ORIGIN_INPUT,
}


def _origin_for(evidence: Evidence) -> str | None:
    """The `dept_block` origin this write establishes, or None to leave it.

    None for a TRANSFORM: casing, abbreviation expansion and the packing rules
    reshape or relocate a value, they do not produce one, and the origin
    follows the VALUE. A transform that moves a value between slots moves its
    origin with it explicitly (see the dedup/pack and unit-ordering passes);
    one that restyles a value in place leaves the origin alone.
    """
    if evidence.kind == "transform":
        return None
    chain = tuple(evidence.producer_chain or ())
    for producer in reversed(chain):
        if producer in _ORIGIN_BY_PRODUCER:
            return _ORIGIN_BY_PRODUCER[producer]
        if producer.startswith("llm"):
            return dept_block.ORIGIN_LLM
    rule = str(evidence.rule_id or "")
    if rule.startswith("grounded:"):
        return dept_block.ORIGIN_GROUNDED
    if rule.startswith("preprocess:"):
        # The three preprocess origins are distinguished by the slot markers
        # preprocess itself records; `_slot_origin_from_preprocess` resolves
        # them. A bare `preprocess:` write that reaches here without one is a
        # value the record supplied and preprocessing rewrote in place.
        return dept_block.ORIGIN_INPUT
    return dept_block.ORIGIN_INPUT


#: Origins that mean the slot's value was RELOCATED into it — the record put
#: it somewhere else, or in another slot, and preprocessing moved it here.
_RELOCATED_ORIGINS: frozenset[str] = frozenset(
    {
        dept_block.ORIGIN_STREET,
        dept_block.ORIGIN_SPLIT,
        dept_block.ORIGIN_MOVED,
    }
)


def _stated_name(result: Any, slot: str) -> str | None:
    """What the RECORD states for *slot*, after a UC 0 merge.

    `{slot}_original` is the SAP column, and on a merged record that is a
    FRAGMENT of the name — `_init_result` runs before the merge on purpose, so
    the `*_changed` flags and the response's original columns keep reporting
    what SAP supplied. The identity question is a different one: 13044976
    supplied "University of Texas" / "Health Science Center" / "Central
    Receiving", UC 0 merged the first two into the name the record actually
    states, and everything that read `name1_original` afterwards saw only
    "University of Texas". ROR's 0.98 "The University of Texas at San Antonio
    Health Science Center" was refused as a DIFFERENT ENTITY against half a
    name, and the refusal path then restored that same half — so "Health
    Science Center", consumed out of Name 2 by the merge, shipped nowhere.
    Silently: the repack's overflow flag fires when a piece has no slot left,
    and this content was gone before there was anything to place.

    So: the merged value where the block was merged, the column otherwise.
    Empty for every record that arrived intact.
    """
    merged = (result.get("_uc0_merged") or {}).get("names") or {}
    value = merged.get(slot) or result.get(f"{slot}_original")
    return str(value).strip() if value and str(value).strip() else None


def _comparison_incumbent(result: Any, slot: str) -> str | None:
    """What an identity comparison for *slot* should be judged against.

    Normally the SUPPLIED text: a candidate is a rewrite of what the record
    said, and the record's own words are what it must be reconciled with.

    Not so for a RELOCATED slot. Record 13336873 supplied
    "ALLEGIANCE HEALTH" in both Name 1 and Name 2; UC 12 deleted the Name 2
    duplicate, the street router refilled the slot with "W A FOOTE MEM
    HOSPITAL" from Street 2, and the gate then judged the grounded lane's
    "W.A. Foote Memorial Hospital" against the deleted duplicate — a value the
    slot no longer held and that had been removed precisely because it was not
    this slot's content. The verdict was `different_entity`, and it was right
    about the two strings and wrong about the question.

    `_slot_origin` is what tells the two cases apart, which is the reason it
    was built. Origins `input` and anything preprocessing rewrote in place
    keep the supplied text exactly as before.
    """
    origin = (result.get("_slot_origin") or {}).get(slot)
    if origin in _RELOCATED_ORIGINS:
        held = result.get(f"{slot}_enriched")
        if held and str(held).strip():
            return str(held)
    return _slot_input_value(result, slot)


def _write(result: Any, field: str, value: Any, evidence: Evidence) -> None:
    """Write one field, attributing it when the field is in Phase 1 scope.

    A single funnel so the tier code reads the same whichever field it is
    writing. Scoped fields go through ``EnrichedRecord.write`` and raise
    without evidence; the name slots below Name 2 are out of Phase 1 scope and
    are written directly, which is the one line that changes when the scope is
    extended.

    It is also where `_slot_origin` is kept. The department block has 27 write
    sites — 26 `_write`/`transform` calls and one direct assignment — and a
    hand-maintained list of them is a list that goes stale. Recording the
    origin HERE makes completeness structural: a new lane that writes a
    department slot records its origin by construction, and one that bypasses
    the funnel is the single exception, called out where it happens.
    """
    incumbent = result.get(field) if field in DEPT_ENRICHED_FIELDS else None
    result.write(field, value, evidence)
    if field in DEPT_ENRICHED_FIELDS:
        origin = _origin_for(evidence)
        # THE ORIGIN INVARIANT: an origin may change only when the VALUE
        # changes.
        #
        # `_origin_for` answers "who performed this write". For a write that
        # changes nothing those are different questions — the writer is Tier 2,
        # the value still came from wherever it came from — and a passthrough
        # that declares `producer="input"` was overwriting the record of where
        # the value came from with a claim about who last touched it.
        #
        # Measured: seven records lost `relocated-unverified` this way, five of
        # them dropping out of review entirely, with their Name 2 byte-
        # identical on both sides (13333471, 13335858, 13140896, 13333600,
        # 13335245, 13335676, 13340639). The doubt was not answered — the fact
        # it was derived from was destroyed.
        #
        # A transform already expresses this ("the origin follows the VALUE",
        # `_origin_for`); this makes the same guarantee hold for any writer,
        # so a lane that passes a value through cannot silently re-attribute
        # it however it declares itself.
        if origin is not None and not _same_value_folded(value, incumbent):
            result.setdefault("_slot_origin", {})[field[: -len("_enriched")]] = origin


def _same_value_folded(a: Any, b: Any) -> bool:
    """True when two slot values are the same value written twice.

    Whitespace runs and case only — deliberately NOT `normalize_key`, which
    folds legal forms and would read "Delta Analytical Inc" and "Delta
    Analytical LLC" as one value (`batch_consensus._name_parts` records why
    that equivalence must not decide identity). Two values that differ by a
    period or a comma ARE different values here, and rightly re-attribute:
    "Emerson Climate Technologies, Inc" -> "... Inc." is a real edit.
    """
    if a is None or b is None:
        return a is None and b is None
    return " ".join(str(a).split()).casefold() == " ".join(str(b).split()).casefold()


def _slot_input_value(result: Any, slot: str) -> str | None:
    """What the RECORD states for *slot* — the raw SAP value, or the value
    preprocessing moved there out of another input field.

    `{slot}_original` alone is not that question. Preprocessing routes input
    content between slots: the unit split out of a parent-org Name 1 ("USDA -
    Kerrville MLRA Office" → Name 1 "United States Department of Agriculture",
    Name 2 "Kerrville MLRA Office") and a name the street routers lifted out of
    an address line both land in a slot whose `_original` is blank. The value
    is still the record's own — nothing inferred it — so the two rules that ask
    "was this slot blank in the input?" must see it: Tier 3's subject guard,
    which only protects a POPULATED slot, and finalise §6c, which drops an
    uncertain Tier 3 answer written INTO a blank one. Reading `_original` there
    let Tier 3 replace "Kerrville MLRA Office" with "Natural Resources
    Conservation Service" and §6c then drop that as invented — and the
    department passthrough restores `_original`, which is blank, so the office
    the record named shipped nowhere at all.

    Returns None when the slot genuinely carries no input value.
    """
    orig = result.get(f"{slot}_original")
    if orig and str(orig).strip():
        return str(orig).strip()
    placed = (result.get("_preprocess_populated") or {}).get(slot)
    if placed and str(placed).strip():
        return str(placed).strip()
    return None
