"""Standardiser rules that damaged input they should have left alone.

Each case here was reproduced on the shipped code before its rule was fixed.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from enrichment.address_processing import _extract_logistics
from utils.text_utils import (
    clean_passthrough_org_name,
    normalise_case,
    smart_title_case,
)


# ---------------------------------------------------------------------------
# An accented letter is a letter
# ---------------------------------------------------------------------------

class TestAccentedLetters:
    @pytest.mark.parametrize("value,expected", [
        ("ÖSTERREICH", "Österreich"),
        ("UNIVERSITÉ DE MONTRÉAL", "Université de Montréal"),
        ("MALMÖ", "Malmö"),
        ("ÅRHUS UNIVERSITET", "Århus Universitet"),
        ("ÉCOLE POLYTECHNIQUE FÉDÉRALE", "École Polytechnique Fédérale"),
        ("TECHNISCHE UNIVERSITÄT MÜNCHEN", "Technische Universität München"),
        ("SAINT-ÉTIENNE", "Saint-Étienne"),
        ("KØBENHAVNS UNIVERSITET", "Københavns Universitet"),
    ])
    @pytest.mark.parametrize("mode", ["name", "text"])
    def test_normalise_case(self, value, expected, mode):
        assert normalise_case(value, mode=mode) == expected

    @pytest.mark.parametrize("value", [
        "Österreich", "Université de Montréal", "Malmö", "São Paulo",
    ])
    def test_a_correctly_cased_value_is_left_alone(self, value):
        assert normalise_case(value, mode="name") == value
        assert normalise_case(value, mode="text") == value

    @pytest.mark.parametrize("value,expected", [
        ("MALMÖ", "Malmö"),
        # "DE" is left to `normalise_case`: this function knows only the
        # English connectors.
        ("UNIVERSITÉ DE MONTRÉAL", "Université DE Montréal"),
        ("ÖSTERREICHISCHE AKADEMIE", "Österreichische Akademie"),
    ])
    def test_smart_title_case(self, value, expected):
        assert smart_title_case(value) == expected

    def test_the_two_casing_passes_together(self):
        cleaned = clean_passthrough_org_name("UNIVERSITÉ DE MONTRÉAL")
        assert normalise_case(cleaned, mode="name") == "Université de Montréal"

    def test_an_ascii_acronym_is_still_kept(self):
        assert normalise_case("VAMC REDDING VISN 21", mode="name") == "VAMC Redding VISN 21"
        assert normalise_case("IBM RESEARCH", mode="name") == "IBM Research"
        assert smart_title_case("MLRA OFFICE") == "MLRA Office"


# ---------------------------------------------------------------------------
# Legal forms keep their spelling
# ---------------------------------------------------------------------------

class TestLegalForms:
    @pytest.mark.parametrize("value,expected", [
        ("MERCK KGAA", "Merck KGaA"),
        ("merck kgaa", "Merck KGaA"),
        ("ACME PLC", "Acme PLC"),
        ("acme llp", "Acme LLP"),
        ("ACME PTE LTD", "Acme Pte Ltd"),
        ("ACME SARL", "Acme SARL"),
        ("MUSTER GMBH & CO. KG", "Muster GmbH & Co. KG"),
    ])
    def test_normalise_case(self, value, expected):
        assert normalise_case(value, mode="name") == expected

    @pytest.mark.parametrize("mode", ["name", "text"])
    def test_a_forwarding_code_is_not_a_legal_form(self, mode):
        # "PTY 852700" is a Panama forwarding code, in whichever slot it sits.
        assert normalise_case("Henriquez PTY 852700", mode=mode) == "Henriquez PTY 852700"

    def test_the_new_forms_apply_to_names_only(self):
        assert normalise_case("lp gas rd", mode="text") == "Lp Gas Rd"

    @pytest.mark.parametrize("value,expected", [
        ("MERCK KGAA", "Merck KGaA"),
        ("ACME SARL", "Acme SARL"),
        ("MERCK KGAA,", "Merck KGaA,"),
    ])
    def test_the_passthrough_path(self, value, expected):
        # `smart_title_case` runs first on this path, and what it writes is
        # mixed case, which `normalise_case` then leaves alone.
        cleaned = clean_passthrough_org_name(value)
        assert cleaned == expected
        assert normalise_case(cleaned, mode="name") == expected


# ---------------------------------------------------------------------------
# A logistics keyword is a whole word
# ---------------------------------------------------------------------------

class TestLogisticsKeywordBoundary:
    @pytest.mark.parametrize("street", [
        "Gateway Blvd", "100 Gateway Blvd", "Gates Ave", "Dockside Dr",
        "Warehouser Ln", "Gatewood Rd",
    ])
    def test_a_street_is_not_an_unloading_point(self, street):
        assert _extract_logistics(street) == (street, None)

    @pytest.mark.parametrize("value", [
        "Gate 5", "Gate: 3", "Dock B", "Loading Dock", "Loading Dock 4",
        "Warehouse", "Receiving", "Shipping - Rear",
        "Docks N1-N7", "Docks 3 & 4",
    ])
    def test_a_logistics_value_still_is(self, value):
        assert _extract_logistics(value) == ("", value)
