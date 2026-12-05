"""`is_additive_completion`: which refused Name 1 proposals are the supplied
name completed. The cases are the Name 1 suggestions of the stress-200 run of
2026-12-03."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from enrichment.names.name_identity import is_additive_completion


@pytest.mark.parametrize(
    "supplied, proposed",
    [
        ("National Institute of Standards", "National Institute of Standards and Technology"),
        ("Hoag Memorial Hospital", "Hoag Memorial Hospital Presbyterian"),
        ("Ges Inc", "Global Equipment Services, Inc."),
        ("EMD Serono Research Institute Inc", "EMD Serono Research & Development Institute, Inc."),
        ("US Army", "United States Army"),
        ("Takeda Pharmaceutical U.S.A., Inc.", "TAKEDA PHARMACEUTICALS U.S.A., INC."),
    ],
)
def test_completed_or_expanded_names_pass(supplied, proposed):
    assert is_additive_completion(supplied, proposed)


@pytest.mark.parametrize(
    "supplied, proposed",
    [
        # A supplied word is lost.
        ("Quest Diagnostics Lee Memorial", "Quest Diagnostics"),
        ("Contra Costa County Sheriff's Crime", "Forensic Services Division"),
        ("Assay Depot Inc DBA Scientist Com", "Scientist.com"),
        ("JOHN F Kennedy Memorial Hospital", "JFK Memorial Hospital"),
        ("Army Ground Vehicle Systems Center", "DEVCOM Ground Vehicle Systems Center"),
        ("Methodist Hospital", "Methodist Dallas Medical Center"),
        # A place is added: one site of the organisation.
        ("University of Texas", "The University of Texas at Dallas"),
        ("Medical City Hospital", "Medical City Dallas Hospital"),
        ("UMASS", "University of Massachusetts Amherst"),
        # Too little supplied to anchor what is added.
        ("Nalco", "Nalco Energy Services"),
    ],
)
def test_narrowed_shortened_or_replaced_names_do_not(supplied, proposed):
    assert not is_additive_completion(supplied, proposed)


def test_the_records_own_city_is_not_a_narrowing():
    assert is_additive_completion(
        "University of Texas",
        "The University of Texas at Dallas",
        ("Dallas", "TX"),
    )
    assert is_additive_completion(
        "UMASS",
        "University of Massachusetts Amherst",
        ("Amherst", "MA"),
    )
