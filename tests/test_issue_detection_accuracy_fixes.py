"""Detection fixes from the 2026-12-01 check of /issues against Issue Catalogue
v2 and the state exports. Each test names the miss or false hit it closes."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services.issues_service import audit_rows, json_rows

BASE = {
    "Customer": "1",
    "Name 1": "Acme Analytical Inc",
    "Name 2": "",
    "Name 3": "",
    "Name 4": "",
    "Street 1": "Main St",
    "House Number": "100",
    "Street 2": "",
    "Street 3": "",
    "PO Box": "",
    "City": "Tampa",
    "Postal Code": "33601",
    "Region": "FL",
    "Country/Region Key": "US",
    "Search Term 1": "ACME",
    "Contact": "",
    "Email": "",
}


def issues(**over):
    row = dict(BASE)
    row.update(over)
    headers, rows = json_rows([row])
    return audit_rows(headers, rows)[1][0]


# -- G3-ADDR-014: PO Box and street both present ----------------------------


@pytest.mark.parametrize(
    "over",
    [
        {"PO Box": "98765", "Street 1": "S BAYSHORE BLVD", "House Number": ""},  # catalogue example
        {
            "PO Box": "1004",
            "Street 1": "BRUSH ROW RD",
            "House Number": "1400",
        },  # number in its own field
        {
            "PO Box": "1979",
            "Street 1": "LETELLIER SW",
            "House Number": "601",
        },  # no street-type word
    ],
)
def test_po_box_beside_a_street_line_is_reported(over):
    assert "G3-ADDR-014" in issues(**over)


@pytest.mark.parametrize("street", ["", "Mail Stop 91", "payables@cmc.com", "PO BOX 98765"])
def test_po_box_without_a_street_line_is_not(street):
    assert "G3-ADDR-014" not in issues(
        **{
            "PO Box": "98765",
            "Street 1": street,
            "House Number": "",
        }
    )


# -- G3-ADDR-005: multiple PO boxes ------------------------------------------


def test_same_box_in_street_and_po_box_field_is_one_box():
    assert "G3-ADDR-005" not in issues(
        **{
            "Street 1": "PO BOX 4500",
            "House Number": "",
            "PO Box": "4500",
        }
    )


def test_two_different_boxes_are_reported():
    assert "G3-ADDR-005" in issues(
        **{
            "Street 1": "PO BOX 4500",
            "House Number": "",
            "PO Box": "4500",
            "Street 2": "PO Box 6789",
        }
    )


# -- G3-ADDR-012 / -013 ------------------------------------------------------


def test_one_address_in_two_spellings_is_a_duplicate_not_two_streets():
    got = issues(
        **{
            "House Number": "301",
            "Street 1": "S MAIN STR",
            "Street 2": "301 SOUTH MAIN STREET",
        }
    )
    assert "G3-ADDR-012" in got
    assert "G3-ADDR-013" not in got


def test_street_repeated_without_its_number_is_a_duplicate():
    got = issues(
        **{
            "House Number": "",
            "Street 1": "6860 N Dallas Pkwy",
            "Street 2": "N DALLAS PKWY",
        }
    )
    assert "G3-ADDR-012" in got
    assert "G3-ADDR-013" not in got


def test_a_titled_lab_line_is_not_a_second_street():
    assert "G3-ADDR-013" not in issues(
        **{
            "House Number": "",
            "Street 1": "123 METRO BLVD",
            "Street 2": "Dr. Rosenstein lab #5532",
        }
    )


def test_suite_lines_are_not_duplicates_of_each_other_by_marker_alone():
    assert "G3-ADDR-012" not in issues(**{"Street 2": "Ste 390"})


# -- G1-ADDR-011: department label in street ---------------------------------


@pytest.mark.parametrize("street", ["E DIVISION STR", "NORTH DIVISION ST.", "Division St"])
def test_division_street_is_a_street(street):
    assert "G1-ADDR-011" not in issues(**{"Street 1": street})


def test_department_in_a_street_line_still_reports():
    assert "G1-ADDR-011" in issues(**{"Street 2": "Dept of Chemistry"})
    assert "G1-ADDR-011" in issues(
        **{"Street 1": "S 25TH AVE - HEALTH DEPT", "House Number": "1304"}
    )


@pytest.mark.parametrize("street", ["Central Receiving", "Accounts Payable"])
def test_receiving_and_accounts_payable_are_not_departments(street):
    assert "G1-ADDR-011" not in issues(**{"Street 2": street})


# -- G1-CROSS-002: organisation name in street -------------------------------


@pytest.mark.parametrize(
    "over",
    [
        {"Street 1": "TECHNOLOGY SQ", "House Number": "400"},
        {"Street 1": "UNIVERSITY AV", "House Number": "1001"},
        {"Street 1": "COLLEGE STR", "House Number": "1"},
        {"Street 2": "College Hall"},
        {"Street 2": "Biomedical Sciences Building, Room BMSB"},
        {"Name 1": "Harvard University", "Street 2": "Hoffman Laboratory"},
        {"Street 2": "Evans Laboratory 023"},
    ],
)
def test_streets_and_buildings_are_not_organisations(over):
    assert "G1-CROSS-002" not in issues(**over)


@pytest.mark.parametrize(
    "street",
    [
        "AGILENT TECHNOLOGIES",
        "Massachusetts General Hospital",
        "NOKIA INC",
    ],
)
def test_organisation_in_a_street_line_still_reports(street):
    assert "G1-CROSS-002" in issues(**{"Street 2": street})


# -- G2-NAME-009 / G5-NAME-002 -----------------------------------------------


def test_institution_under_a_university_is_not_a_lab_without_department():
    assert "G2-NAME-009" not in issues(
        **{
            "Name 1": "University of Texas",
            "Name 2": "MD Anderson Cancer Center",
        }
    )
    assert "G2-NAME-009" in issues(
        **{
            "Name 1": "University of Florida",
            "Name 2": "Smith Lab",
        }
    )


@pytest.mark.parametrize("name2", ["Engineering Center", "Albert Sherman Center"])
def test_centre_under_a_university_is_not_a_lab_without_department(name2):
    assert "G2-NAME-009" not in issues(**{"Name 1": "Texas Tech University", "Name 2": name2})


def test_lab_line_under_a_company_is_not_a_naming_issue():
    assert "G5-NAME-002" not in issues(**{"Name 1": "ExxonMobil", "Name 2": "Park St. Lab"})


def test_lab_line_under_a_university_is_not_a_naming_issue():
    got = issues(
        **{
            "Name 1": "University of Florida",
            "Name 2": "Department of Chemistry",
            "Name 3": "Smith Lab",
        }
    )
    assert "G5-NAME-002" not in got


@pytest.mark.parametrize(
    "name2", ["Dept of Chemistry", "Div Gastroenterology", "Inst for Advanced Study"]
)
def test_bruker_approved_unit_forms_do_not_report(name2):
    assert "G5-NAME-002" not in issues(**{"Name 1": "University of Florida", "Name 2": name2})


# -- G1-CROSS-003 / G1-CROSS-001 / G1-NAME-013 -------------------------------


def test_titled_person_in_a_name_line_is_contact_information():
    assert "G1-CROSS-003" in issues(**{"Name 2": "Dr. Emily Carter"})


@pytest.mark.parametrize("value", ["MS BCM 201", "Dr. Fan's lab", "Ms Core Facility"])
def test_mail_stops_and_labs_are_not_persons(value):
    assert "G1-CROSS-003" not in issues(**{"Name 2": value})


def test_country_in_a_name_line_is_address_content():
    assert "G1-CROSS-001" in issues(**{"Name 2": "United States"})


@pytest.mark.parametrize("name1", ["FOUNDATION BUILDING MATERIALS", "FIDELTY BUILDING INSPECTIONS"])
def test_building_as_a_trade_word_is_not_an_address(name1):
    assert "G1-CROSS-001" not in issues(**{"Name 1": name1})


def test_code_in_front_of_other_text_is_an_internal_code():
    assert "G1-NAME-013" in issues(**{"Name 2": "Co", "Name 3": "Lb169 - Manesh Gopinadhan"})
    assert "G1-NAME-013" in issues(**{"Name 2": "P0557 EMPSC TECH BAYTOWN"})


def test_the_organisations_own_name_is_not_a_code():
    assert "G1-NAME-013" not in issues(
        **{
            "Name 1": "A123 Systems Inc",
            "Name 2": "A123 Us Operations",
        }
    )


# -- G5: casing, punctuation, the enrichment's abbreviation table (2026-12-02) -


@pytest.mark.parametrize("name1", ["LARGO MEDICAL CENTER", "NEW ENGLAND BIOLABS"])
def test_all_caps_organisation_name_is_not_standardised(name1):
    assert "G5-NAME-001" in issues(**{"Name 1": name1})


@pytest.mark.parametrize("name1", ["IBM", "3M", "NASA", "Largo Medical Center"])
def test_acronyms_and_proper_casing_are_standard(name1):
    assert "G5-NAME-001" not in issues(**{"Name 1": name1})


@pytest.mark.parametrize(
    "name1",
    [
        "Fresnel Technologies, Inc",
        "St. Louis Biosciences",
        "Embry-Riddle Aeronautical",
        "OptiGrate / IPG Photonics",
        "#Brooks Automation Inc",
        "Boston Children�s Hospital",
    ],
)
def test_punctuation_in_an_organisation_name_is_not_standardised(name1):
    assert "G5-NAME-001" in issues(**{"Name 1": name1})


@pytest.mark.parametrize(
    "name1",
    [
        "Aura's Company",
        "Boston Children’s Hospital",
        "Turtle & Hughes",
        "J&J Vision",
    ],
)
def test_an_apostrophe_and_an_ampersand_are_allowed(name1):
    assert "G5-NAME-001" not in issues(**{"Name 1": name1})


@pytest.mark.parametrize(
    "name1",
    [
        "Chem Genes Corp",
        "Institute of Phys Research",
        "Foote Mem Hospital",
        "Marine Biol Station",
        "Standards Org of America",
    ],
)
def test_abbreviations_the_enrichment_expands_are_reported(name1):
    assert "G5-NAME-001" in issues(**{"Name 1": name1})


def test_unit_lines_follow_the_same_three_rules():
    uni = {"Name 1": "University of Florida"}
    assert "G5-NAME-002" in issues(**uni, **{"Name 2": "DEPARTMENT OF CHEMISTRY"})
    assert "G5-NAME-002" in issues(**uni, **{"Name 2": "Chemistry/Biochemistry"})
    assert "G5-NAME-002" not in issues(**uni, **{"Name 2": "Chemistry & Biochemistry"})
    assert "G5-NAME-002" in issues(**uni, **{"Name 2": "Dept of Chem"})
    assert "G5-NAME-002" not in issues(**uni, **{"Name 2": "Department of Chemistry"})


# -- Enrichment output: name punctuation removed, & and ' kept (2026-12-02) ----


@pytest.mark.parametrize(
    "before,after",
    [
        ("Merck & Co., Inc.", "Merck & Co Inc"),
        ("McKesson Medical-Surgical Inc.", "McKesson Medical Surgical Inc"),
        ("U.S.A.", "USA"),
        ("Aura's Company", "Aura's Company"),
        ("OptiGrate / IPG Photonics", "OptiGrate IPG Photonics"),
        ("#Brooks Automation Inc", "Brooks Automation Inc"),
        ("Sons,LLC", "Sons LLC"),
        ("***", "***"),  # nothing would be left: value kept
    ],
)
def test_strip_name_punctuation(before, after):
    from enrichment.names.text_utils import strip_name_punctuation

    assert strip_name_punctuation(before) == after


def test_a_stripped_name_raises_no_punctuation_issue():
    from enrichment.names.text_utils import strip_name_punctuation

    for name in ("Merck & Co., Inc.", "McKesson Medical-Surgical Inc.", "Veracyte, Inc."):
        assert "G5-NAME-001" not in issues(**{"Name 1": strip_name_punctuation(name)})


# -- G1-ADDR-003: every building word counts, streets named after one do not --


@pytest.mark.parametrize(
    "street2",
    [
        "FONDREN SCIENCE BUILDING",
        "Heroy Bldg",
        "Engineering Tower",
        "Lawrence House",
        "Moore Hall",
    ],
)
def test_a_building_in_a_street_line_is_a_sub_location(street2):
    assert "G1-ADDR-003" in issues(**{"Street 2": street2})


@pytest.mark.parametrize(
    "street1", ["WATER TOWER DR", "TWO TOWER PLACE", "VALLEY HOUSE DRIVE", "N I35E", "Tower Rd"]
)
def test_a_street_named_after_a_building_word_is_a_street(street1):
    assert "G1-ADDR-003" not in issues(**{"Street 1": street1, "House Number": "100"})


# -- G5 does not judge a name line that is address or contact content ---------


@pytest.mark.parametrize(
    "name2", ["PO BOX 4755", "DR. EMILY CARTER", "UNITED STATES", "ap@acme.com"]
)
def test_g5_skips_a_line_that_is_not_a_name(name2):
    got = issues(**{"Name 1": "Paper Money Guaranty", "Name 2": name2})
    assert "G5-NAME-002" not in got
    assert {"G1-CROSS-001", "G1-CROSS-003"} & set(got)


def test_g5_still_judges_a_real_unit_line_beside_an_address_line():
    got = issues(
        **{"Name 1": "Paper Money Guaranty", "Name 2": "PO BOX 4755", "Name 3": "ACCOUNTING SVCS"}
    )
    assert "G5-NAME-002" in got


# -- G5 does not judge an internal code; it judges the name behind one -------


def test_g5_skips_a_line_that_is_only_a_code():
    got = issues(**{"Name 1": "Genzyme Corporation", "Name 2": "Ref# E004120188"})
    assert "G1-NAME-013" in got
    assert "G5-NAME-002" not in got


def test_g5_judges_the_name_behind_a_leading_code():
    assert "G5-NAME-002" in issues(**{"Name 2": "P0557 EMPSC TECH BAYTOWN"})
    assert "G5-NAME-002" not in issues(**{"Name 2": "Lb169 - Manesh Gopinadhan"})


# -- G3-ADDR-013: a street written without its number still counts -----------


@pytest.mark.parametrize(
    "street2", ["Crystalline Dr", "Industrial Dr", "MICHAEL DRAKE DRIVE", "Grant St"]
)
def test_a_second_street_without_a_number_is_a_second_address(street2):
    assert "G3-ADDR-013" in issues(
        **{"Street 1": "Ivy Ln", "House Number": "35", "Street 2": street2}
    )


@pytest.mark.parametrize(
    "street2",
    [
        "Life Science Plaza",
        "Enter On Portland St",
        "Truck entrance on Coastwise St",
        "Loading Dock",
        "Smith Lab",
        "Ivy Lane",
    ],
)
def test_plazas_directions_and_the_same_street_are_not_a_second_address(street2):
    assert "G3-ADDR-013" not in issues(
        **{"Street 1": "Ivy Ln", "House Number": "35", "Street 2": street2}
    )


def test_a_typo_of_street_1_is_not_a_second_address():
    assert "G3-ADDR-013" not in issues(
        **{
            "Street 1": "VIA DEL CAMP COURT",
            "House Number": "16710",
            "Street 3": "VIA DEL CAMPO COURT",
        }
    )


# -- "Labs" is not reported: the enrichment never expands it (2026-12-03) -----


@pytest.mark.parametrize("name2", ["Zale Receiving Labs", "Charles River Labs"])
def test_labs_is_not_an_abbreviation_to_report(name2):
    assert "G5-NAME-002" not in issues(**{"Name 1": "Acme Analytical Inc", "Name 2": name2})


# -- "Lab" is an accepted form in every slot (2026-12-03) --------------------


@pytest.mark.parametrize(
    "over",
    [
        {"Name 1": "Lincoln Lab"},
        {"Name 1": "Acme Analytical Inc", "Name 2": "Central Testing Lab"},
        {
            "Name 1": "University of Florida",
            "Name 2": "Department of Chemistry",
            "Name 3": "Smith Lab",
        },
    ],
)
def test_lab_is_an_accepted_form(over):
    got = issues(**over)
    assert "G5-NAME-001" not in got
    assert "G5-NAME-002" not in got
