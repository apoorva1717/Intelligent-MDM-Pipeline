"""Conflict groups (vat/review_groups.py::conflict_group): pure rules on the reviewer columns."""

from __future__ import annotations

import pytest

from vat.review_groups import CONFLICT_RIGHT, DOUBTFUL, WRONG, conflict_group


def _row(**kw):
    base = {"Name_Check": "SAME_NAME", "Address_Check": "SAME_ADDRESS", "VAT_Found_Source_Class": "A",
            "VAT_Proposed": "DE119995218", "Page_DE_Numbers": "DE119995218",
            "Issue_Flags": "NUMBER_NOT_CONFIRMED; NUMBER_NOT_QUOTED"}
    return {**base, **kw}


class TestLikelyRight:
    def test_own_page_only_number_same_name_and_address(self):
        group, why = conflict_group(_row())
        assert group == CONFLICT_RIGHT
        assert "page shows only this number" in why

    @pytest.mark.parametrize("name, address", [("SAP_NAME_PLUS_MORE", "SAME_ADDRESS"),
                                               ("SAME_NAME", "OTHER_STREET_SAME_TOWN")])
    def test_sap_name_plus_more_or_same_town(self, name, address):
        assert conflict_group(_row(Name_Check=name, Address_Check=address))[0] == CONFLICT_RIGHT

    def test_number_spacing_and_case_do_not_matter(self):
        assert conflict_group(_row(VAT_Proposed="de 119 995 218"))[0] == CONFLICT_RIGHT


class TestNotLikelyRight:
    @pytest.mark.parametrize("change", [
        {"VAT_Found_Source_Class": "C"},                                # directory, not own page
        {"Page_DE_Numbers": "DE119995218; DE811574983"},                # another number on the page
        {"Page_DE_Numbers": "DE811574983"},                             # the page's number is another
        {"Page_DE_Numbers": None},                                      # page not listed / not opened
        {"Address_Check": "OTHER_TOWN"},                                # same name, other town
        {"Name_Check": "SIMILAR_NAME"},                                 # only similar
        {"Issue_Flags": "NUMBER_NOT_CONFIRMED; LEGAL_FORM_DIFFERS"},    # a soft doubt
        {"Issue_Flags": "OTHER_SOURCE_OTHER_NUMBER"},                   # another source, other number
    ])
    def test_doubtful(self, change):
        assert conflict_group(_row(**change))[0] == DOUBTFUL

    def test_several_numbers_alone_is_doubtful_not_wrong(self):
        row = _row(Issue_Flags="SEVERAL_NUMBERS_ON_PAGE", Page_DE_Numbers="DE119995218; DE811574983")
        assert conflict_group(row)[0] == DOUBTFUL


class TestLikelyWrong:
    @pytest.mark.parametrize("change", [
        {"Name_Check": "DIFFERENT_NAME"},
        {"Name_Check": "SIMILAR_NAME", "Address_Check": "OTHER_TOWN"},
        {"Issue_Flags": "NUMBER_NOT_CONFIRMED; MAYBE_PARENT_COMPANY"},
        {"Issue_Flags": "SISTER_COMPANY_ON_PAGE"},
        {"Issue_Flags": "IN_LIQUIDATION"},
    ])
    def test_wrong(self, change):
        assert conflict_group(_row(**change))[0] == WRONG

    def test_wrong_wins_over_a_perfect_page(self):
        # Only number, own page, same address — but the page is the parent's.
        assert conflict_group(_row(Issue_Flags="MAYBE_PARENT_COMPANY"))[0] == WRONG
