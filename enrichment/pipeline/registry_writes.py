"""Writing a registry's names and domains onto a record, and withdrawing a match the record's region contradicts."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

from enrichment.names import name_gate
from enrichment.names.name_slots import DEPT_SLOTS
from enrichment.names.title_case import acronym_matches_name
from enrichment.output.provenance import (
    FIELD_LABELS,
    NO_SCALE,
    SCOPED_FIELDS,
    Evidence,
    derived_scalar,
    deterministic_evidence,
    registry_evidence,
)
from enrichment.pipeline.record import _comparison_incumbent, _settings_for, _stated_name, _write
from enrichment.pipeline.suggestions import _note_suggestion
from enrichment.registries.registry_match import names_match_verbatim, separator_fold_exact
from enrichment.web.domain_resolver import canonicalise_host, first_email
from enrichment.web.page_corroborator import ACTIONABLE_LOCATION_SCOPES

logger = logging.getLogger(__name__)


def _record_domain_hint(result: dict[str, Any], record: Any = None) -> str | None:
    """The domain the RECORD itself already carries, for Fix C(3).

    One of the two signals allowed to corroborate a collision-prone registry
    name match. Two places it can come from, in order of how much they claim:
    a domain the pipeline has already accepted through the ownership guard,
    and the host of an email address the record supplied. An email host is
    weak evidence of a website but strong evidence of *which organisation this
    record is about*, which is the only question being asked here.
    """
    accepted = (result.get("domain") or "").strip()
    if accepted:
        return accepted
    # The FIRST address: the column can hold more than one (a record stating
    # two invoice addresses keeps both — see `PreprocessResult.add_email`),
    # and `rsplit("@")` over the whole string answers with the last one.
    email = first_email(
        result.get("email_enriched")
        or result.get("email_original")
        or getattr(record, "email", None),
    )
    if not email:
        return None
    host = email.rsplit("@", 1)[-1].strip().lower().rstrip(".")
    return host or None


def _preferred_registry_variant(
    incumbent: str | None,
    display: str,
    variants: Sequence[str] | None,
) -> str:
    """Which of the registry's own names to write — display, or the one the
    record already states.

    A registry publishes several names for one organisation and nominates one
    of them for display. ROR's nomination is a *keyspace* decision, not a
    branding one — it is the string ROR disambiguates its own records by, and
    it is frequently the historical form: ror.org/054962n91 displays "Siemens
    Healthcare (United States)" and carries "Siemens Healthineers", the name
    the company has traded under since 2016, as an alias. A record that says
    "Siemens Healthineers" is not an abbreviation ROR is correcting; it is the
    same organisation named by a name ROR itself publishes, and rewriting it to
    the display form churns a correct value into a stale one.

    So: when *incumbent* matches one of *variants* verbatim (case, punctuation
    and legal form forgiven — :func:`names_match_verbatim`), that variant is
    written instead of *display*. The variant, not the incumbent: the string
    still comes from the registry, so it keeps the registry's spelling and
    casing rather than SAP's shouted input, and the field stays registry-owned
    exactly as before.

    Everything else is unchanged. A name the registry does NOT publish — "Mayo
    Clinic FLA" against ror.org/03zzw1w08 — matches no variant, and the display
    name wins, which is the whole point of the registry name write.

    An ACRONYM variant is never preferred (:func:`_variant_is_acronym`). ROR
    lists "MIT" among the names of ror.org/042nb2s44, so a record saying "MIT"
    matched it verbatim and shipped "MIT" — registry-owned, and so skipped by
    the expansion pass in :func:`finalise` too. An acronym is not a name the
    organisation trades under in the Siemens Healthineers sense; it is the
    abbreviation the registry write exists to spell out.
    """
    if not (incumbent and incumbent.strip()):
        return display
    for variant in variants or ():
        if not (variant and variant.strip()):
            continue
        if _variant_is_acronym(variant, display):
            continue
        if names_match_verbatim(incumbent, variant):
            return variant.strip()
    return display


def _acronym_token(token: str) -> str | None:
    """*token*'s letters when it is written as an acronym ("MIT", "U.C."),
    else None. Registry spelling only: a registry writes words in mixed case,
    so an all-caps token in one of its names is an acronym, not SAP shouting."""
    letters = token.strip(".,;:()").replace(".", "")
    if letters.isalpha() and letters.isupper() and 2 <= len(letters) <= 6:
        return letters
    return None


def _variant_is_acronym(variant: str, display: str) -> bool:
    """Whether registry *variant* abbreviates the organisation rather than
    naming it — an acronym the display name should be written out in place of.

    Two shapes:

    * the whole variant is one acronym ("MIT", "UCSF", "NBS"). Initials are not
      checked: a registry's historical acronym ("NBS" for NIST) spells nothing
      in the current display name and is still an abbreviation;
    * a variant that LEADS WITH or contains an acronym spelling the display
      name out ("UC San Diego", "NIWC Pacific") — the same resolver
      :func:`_registry_unit_acronym` uses. "Siemens Healthineers USA" is not
      one: "USA" spells nothing in "Siemens Healthcare", so that variant is
      still a name the record may keep.

    The display name itself is never an acronym variant — when the registry
    displays "IBM", "IBM" is the name. A false positive here costs little: the
    variant is merely not preferred, and the display name ships, which is the
    Fix 4 default.
    """
    from enrichment.names.name_identity import _tokens, acronym_expansion

    if variant.strip().lower() == display.strip().lower():
        return False
    parts = variant.split()
    # A registry that publishes in capitals ("BAYER AG") says nothing with its
    # case, so a lone capitalised token there needs the spelling check too.
    shouting = display.upper() == display
    if len(parts) == 1 and not shouting:
        return _acronym_token(parts[0]) is not None
    target = _tokens(display)
    for part in parts:
        letters = _acronym_token(part)
        if not letters:
            continue
        if acronym_matches_name(letters, display) or any(
            acronym_expansion(letters.lower(), target, i) >= 2 for i in range(len(target))
        ):
            return True
    return False


def _canonical_short_circuit_enriched(
    result: dict[str, Any],
    record: Any,
) -> bool:
    """Did Tier 2 canonicalisation actually establish a department name?

    The `llm_canonical` / `passthrough` fork of the canonical short-circuit,
    lifted out of :meth:`Orchestrator._return_canonical_short_circuit` so the
    step-16 gate can ask the question BEFORE deciding whether to stop. Two
    readers, one definition: a gate that decided "this would be a passthrough"
    by any other test could disagree with the branch that then labels it.
    """
    return any(
        result.get(f"{f}_enriched") and result.get(f"{f}_enriched") != getattr(record, f)
        for f in DEPT_SLOTS
    )


def _match_was_exact(
    result: dict[str, Any],
    registry: str | None,
    match_tier: str | None,
) -> bool:
    """Whether the registry match rested on the record's own wording.

    Prefers the tier the registry client computed for THIS match, passed in by
    the caller that has the response in hand. The locality-derived fallback
    below is only reachable when no tier was supplied — and it cannot be the
    primary source, because the locality verdict is recorded AFTER the name is
    written, so at write time it is not there yet. That ordering is what let a
    fuzzy ROR match write "Economic Policy Institute" unchecked.
    """
    from enrichment.registries.registry_match import is_exact_tier

    if match_tier:
        return bool(is_exact_tier(match_tier))
    return _registry_match_was_exact(result, registry)


def _registry_match_was_exact(
    result: dict[str, Any],
    registry: str | None,
) -> bool:
    """True when the record stated the registry's name verbatim.

    §2 withholds a FUZZY registry accept from a record with no usable country
    — without one there is nothing to check a same-named entity in another
    jurisdiction against. An exact name match needs no such check, and the
    tier that decides it is the registry client's own
    (:func:`enrichment.registries.registry_match.name_match_tier`), recorded on the
    result. Absent that record the match is treated as exact: this gate exists
    to stop an unverifiable FUZZY adoption, and refusing a match whose tier
    was never recorded would withhold names the pipeline has always written.
    """
    from enrichment.registries.registry_match import is_exact_tier

    for key, name in (
        ("_src_locality_gleif", "GLEIF"),
        ("_src_locality_ror", "ROR"),
    ):
        if registry and name.lower() != str(registry).lower():
            continue
        info = result.get(key)
        if isinstance(info, dict) and info.get("tier"):
            return bool(is_exact_tier(info.get("tier")))
    return True


def _dept_domain_from_registry(
    result: dict[str, Any],
    slot: str,
    proposal: Any,
) -> None:
    """Take the department's own domain from the registry that identified it.

    A unit re-verified as its own registered body comes with the website that
    body publishes, and that IS the department domain — the thing the
    site-restricted probe is trying to discover and frequently cannot reach.
    ROR states `niwcpacific.navy.mil` for the Naval Information Warfare Center
    Pacific; the probe issues one SERP call against `navy.mil`, finds nothing,
    and the column ships empty while the answer sits in the response the lane
    already fetched.

    It also settles `search_term_2` as a side effect, because that chain reads
    a subdomain acronym before it falls back to slicing the unit's name — which
    is what produced "NAVAL INFORMATION" instead of "NIWC".

    Name 2 only, and never over a host the probe already verified:
    `department_domain` is one column and names the unit the record is about.
    """
    if slot != "name2" or not getattr(proposal, "website", None):
        return
    if result.get("department_domain"):
        return
    host = canonicalise_host(proposal.website)
    if not host or host == result.get("domain"):
        return
    acronym = _registry_unit_acronym(
        getattr(proposal, "value", None),
        getattr(proposal, "variants", None),
    )
    if acronym and not result.get("_dept_acronym"):
        result["_dept_acronym"] = acronym

    result["department_domain"] = host
    logger.info(
        {
            "record_id": result.get("record_id"),
            "step": "dept_domain_from_registry",
            "field": slot,
            "registry": getattr(proposal, "registry", None),
            "host": host,
        }
    )


def _registry_unit_acronym(
    official_name: str | None,
    variants: Any,
) -> str | None:
    """The unit's acronym, taken from the names its registry publishes.

    ROR lists every name it holds for an entity. For the Naval Information
    Warfare Center Pacific that is "NIWC Pacific", "SPAWAR", "SSC Pacific" and
    the full form — and only the first is an acronym OF THE CURRENT NAME. The
    others are former identities, and shipping one as this record's handle
    would send a reviewer to the wrong organisation.

    So a variant qualifies only when its leading token spells the official
    name out: N-I-W-C over "Naval Information Warfare Center". That is the
    same acronym resolver the identity verdict uses, asked here for a
    different purpose.
    """
    from enrichment.names.name_identity import _tokens, acronym_expansion

    if not official_name or not variants:
        return None
    target = _tokens(official_name)
    if not target:
        return None
    best: str | None = None
    for variant in variants:
        head = str(variant or "").split()
        if not head:
            continue
        token = head[0].strip(".,")
        if not (token.isupper() and 2 <= len(token) <= 6 and token.isalpha()):
            continue
        if not any(acronym_expansion(token.lower(), target, i) >= 2 for i in range(len(target))):
            continue
        if best is None or len(token) < len(best):
            best = token
    return best


def _write_registry_name(
    result: dict[str, Any],
    field: str,
    value: str | None,
    registry: str,
    *,
    identifier: str | None = None,
    score: float | None = None,
    scale: str | None = None,
    rule_id: str | None = None,
    incumbent: str | None = None,
    variants: Sequence[str] | None = None,
    model_proposed: bool = False,
    match_tier: str | None = None,
) -> bool:
    """Write a registry's official name into an output name field and record
    that the field is registry-owned.

    ``incumbent`` is the name the record already states for this field and
    ``variants`` every name the registry publishes for the matched entity;
    when the two meet, :func:`_preferred_registry_variant` keeps the form the
    record stated. Callers that pass neither get the display name, unchanged.

    A verified match — one that has already passed ROR's country and
    distinctive-token guards, or GLEIF's ``token_sort_ratio`` guard — is
    authoritative for the name as well as for the identifier. There is no
    second threshold: if the match was good enough to attach ``ror_id`` /
    ``lei_id``, it is good enough to attach the name. Holding a verified
    registry identifier while displaying the abbreviated SAP input ("Mayo
    Clinic FLA" against ror.org/03zzw1w08) is never correct.

    ``_registry_name_fields`` is transient (dropped in :func:`finalise`) and
    tells the abbreviation-expansion pass there to leave this value alone —
    a registry name is the authority on its own spelling and must not be
    re-processed.
    """
    if not (value and value.strip()):
        return False
    value = _preferred_registry_variant(incumbent, value.strip(), variants)

    # §2 — the same gate an LLM candidate passes. A registry name used to
    # reach the column on the strength of the match alone: "if the match was
    # good enough to attach `ror_id`, it is good enough to attach the name".
    # That holds for the identity question and not for the country one, which
    # the match never asked in the record's terms — which is how a
    # UK-registered Dow entity (LEI 549300REWQ7P00QFXU51) came to ship
    # `gleif:verified` onto a Midland, Michigan record. The identifier is a
    # separate decision and is left alone; this refuses only the NAME, and
    # says so where a reviewer can see it.
    incumbent_value = (
        _stated_name(result, "name1") if field == "name1" else _comparison_incumbent(result, field)
    )
    decision = name_gate.evaluate(
        result,
        field,
        value,
        incumbent=incumbent_value,
        street=result.get("street1_original"),
        country=result.get("country_region_key") or result.get("country"),
        registry=registry,
        from_registry=True,
        exact_name_match=_registry_match_was_exact(result, registry),
        # Two routes need the identity question asked, and one does not.
        #
        # NOT asked: an EXACT registry match, or a pointer followed to an id.
        # There the entity was identified by something other than a name
        # similarity — the record stated the registry's own name, or a QID led
        # to it — and re-litigating that suppresses correct registry names
        # (ROR's "Mayo Clinic in Florida" against a record saying
        # "Jacksonville"), which is the defect Fix 4 removed.
        #
        # Asked: a query the MODEL worded, and — this is the case the gate was
        # missing — any FUZZY match. A fuzzy match IS a name-similarity guess,
        # so checking it with a name comparator re-does nothing; it does the
        # check for the first time. ROR's query fallback returned "Economic
        # Policy Institute" at score 1.00 for "Infineon Technologies EPI Svcs"
        # — it had latched onto "EPI" — and the record shipped a Washington
        # think tank as `ror:verified` for a Long Beach semiconductor site,
        # its own `infineon.com` e-mail sitting two columns away.
        check_identity=(model_proposed or not _match_was_exact(result, registry, match_tier)),
        settings=_settings_for(result),
    )
    if not decision.allow:
        result.setdefault("_ev_name_suggestion", {})[field] = decision.suggestion or value
        _note_suggestion(
            result,
            field=field,
            value=decision.suggestion or value,
            lane=registry.lower(),
            reason=str(decision.reason or "refused"),
        )
        # The refusal is about the CANDIDATE, not about the column. A field
        # left empty here would be a worse outcome than the one being
        # prevented — the record would ship with no name at all — so the
        # value the record supplied stands, attributed to the input that
        # produced it.
        if not result.get(f"{field}_enriched") and incumbent_value:
            _write(
                result,
                f"{field}_enriched",
                str(incumbent_value).strip(),
                deterministic_evidence(
                    "name-gate:registry-refused-input-kept",
                    producer="input",
                    tier=1,
                    evidence_ref={
                        "registry": registry,
                        "refused": value,
                        "reason": decision.reason,
                    },
                ),
            )
        if decision.reason in (
            name_gate.REASON_COUNTRY_CONFLICT,
            name_gate.REASON_DIFFERENT_ENTITY,
        ):
            # Scoped to the field whose value was refused, per §2 — a country
            # contradiction blocks the name write; city and state differences
            # stay advisory and are reported by `registry-location-mismatch`.
            # A `different` verdict is recorded here too, because the caller
            # has to know: the identifier it is about to attach names the
            # entity whose NAME was just refused, and shipping one without the
            # other leaves a record pointing at an organisation it is not.
            result.setdefault("_ev_registry_name_refused", set()).add(field)
        logger.info(
            {
                "record_id": result.get("record_id"),
                "step": "registry_name_write_refused",
                "field": field,
                "registry": registry,
                "reason": decision.reason,
                "value": value,
            }
        )
        return False
    # ``identifier`` is the evidence_ref — the registry id a reviewer opens to
    # check the name. A registry-supplied name is exact by definition: the
    # scored comparison happened upstream, at the match, and its score is
    # recorded on the identifier's own event rather than re-asserted here.
    _write(
        result,
        f"{field}_enriched",
        value.strip(),
        registry_evidence(
            registry.lower(),
            identifier,
            score=score,
            scale=scale,
            rule_id=rule_id or f"registry-name:{registry.lower()}",
        ),
    )
    result.setdefault("_registry_name_fields", set()).add(field)
    accepted = True
    counts = result.get("_name_counts")
    if counts is not None and result.get("_ev_name_verdict", {}).get(field):
        # A field a model had already written, now carrying a registry's name
        # and provenance: the re-verification ran as an UPGRADE, which is what
        # §1f requires of it — never as a veto.
        counts["registry_upgraded"] += 1
    # The gate's verdict on THIS write, recorded the way the LLM paths record
    # theirs. It was read here (two lines up) and never written, so a registry
    # name the gate could only call `undecidable` — "VAMC MIAMI VISN 8" ->
    # "Miami VA Healthcare System", where the record's own codes appear
    # nowhere in the registry's spelling — reached the column carrying no
    # verdict at all, and `compute_flags` had nothing to raise on. Set after
    # the counter above, which asks whether a verdict was ALREADY there: it
    # distinguishes a registry upgrade of a model's write from a first write,
    # and setting this first would make every registry write look like an
    # upgrade.
    result.setdefault("_ev_name_verdict", {})[field] = decision.verdict
    logger.info(
        {
            "record_id": result.get("record_id"),
            "step": "registry_name_write",
            "field": field,
            "registry": registry,
            "value": value.strip(),
            "verdict": decision.verdict,
        }
    )
    return accepted


#: A registry match refused because it disagreed with the record TWICE.
REASON_REGISTRY_REGION_MISMATCH = "registry_region_mismatch"


#: Inputs the record carries BECAUSE a registry matched. Cleared when the
#: match is withdrawn so `_classify_record` — which runs later in `finalise`
#: and is the only writer of `record_type` — re-derives from what is left, as
#: if the match had never happened. Existing machinery, not a second opinion.
_REGISTRY_DERIVED_INPUTS: tuple[str, ...] = (
    "_ror_is_research",
    "_gleif_category",
    "_gleif_legal_form_id",
    "_gleif_legal_form_other",
)


def _event_cites_registry(event: Any, registry: str, identifier: Any) -> bool:
    """True when this write rests on the registry match being withdrawn.

    Read from the event, never from a hand-written list of fields: a list goes
    stale the first time a lane learns to write something new, and the whole
    point of the log is that it already knows. Three ways a write says it came
    from the match — the producer, the identifier quoted in the reference, and
    the ownership guard's own `verified_by: registry`.
    """
    if registry in tuple(event.producer_chain or ()):
        return True
    ref = event.evidence_ref if isinstance(event.evidence_ref, dict) else {}
    if identifier and ref.get("registry_id") == identifier:
        return True
    return ref.get("verified_by") == "registry"


def _withdraw_registry_dependents(
    result: Any,
    registry: str,
    identifiers: list[Any],
) -> list[dict[str, Any]]:
    """Take down every field whose provenance cites the withdrawn match.

    A withdrawal that stops at the identifier leaves the record asserting the
    match's consequences on the authority of a match it no longer has.
    13104777 shipped `domain = aws.org` at **`ror:verified`** after its ROR id
    was withdrawn — American Welding Society's site, on a Fullerton CA record,
    with provenance naming a registry match that had been deleted — and
    `record_type = research_institution` decided by `classifier:ror` from the
    same match's research flag.

    A field is only removed where the log holds NOTHING ELSE for it. Where an
    independent write survives — a domain the web lane found on its own — the
    field re-derives at that witness's confidence rather than being blanked,
    because that evidence was never the registry's to take away.
    """
    log = getattr(result, "provenance", None)
    if isinstance(log, list):
        log = log_from_dicts(log)
    if log is None:
        return []
    moved: list[dict[str, Any]] = []
    for field in SCOPED_FIELDS:
        if field in ("ror_id", "lei_id", "name1_enriched"):
            continue  # the identifier itself, and the name, are handled above
        event = log.attributing_event(field)
        if event is None or not any(_event_cites_registry(event, registry, i) for i in identifiers):
            continue
        _label = FIELD_LABELS.get(field, field)
        witness = next(
            (
                e
                for e in reversed(log.events)
                if e.field == _label
                and e.new_value
                and not any(_event_cites_registry(e, registry, i) for i in identifiers)
            ),
            None,
        )
        if witness is not None:
            _write(
                result,
                field,
                witness.new_value,
                Evidence(
                    producer_chain=tuple(witness.producer_chain or ()),
                    tier=witness.tier,
                    confidence_scale=witness.confidence_scale,
                    confidence_value=witness.confidence_value,
                    evidence_ref=witness.evidence_ref,
                    rule_id=witness.rule_id,
                ),
            )
        else:
            _write(
                result,
                field,
                None,
                Evidence(
                    producer_chain=("registry_guard",),
                    tier=None,
                    confidence_scale=NO_SCALE,
                    evidence_ref={
                        "withdrawn_with": identifiers,
                        "registry": registry,
                        "cited": event.rule_id,
                    },
                    rule_id=f"{registry}:region-contradicted-match-refused",
                ),
            )
        moved.append(
            {
                "field": field,
                "cited": event.rule_id,
                "was": event.new_value,
                "now": witness.new_value if witness is not None else None,
                "witness": witness.rule_id if witness is not None else None,
            }
        )
    # `record_type` is not withdrawn, it is RE-DERIVED: `_classify_record`
    # runs later in `finalise` and is its only writer, so removing the
    # registry's own inputs is all this has to do.
    for _key in _REGISTRY_DERIVED_INPUTS:
        result.pop(_key, None)
    return moved


def _refuse_region_contradicted_registry_match(
    result: Any,
    line: dict[str, Any] | None,
) -> None:
    """Withdraw a registry match that is neither the record's name nor in the
    record's region.

    ONE disagreement is not evidence. A registry holds the incorporation
    address and the record holds a plant, so a region difference on a match
    identified BY ITS NAME is a fact about geography — that is the advisory's
    legitimate case and it is untouched here. A near-miss name on a match
    whose region agrees is a spelling variant, also untouched.

    TWO disagreements are a different claim. 13338646 supplied "Adam
    Technologies" in Union NJ; GLEIF fuzzy-matched "Ada Technologies Inc."
    at 97.0 and the identity gate returned `same`, because `_covers` treats a
    prefix relation at ANY length as one word and `'adam'.startswith('ada')`
    is true. The record then shipped a different company's name AND its LEI at
    `gleif:verified`, with `name1` not even in `flagged_fields` — the wrong
    fact was silent while the correct domain (`adam-tech.com`) carried the
    only name-shaped doubt on the row.

    So a match that is neither the name the record states nor registered where
    the record is does not write. The input stands, the match becomes a
    steward-visible suggestion, and the derived low flags the name — the
    record is left exactly as unresolved as it truly is.

    Not a class decrease under the monotone rule: this is the
    witness-withdrawal exception. Nothing is lost that was ever evidence about
    THIS organisation — the identification itself was wrong, and both the
    match and its refusal stay in the log.
    """
    if not line or line.get("step") != "registry_location_mismatch":
        return
    # REGION, not city. A city difference inside an agreeing region is a plant
    # against a head office — the advisory's own worked example (Houston /
    # Baytown, TX) — and is not a second disagreement about which
    # organisation this is. The scope set is the registry comparator's own
    # (`ACTIONABLE_LOCATION_SCOPES`); a country contradiction is strictly
    # stronger than a region one and counts for the same reason.
    if line.get("scope") not in ACTIONABLE_LOCATION_SCOPES:
        return
    supplied = str(result.get("name1_supplied") or "").strip()
    matched = str(result.get("name1_enriched") or "").strip()
    if not supplied or not matched:
        return
    # The exactness arm. An exact-fold match keeps today's behaviour in full,
    # advisory included: a company that moved states and matched by name is
    # what that advisory is for.
    if separator_fold_exact(supplied, matched):
        return
    registry = str(line.get("registry") or "").strip().lower() or "registry"

    # Only a REGISTRY-written name is un-written.
    #
    # The rule refuses an ACCEPTANCE; where the registry's name was already
    # refused by another gate and only its identifier stuck, there is no name
    # to take back. Measured: three rows carried an LLM-written name over a
    # wrong registry id — "North Austin Medical Center" (ROR held North Canyon,
    # Idaho), "W.S. Tyler" (ROR held Tyler Junior College, Texas), "AWS" — and
    # reverting them threw away a good expansion to punish a bad identifier.
    # The identifier still goes: it is the same wrong match either way.
    _log = getattr(result, "provenance", None)
    if isinstance(_log, list):
        _log = log_from_dicts(_log)
    _scalar = derived_scalar(_log, "name1_enriched", result) if _log else None
    _registry_wrote_the_name = bool(_scalar and _scalar.split(":", 1)[0] in ("ror", "gleif"))
    # The name the REGISTRY proposed, which is not always the one in the
    # column: on 13104777 Tier 3 overwrote ROR's "American Welding Society"
    # with "AWS", and suggesting "AWS" would hand the steward the record's own
    # value back instead of the match that was refused.
    _registry_name = (
        next(
            (
                e.new_value
                for e in reversed(_log.events)
                # `log.events` records the LABEL ("name1"), not the field key.
                if _log is not None
                and e.field == FIELD_LABELS["name1_enriched"]
                and registry in tuple(e.producer_chain or ())
                and e.new_value
            ),
            None,
        )
        if _log is not None
        else None
    )

    if _registry_wrote_the_name:
        _write(
            result,
            "name1_enriched",
            supplied,
            Evidence(
                producer_chain=("registry_guard",),
                tier=None,
                confidence_scale=NO_SCALE,
                evidence_ref={
                    "refused": matched,
                    "registry": registry,
                    "detail": line.get("detail"),
                    "name_match_tier": line.get("name_match_tier"),
                    "fold_exact": False,
                },
                rule_id=f"{registry}:region-contradicted-match-refused",
            ),
        )
        # `*_changed` is computed EARLIER in `finalise` than this check runs,
        # so it still reports the registry's rewrite. The record now ships the
        # value it was supplied with, and `_still_as_supplied` — the filter
        # that decides whether the derived low may speak — reads exactly this
        # flag. Left stale, the name is restored and silently UNFLAGGED, which
        # is the half of the defect that made the wrong name invisible.
        result["name1_changed"] = bool(
            str(supplied).casefold() != str(result.get("name1_original") or "").casefold()
        )
    # The refusal is surfaced whoever wrote the name. The steward's question
    # is "what did the pipeline refuse", and the answer does not depend on
    # which lane happened to hold the name column at the time — 13104777 lost
    # its ROR id with no trace of `American Welding Society` anywhere.
    result.reject(
        "name1",
        matched,
        f"{registry}:region-contradicted-match",
        reason=REASON_REGISTRY_REGION_MISMATCH,
    )
    _note_suggestion(
        result,
        field="name1",
        value=_registry_name or matched,
        lane=registry,
        reason=REASON_REGISTRY_REGION_MISMATCH,
    )

    _withdrawn: list[Any] = [result.get(_i) for _i in ("lei_id", "ror_id") if result.get(_i)]
    for _id in ("lei_id", "ror_id"):
        if not result.get(_id):
            continue
        _write(
            result,
            _id,
            None,
            Evidence(
                producer_chain=("registry_guard",),
                tier=None,
                confidence_scale=NO_SCALE,
                evidence_ref={"withdrawn_with": matched, "registry": registry},
                rule_id=f"{registry}:region-contradicted-match-refused",
            ),
        )
    _dependents = _withdraw_registry_dependents(result, registry, _withdrawn)
    # The advisory described a match this record no longer carries. Leaving it
    # would ask a reviewer to confirm the address of an identification that
    # has been withdrawn.
    result.pop("_ev_registry_location_mismatch", None)
    logger.info(
        {
            "record_id": result.get("record_id"),
            "step": "registry_match_refused_region",
            "registry": registry,
            "supplied": supplied,
            "refused": _registry_name or matched,
            "name_in_column": matched,
            "detail": line.get("detail"),
            "name_match_tier": line.get("name_match_tier"),
            "dependents": _dependents,
        }
    )
