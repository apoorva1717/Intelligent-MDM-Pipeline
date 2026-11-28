"""One registry's address refuses one registry's match.

A record can carry a ROR id and an LEI at once. The region refusal read one
registry's address — GLEIF's, which was checked first and is usually the
incorporation address — and took BOTH identifiers down: "Dow Chemical Co" in
Midland MI lost its ROR id, which ROR registers in Midland, because GLEIF
holds Delaware.

The rule now:

* every registry on the record is asked about its own address;
* a region contradiction withdraws that registry's identifier and what that
  registry wrote, and nothing of the other's;
* a registry the cross-source gate already dropped is not asked at all;
* a record with one registry behaves as it did.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from api.models import EnrichmentRecord
from enrichment.consistency import (
    registry_location_findings,
    reset_consistency_counters,
)
from enrichment.orchestrator import (
    _apply_registry_location_findings,
    _init_result,
    _write,
)
from enrichment.provenance import registry_evidence
from enrichment.registry_match import EXACT_TIER, FUZZY_TIER

ROR_ID = "https://ror.org/032hx4q18"
LEI = "ZBUT11V806EZRVTWT807"
ROR_NAME = "Dow Chemical (United States)"
GLEIF_NAME = "The Dow Chemical Company"
SUPPLIED = "Dow Chemical Co"


def _locality(verdict: str, scope: str = "region", tier: str = FUZZY_TIER, detail: str = "") -> dict[str, Any]:
    return {"verdict": verdict, "detail": detail, "scope": scope, "notes": [], "tier": tier}


CONTRADICTED_DE = _locality("contradicted", detail="states region DE; record says MI")
CONTRADICTED_TX = _locality("contradicted", detail="states region TX; record says MI")
AGREES = _locality("agrees")


def _record(*, ror: dict | None, gleif: dict | None, name_by: str = "gleif",
            with_ror_id: bool = True, with_lei: bool = True):
    """A record after the tiers: the registries named, their identifiers and
    ROR's website written, and each registry's address verdict recorded."""
    reset_consistency_counters()
    result = _init_result(EnrichmentRecord(
        record_id="D1", name1=SUPPLIED, city="Midland", state="MI", country="US",
    ))
    result["name1_supplied"] = SUPPLIED
    first, second = ("ror", "gleif") if name_by == "gleif" else ("gleif", "ror")
    for registry in (first, second):
        present = with_ror_id if registry == "ror" else with_lei
        if not present:
            continue
        identifier = ROR_ID if registry == "ror" else LEI
        _write(result, "name1_enriched", ROR_NAME if registry == "ror" else GLEIF_NAME,
               registry_evidence(registry, identifier))
        _write(result, "ror_id" if registry == "ror" else "lei_id", identifier,
               registry_evidence(registry, identifier))
    if with_ror_id:
        _write(result, "domain", "dow.com", registry_evidence("ror", ROR_ID))
        result["_ror_is_research"] = False
        result["_src_name_ror"] = ROR_NAME
    if with_lei:
        result["_gleif_category"] = "GENERAL"
        result["_src_name_gleif"] = GLEIF_NAME
    if ror is not None:
        result["_src_locality_ror"] = ror
    if gleif is not None:
        result["_src_locality_gleif"] = gleif
    return result


class TestTwoRegistries:
    def test_gleif_contradicted_ror_agrees_keeps_ror(self):
        """The Dow case. ROR places the company where the record is."""
        result = _record(ror=AGREES, gleif=CONTRADICTED_DE, name_by="ror")
        _apply_registry_location_findings(result)

        assert result["lei_id"] is None
        assert result["ror_id"] == ROR_ID
        assert result["domain"] == "dow.com"
        # ROR wrote the name, and ROR's match stands.
        assert result["name1_enriched"] == ROR_NAME
        # Only GLEIF's classifier inputs go.
        assert "_gleif_category" not in result
        assert result["_ror_is_research"] is False
        # The advisory was about the match that is gone.
        assert not result.get("_ev_registry_location_mismatch")

    def test_the_refused_registrys_name_is_taken_back(self):
        """GLEIF wrote the name last, so the column held GLEIF's spelling. Its
        match is refused; the supplied name returns and ROR's id stays."""
        result = _record(ror=AGREES, gleif=CONTRADICTED_DE, name_by="gleif")
        _apply_registry_location_findings(result)

        assert result["lei_id"] is None
        assert result["ror_id"] == ROR_ID
        assert result["name1_enriched"] == SUPPLIED
        assert result["domain"] == "dow.com"

    def test_ror_contradicted_gleif_agrees_keeps_gleif(self):
        result = _record(ror=CONTRADICTED_TX, gleif=AGREES, name_by="gleif")
        _apply_registry_location_findings(result)

        assert result["ror_id"] is None
        assert result["lei_id"] == LEI
        # ROR's website goes with ROR's match.
        assert result["domain"] is None
        assert result["name1_enriched"] == GLEIF_NAME
        assert "_ror_is_research" not in result
        assert result["_gleif_category"] == "GENERAL"

    def test_both_contradicted_removes_both(self):
        result = _record(ror=CONTRADICTED_TX, gleif=CONTRADICTED_DE)
        _apply_registry_location_findings(result)

        assert result["ror_id"] is None
        assert result["lei_id"] is None
        assert result["domain"] is None
        assert result["name1_enriched"] == SUPPLIED
        assert not result.get("_ev_registry_location_mismatch")

    def test_both_are_asked(self):
        """The check used to stop at GLEIF."""
        result = _record(ror=CONTRADICTED_TX, gleif=CONTRADICTED_DE)
        lines = registry_location_findings(result)
        assert [line["registry"] for line in lines] == ["GLEIF", "ROR"]
        assert result["_ev_registry_location_mismatch"] == (
            "GLEIF states region DE; record says MI and "
            "ROR states region TX; record says MI"
        )

    def test_a_city_difference_refuses_nothing_and_keeps_its_advisory(self):
        """GLEIF is refused on the region; ROR differs only in the city, which
        is a plant against a head office — its match and its advisory stay."""
        ror_city = _locality("contradicted", scope="city",
                             detail="states city Freeland; record says Midland")
        result = _record(ror=ror_city, gleif=CONTRADICTED_DE, name_by="ror")
        _apply_registry_location_findings(result)

        assert result["lei_id"] is None
        assert result["ror_id"] == ROR_ID
        assert result["_ev_registry_location_mismatch"] == (
            "ROR states city Freeland; record says Midland"
        )

    def test_an_exact_name_is_geography_not_doubt(self):
        """GLEIF's own name is the supplied name, exactly: a company that is
        registered in another state. Nothing is withdrawn."""
        result = _record(ror=AGREES, gleif=CONTRADICTED_DE, name_by="ror")
        result["_src_name_gleif"] = SUPPLIED
        _apply_registry_location_findings(result)

        assert result["lei_id"] == LEI
        assert result["ror_id"] == ROR_ID


class TestARegistryAlreadyDropped:
    def test_its_address_is_not_read(self):
        """The cross-source gate dropped GLEIF and kept ROR, but GLEIF's
        address verdict was still on the record — and removed ROR's id."""
        result = _record(ror=AGREES, gleif=CONTRADICTED_DE, with_lei=False)
        assert registry_location_findings(result) == []
        _apply_registry_location_findings(result)

        assert result["ror_id"] == ROR_ID
        assert result["domain"] == "dow.com"
        assert result["name1_enriched"] == ROR_NAME
        assert not result.get("_ev_registry_location_mismatch")


class TestOneRegistryIsUnchanged:
    def test_gleif_alone_contradicted_is_refused_as_before(self):
        result = _record(ror=None, gleif=CONTRADICTED_DE, with_ror_id=False)
        _apply_registry_location_findings(result)

        assert result["lei_id"] is None
        assert result["name1_enriched"] == SUPPLIED
        assert "_gleif_category" not in result

    def test_ror_alone_contradicted_is_refused_as_before(self):
        result = _record(ror=CONTRADICTED_TX, gleif=None, with_lei=False)
        _apply_registry_location_findings(result)

        assert result["ror_id"] is None
        assert result["domain"] is None
        assert result["name1_enriched"] == SUPPLIED

    @pytest.mark.parametrize("tier,step", [
        (EXACT_TIER, "registry_location_unconfirmed"),
        (FUZZY_TIER, "registry_location_mismatch"),
    ])
    def test_the_trigger_rule_is_the_same(self, tier, step):
        result = _record(
            ror=None, with_ror_id=False,
            gleif=_locality("contradicted", scope="city", tier=tier, detail="states city X"),
        )
        lines = registry_location_findings(result)
        assert [line["step"] for line in lines] == [step]
        _apply_registry_location_findings(result)
        assert result["lei_id"] == LEI


def _ror_only(supplied: str, registry_name: str, published: list[str], *, city: str, state: str):
    """A record ROR matched by IDENTIFIER, whose registered region is not the record's."""
    reset_consistency_counters()
    result = _init_result(EnrichmentRecord(
        record_id="P1", name1=supplied, city=city, state=state, country="US",
    ))
    result["name1_supplied"] = supplied
    _write(result, "name1_enriched", registry_name, registry_evidence("ror", ROR_ID))
    _write(result, "ror_id", ROR_ID, registry_evidence("ror", ROR_ID))
    _write(result, "domain", "example.gov", registry_evidence("ror", ROR_ID))
    result["_src_name_ror"] = registry_name
    result["_src_variants_ror"] = published
    result["_src_locality_ror"] = _locality(
        "contradicted", tier="crosswalk", detail="states region District of Columbia",
    )
    return result


class TestTheRecordStatesAPublishedName:
    """A match routed by identifier writes the registry's official name, so the
    record's own spelling has to be looked for among the names the registry
    publishes — not only compared with the one that was written."""

    EPA = ["EPA", "Environmental Protection Agency", "U.S. EPA",
           "United States Environmental Protection Agency"]
    NASA = ["NASA", "NASA HQ", "National Aeronautics and Space Administration"]

    def test_a_published_spelling_keeps_the_match_and_its_advisory(self):
        result = _ror_only("US Environmental Protection Agency", "Environmental Protection Agency",
                           self.EPA, city="Cincinnati", state="OH")
        _apply_registry_location_findings(result)

        assert result["ror_id"] == ROR_ID
        assert result["domain"] == "example.gov"
        assert result["_ev_registry_location_mismatch"]

    def test_a_name_the_registry_does_not_publish_is_refused_as_before(self):
        result = _ror_only("Environmental Protection Group", "Environmental Protection Agency",
                           self.EPA, city="Cincinnati", state="OH")
        _apply_registry_location_findings(result)

        assert result["ror_id"] is None

    def test_a_short_acronym_alone_is_still_refused(self):
        """"AWS" is verbatim the American Welding Society's acronym, and that
        match was wrong. A collision-prone name identifies nothing by itself."""
        result = _ror_only("AWS", "American Welding Society", ["AWS", "American Welding Society"],
                           city="Seattle", state="WA")
        _apply_registry_location_findings(result)

        assert result["ror_id"] is None
        assert result["name1_enriched"] == "AWS"

    def test_a_short_acronym_with_a_registered_child_on_the_record_is_kept(self):
        """ROR registers the record's department under the matched
        organisation: "NASA" with "Ames Research Center"."""
        result = _ror_only("NASA", "National Aeronautics and Space Administration", self.NASA,
                           city="Moffett Field", state="CA")
        result["_src_child_parents_ror"] = {ROR_ID}
        _apply_registry_location_findings(result)

        assert result["ror_id"] == ROR_ID

    def test_a_child_of_another_organisation_anchors_nothing(self):
        result = _ror_only("NASA", "National Aeronautics and Space Administration", self.NASA,
                           city="Moffett Field", state="CA")
        result["_src_child_parents_ror"] = {"https://ror.org/000000000"}
        _apply_registry_location_findings(result)

        assert result["ror_id"] is None


class TestPlaceContext:
    """The identity check discounts words the record states as its place, and
    a US state has two spellings."""

    def test_a_state_code_travels_with_its_name(self):
        from enrichment.locality import place_context

        assert place_context("Houston", "TX", "US") == ("Houston", "TX", "Texas")
        assert place_context("Houston", "US-TX") == ("Houston", "US-TX", "Texas")

    def test_a_two_letter_region_outside_the_us_is_not_a_state(self):
        from enrichment.locality import place_context

        assert place_context("Berlin", "DE", "DE") == ("Berlin", "DE")

    def test_the_state_a_canonical_name_adds_is_geography(self):
        from enrichment.locality import place_context
        from utils.name_identity import DIFFERENT, classify_name_change

        supplied, canonical = "M.D. Anderson Cancer Center", "The University of Texas MD Anderson Cancer Center"
        assert classify_name_change(supplied, canonical, ("Houston", "TX")) == DIFFERENT
        assert classify_name_change(supplied, canonical, place_context("Houston", "TX", "US")) != DIFFERENT

    def test_a_different_organisation_is_still_different(self):
        from enrichment.locality import place_context
        from utils.name_identity import DIFFERENT, classify_name_change

        context = place_context("Houston", "TX", "US")
        assert classify_name_change("Valero Refinery", "Valero Energy Corporation", context) == DIFFERENT
        assert classify_name_change("Scott & White Hospital", "Texas A&M University", context) == DIFFERENT
