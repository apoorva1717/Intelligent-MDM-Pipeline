"""A person's name behind a leading code ("Lb169 - Manesh Gopinadhan", record
13210802) is a person candidate, and goes to Contact once it is classified."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from enrichment.names.rules.person_screen import find_suspicious_plain_names
from enrichment.names.preprocess import preprocess_record


_EMPTY = dict(name3=None, contact=None, email=None, street1=None, street2=None, street3=None)


def test_name_behind_a_leading_code_is_a_person_candidate():
    found = find_suspicious_plain_names(
        "Exxonmobil Research & Engineering",
        "Co",
        "Lb169 - Manesh Gopinadhan",
    )
    assert found == ["Manesh Gopinadhan"]


def test_line_without_a_code_is_read_as_before():
    assert find_suspicious_plain_names("Acme Corp", "Dept of Chemistry") == []
    assert find_suspicious_plain_names("Acme Corp", "Manesh Gopinadhan") == ["Manesh Gopinadhan"]


def test_classified_person_behind_a_code_moves_to_contact():
    res = preprocess_record(
        name1="Exxonmobil Research & Engineering Co",
        name2="Lb169 - Manesh Gopinadhan",
        **_EMPTY,
        llm_person_verdicts={"manesh gopinadhan": "person"},
    )
    assert res.contact == "Manesh Gopinadhan"
    assert not res.name2


def test_unclassified_name_behind_a_code_stays_in_the_name_block():
    res = preprocess_record(
        name1="Exxonmobil Research & Engineering Co",
        name2="Lb169 - Manesh Gopinadhan",
        **_EMPTY,
    )
    assert res.name2 == "Manesh Gopinadhan"
    assert not res.contact
