"""Three address-stage rules reported on real rows:

* a room identifier is not a mail code ("Room SCR1-2220", record 13349076);
* a line that ends in a dock is the unloading point ("Uboat Lab Main Dock",
  record 13335139);
* the same street line with and without its house number is one line
  (record 13011036).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from enrichment.address.address_processing import process_address


async def stage(**streets):
    values = {"street": None, "street_2": None, "street_3": None}
    values.update(streets)
    return await process_address(
        record_id="ADDR",
        name1="Example Hospital",
        name2=None,
        name3=None,
        city="Houston",
        state="TX",
        zip_code="77054",
        country="US",
        po_box=None,
        care_of_enriched=None,
        llm_client=None,
        **values,
    )


@pytest.mark.asyncio
async def test_room_identifier_is_not_taken_as_a_mail_code():
    res = await stage(
        street="7455 FANNIN STREET",
        street_2="1st Floor - Room SCR1-2220",
    )
    assert res.room == "SCR1-2220"
    assert res.floor == "1"
    assert res.mail_code is None
    assert res.street_cleaned == "7455 Fannin St" or res.street_cleaned == "7455 FANNIN St"
    assert res.street_2_cleaned is None


@pytest.mark.asyncio
async def test_bare_mail_code_is_still_extracted():
    res = await stage(street="100 Main St", street_2="MC1234")
    assert res.mail_code == "MC1234"


@pytest.mark.asyncio
async def test_line_ending_in_a_dock_is_the_unloading_point():
    res = await stage(street="39000 BOB HOPE DR", street_2="UBOAT LAB MAIN DOCK")
    assert res.unloading_point == "UBOAT LAB MAIN DOCK"
    assert res.street_2_cleaned is None


@pytest.mark.asyncio
async def test_street_line_that_mentions_a_dock_keeps_its_street():
    res = await stage(street="300 Tech Park Dr NEAR LOADING DOCK B")
    assert res.unloading_point is None
    assert res.street_cleaned.startswith("300 Tech Park Dr")


@pytest.mark.asyncio
async def test_same_line_without_its_house_number_is_a_duplicate():
    res = await stage(street="6860 N Dallas Pkwy", street_2="N DALLAS PKWY")
    assert res.street_cleaned == "6860 N Dallas Pkwy"
    assert res.street_2_cleaned is None
    assert "G3-ADDR-012" in res.address_issues


@pytest.mark.asyncio
async def test_different_street_lines_are_both_kept():
    res = await stage(street="6860 N Dallas Pkwy", street_2="N Central Expy")
    assert res.street_2_cleaned
