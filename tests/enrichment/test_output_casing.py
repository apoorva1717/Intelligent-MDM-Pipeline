"""Fix 5: one finalisation normaliser on every exit path.

Casing was applied inconsistently across the output. `smart_title_case` is a
whole-string rule — it refuses any value that is not entirely upper-case — and
it only ever ran on Name 1. Everything else was cased by accident or not at
all: City shipped "GAINESVILLE", Street 1 shipped "450 INDUSTRIAL WAY", and a
value the street-suffix map had partly corrected shipped half-cased as
"500 TECH Dr MS-4". Name 2, Care Of, Contact and Email were never cased.

The rule these tests pin:

* one normaliser, `normalise_output_fields`, invoked on every exit path —
  the normal path through `finalise`, the UC 0 merged-name-block path whose
  slots are rewritten after the classifier has run, and the batch-level
  fail-safe that never reaches `finalise` at all;
* casing is decided TOKEN by token, so a partly-corrected value is finished
  rather than skipped;
* casing changes letter case and nothing else — no apostrophe, comma, period,
  ampersand or hyphen is ever added, removed or rewritten;
* a registry-owned name is never re-cased;
* casing does not set a `*_changed` flag (Finalization Rule 5 option (b)) —
  the flags keep their meaning of "this field was enriched".
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from api.models.enrichment import EnrichmentOptions, EnrichmentRecord
from config import Settings
from enrichment.names.casing import normalise_case
from enrichment.pipeline.orchestrator import Orchestrator
from enrichment.pipeline.record import _init_result
from enrichment.pipeline.finalise import finalise, normalise_output_fields
from tests.conftest import seed
from tests.mocks.lei_mock import MockLEIClient
from tests.mocks.page_mock import MockPageFetcher

# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------


class _NoSearch:
    async def search(self, q, num_results=5, *, country=None):
        return []


class _EmptyLLM:
    async def extract_json(self, s, u, **k):
        return {}

    async def aclose(self):
        pass


class _OverflowLLM:
    """Answers the UC 0 overflow prompt with a confident "yes" and every other
    prompt with nothing, so a record's name block is merged at Stage 0 and
    then runs the tiers with no LLM help."""

    async def extract_json(self, system, user, **k):
        if "overflow" in system.lower() or "one continuous" in system.lower():
            return {
                "is_overflow": True,
                "confidence": "high",
                "reasoning": "Name 1 + Name 2 read as one company name",
            }
        return {}

    async def aclose(self):
        pass


class _CountingROR:
    """A ROR client that answers nothing and records every query, so a test can
    assert that no tier ran."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    async def call(
        self, name, country_code=None, country=None, city=None, state=None, **_ctx
    ) -> dict[str, Any]:
        self.queries.append(name)
        return {"matched": False, "score": 0.0}


def _orch(ror=None, llm=None):
    st = Settings()
    return Orchestrator(
        st,
        mock_clients={
            "ror": ror if ror is not None else _CountingROR(),
            "lei": MockLEIClient(st),
            "search": _NoSearch(),
            "page_fetcher": MockPageFetcher(),
            "llm": llm if llm is not None else _EmptyLLM(),
        },
    )


async def _run(orch, **record_kw):
    rec = EnrichmentRecord(record_id="t", country="US", **record_kw)
    resp = await orch.enrich_batch([rec], EnrichmentOptions(max_concurrency=1))
    return resp.results[0]


# ---------------------------------------------------------------------------
# Step 2 — the token caser
# ---------------------------------------------------------------------------


class TestTokenCasing:
    @pytest.mark.parametrize(
        "value,expected",
        [
            # The apostrophe cases. str.title() gives "Women'S" — the reason the
            # caser is written out rather than delegated to the stdlib.
            ("WOMEN'S HOSPITAL", "Women's Hospital"),
            ("O'BRIEN LABORATORIES", "O'Brien Laboratories"),
            # Mc prefix keeps its internal capital.
            ("MCDONALD RESEARCH", "McDonald Research"),
            # Plain upper-case street and city.
            ("450 INDUSTRIAL WAY", "450 Industrial Way"),
            ("GAINESVILLE", "Gainesville"),
            # Token level, not string level: "TECH" is cased even though "Dr" is
            # already correct, and "MS-4" carries a digit so it is left alone.
            ("500 TECH Dr MS-4", "500 Tech Dr MS-4"),
            # Hyphenated tokens are cased on each side.
            ("JEAN-YVES DUPONT", "Jean-Yves Dupont"),
        ],
    )
    def test_text_mode(self, value, expected):
        assert normalise_case(value, mode="text") == expected

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("ACME CORP GMBH", "Acme Corp GmbH"),
            ("HYDRAULICS INC", "Hydraulics Inc"),
            ("STERLING INDUSTRY LLC", "Sterling Industry LLC"),
            ("BRIGHAM AND WOMEN'S HOSPITAL", "Brigham and Women's Hospital"),
            # Acronyms survive.
            ("MRI DEPARTMENT", "MRI Department"),
            ("ICB&DD MASS SPECTROMETRY", "ICB&DD Mass Spectrometry"),
            ("AT&T LABS", "AT&T Labs"),
        ],
    )
    def test_name_mode(self, value, expected):
        assert normalise_case(value, mode="name") == expected

    @pytest.mark.parametrize(
        "value",
        [
            "Massachusetts Institute of Technology",
            "Brigham and Women's Hospital",
            "Coastal Diagnostics, Inc.",
            "Hochschule fuer Technik Stuttgart",
            "McIntyre",
            "500 Tech Dr MS-4",
        ],
    )
    def test_mixed_case_input_is_not_recased(self, value):
        """A token that already carries mixed case is intentional. Leave it."""
        assert normalise_case(value, mode="name") == value
        assert normalise_case(value, mode="text") == value

    @pytest.mark.parametrize("value", ["MS-4", "3M", "450", "24TH", "B-52"])
    def test_a_token_with_a_digit_is_untouched(self, value):
        assert normalise_case(value, mode="text") == value

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("COASTAL DIAGNOSTICS, INC.", "Coastal Diagnostics, Inc."),
            ("ADAMS AIR HYDRAULICS INC", "Adams Air Hydraulics Inc"),
            ("SMITH, JONES & CO.", "Smith, Jones & Co."),
            ("ST. LUKE'S MEDICAL CENTER", "St. Luke's Medical Center"),
        ],
    )
    def test_punctuation_is_preserved_exactly(self, value, expected):
        assert normalise_case(value, mode="name") == expected

    @pytest.mark.parametrize(
        "value",
        [
            "WOMEN'S HOSPITAL",
            "O'BRIEN LABORATORIES",
            "COASTAL DIAGNOSTICS, INC.",
            "500 TECH Dr MS-4",
            "SMITH, JONES & CO.",
            "  SPACED   OUT  VALUE  ",
        ],
    )
    def test_no_character_is_added_or_removed(self, value):
        """Casing changes letter case only — same length, same characters
        case-folded, same whitespace."""
        for mode in ("name", "text"):
            out = normalise_case(value, mode=mode)
            assert len(out) == len(value)
            assert out.lower() == value.lower()

    def test_directional_prefixes_and_legal_forms_keep_their_written_form(self):
        assert normalise_case("123 NW HIGH ST", mode="text") == "123 NW High St"
        assert normalise_case("PFIZER AG", mode="name") == "Pfizer AG"
        assert normalise_case("NOVO OY", mode="name") == "Novo Oy"


# ---------------------------------------------------------------------------
# Step 3 — field coverage
# ---------------------------------------------------------------------------


class TestFieldCoverage:
    def _result(self, **over: Any) -> dict[str, Any]:
        base = _init_result(EnrichmentRecord(record_id="t", country="US"))
        return seed(base, **over)

    def test_every_free_text_output_field_is_cased(self):
        r = self._result(
            name1_enriched="ADAMS AIR",
            name2_enriched="HYDRAULICS INC",
            name3_enriched="SNYDER LABORATORY",
            name4_enriched="BUILDING C WING",
            care_of_enriched="DR EMILY CARTER",
            contact_enriched="CHARLES FARBER",
            email_enriched="ORDERS@MERIDIANLABS.COM",
            street_cleaned="450 INDUSTRIAL WAY",
            street_2_cleaned="500 TECH Dr MS-4",
            street_3_cleaned="SUITE 200 EAST TOWER",
            street_4_cleaned="PARK PLACE",
            street_5_cleaned="LOADING DOCK B",
            city="GAINESVILLE",
            po_box_extracted="PO BOX 1200",
        )
        normalise_output_fields(r)
        assert r["name1_enriched"] == "Adams Air"
        assert r["name2_enriched"] == "Hydraulics Inc"
        assert r["name3_enriched"] == "Snyder Laboratory"
        assert r["name4_enriched"] == "Building C Wing"
        assert r["care_of_enriched"] == "Dr Emily Carter"
        assert r["contact_enriched"] == "Charles Farber"
        assert r["email_enriched"] == "orders@meridianlabs.com"
        assert r["street_cleaned"] == "450 Industrial Way"
        assert r["street_2_cleaned"] == "500 Tech Dr MS-4"
        assert r["street_3_cleaned"] == "Suite 200 East Tower"
        assert r["street_4_cleaned"] == "Park Place"
        assert r["street_5_cleaned"] == "Loading Dock B"
        assert r["city"] == "Gainesville"
        assert r["po_box_extracted"] == "PO Box 1200"

    def test_code_fields_are_left_as_codes(self):
        codes = {
            "country_region_key": "US",
            "region": "FL",
            "language_key": "EN",
            "postal_code": "32611",
            "account_group": "DRIT",
            "ecc_customer_number": "90000167",
        }
        r = self._result(**codes)
        normalise_output_fields(r)
        for k, v in codes.items():
            assert r[k] == v

    def test_a_registry_name_is_never_recased(self):
        r = self._result(
            name1_enriched="Massachusetts Institute of Technology",
            name2_enriched="DEPARTMENT OF CHEMISTRY",
            _registry_name_fields={"name1"},
        )
        normalise_output_fields(r)
        # Byte-identical: title-casing would give "Institute Of Technology".
        assert r["name1_enriched"] == "Massachusetts Institute of Technology"
        # A non-registry name in the same record is still cased.
        assert r["name2_enriched"] == "Department of Chemistry"

    def test_registry_name_survives_a_full_finalise(self):
        r = self._result(
            name1_enriched="Brigham and Women's Hospital",
            _registry_name_fields={"name1"},
            ror_id="https://ror.org/04b6nzv94",
        )
        out = finalise(r, time.monotonic())
        assert out["name1_enriched"] == "Brigham and Women's Hospital"


# ---------------------------------------------------------------------------
# Step 4 — casing does not set a changed flag
# ---------------------------------------------------------------------------


class TestChangedFlags:
    def test_a_casing_only_difference_does_not_set_the_flag(self):
        r = _init_result(
            EnrichmentRecord(
                record_id="t",
                country="US",
                name1="GAINESVILLE MEDICAL",
            )
        )
        seed(r, name1_enriched="GAINESVILLE MEDICAL")
        out = finalise(r, time.monotonic())
        assert out["name1_enriched"] == "Gainesville Medical"
        assert out["name1_changed"] is False

    def test_a_substantive_change_still_sets_the_flag(self):
        r = _init_result(
            EnrichmentRecord(
                record_id="t",
                country="US",
                name1="Mayo Clinic FLA",
            )
        )
        seed(r, name1_enriched="Mayo Clinic in Florida", _registry_name_fields={"name1"})
        out = finalise(r, time.monotonic())
        assert out["name1_changed"] is True


# ---------------------------------------------------------------------------
# Step 1 — every exit path
# ---------------------------------------------------------------------------


class TestExitPaths:
    @pytest.mark.asyncio
    async def test_uc0_merged_name_block_is_normalised(self):
        """Row 33: "Adams Air" + "HYDRAULICS INC" is the README's own UC 0
        example. The split is repaired rather than reported — the two
        fragments are one name, so they are merged, the tiers are asked about
        that name, and the settled value is written back across the block and
        cased on the way out."""
        ror = _CountingROR()
        r = await _run(
            _orch(ror=ror, llm=_OverflowLLM()),
            name1="Adams Air",
            name2="HYDRAULICS INC",
            street1="450 INDUSTRIAL WAY",
            city="GAINESVILLE",
        )
        # Tier 1 ran, and it was asked about the MERGED name — the whole
        # point of the merge. "Adams Air" alone matches nothing.
        assert ror.queries == ["Adams Air HYDRAULICS INC"]
        # 24 characters, so it fits one column and Name 2 empties.
        assert r.name1_enriched == "Adams Air Hydraulics Inc"
        assert r.name2_enriched is None
        # No code for having been split: a repaired split is not something a
        # reviewer has to act on, so the record carries only what its own
        # enrichment earned — here, the unresolved-name doubt.
        assert "overflow" not in (r.flag_codes or [])
        # ...and the rest of the record is normalised as always.
        assert r.street_cleaned == "450 Industrial Way"
        assert r.city == "Gainesville"

    @pytest.mark.asyncio
    async def test_the_normal_path_is_normalised(self):
        r = await _run(
            _orch(),
            name1="COASTAL DIAGNOSTICS, INC.",
            street1="500 TECH Dr MS-4",
            city="GAINESVILLE",
            email="ORDERS@MERIDIANLABS.COM",
            contact="CHARLES FARBER",
        )
        # The comma survives, and so does the casing of "Inc". The trailing
        # period does NOT: `strip_address_fragments` removes it during
        # preprocessing, which predates this fix and is out of its scope. Fix 5
        # only guarantees that CASING adds and removes nothing — see
        # `test_no_character_is_added_or_removed`.
        assert r.name1_enriched == "Coastal Diagnostics Inc"
        # "MS-4" is a mail stop and is routed to its own field, so the
        # cleaned street keeps only the street itself.
        assert r.street_cleaned == "500 Tech Dr"
        assert r.mail_stop == "4"
        assert r.city == "Gainesville"
        assert r.email_enriched == "orders@meridianlabs.com"
        assert r.contact_enriched == "Charles Farber"

    @pytest.mark.asyncio
    async def test_the_error_path_is_normalised(self):
        """An orchestrator exception returns the record rather than raising.
        It funnels through `finalise`, so it is normalised too."""

        class _Boom(_CountingROR):
            async def call(self, *a, **k):
                raise RuntimeError("ROR exploded")

        r = await _run(
            _orch(ror=_Boom()),
            name1="ACME CORP GMBH",
            city="GAINESVILLE",
            street1="450 INDUSTRIAL WAY",
        )
        assert r.enrichment_status == "failed"
        assert r.error
        assert r.city == "Gainesville"
        assert r.street_cleaned == "450 Industrial Way"
        # `name1_enriched` is None here: Rule 4 passthrough restores name2-4,
        # never name1, so a record that died inside Tier 1 has no output name.
        # That predates this fix and is not casing's to solve — the point of
        # this test is that the path reaches the normaliser at all.

    @pytest.mark.asyncio
    async def test_the_batch_fail_safe_path_is_normalised(self):
        """`enrich_batch` builds a result for a record whose task raised
        outright. That path never reaches `finalise` — it calls the normaliser
        itself."""
        orch = _orch()

        async def _explode(record, options, cache):
            raise RuntimeError("task died")

        orch._enrich_single = _explode  # type: ignore[assignment]
        rec = EnrichmentRecord(
            record_id="t", country="US", name1="ACME CORP GMBH", city="GAINESVILLE"
        )
        resp = await orch.enrich_batch([rec], EnrichmentOptions(max_concurrency=1))
        r = resp.results[0]
        assert r.enrichment_status == "failed"
        assert r.city == "Gainesville"

    @pytest.mark.asyncio
    async def test_no_output_field_is_fully_uppercase(self):
        """Coverage check: after the fix, the only upper-case output values are
        the code fields and genuine acronyms."""
        r = await _run(
            _orch(),
            name1="MERIDIAN LABS LLC",
            name2="HYDRAULICS INC",
            care_of="DR EMILY CARTER",
            contact="EMILY CARTER",
            email="ORDERS@MERIDIANLABS.COM",
            street1="450 INDUSTRIAL WAY",
            city="GAINESVILLE",
        )
        for field in (
            "name1_enriched",
            "name2_enriched",
            "care_of_enriched",
            "contact_enriched",
            "email_enriched",
            "street_cleaned",
            "city",
        ):
            val = getattr(r, field)
            if not val:
                continue
            assert val != val.upper() or not any(c.isalpha() for c in val), (
                f"{field} is still fully upper-case: {val!r}"
            )


class TestOneAcronymRule:
    """`_case_core` and `_case_segment` answer the acronym question once.

    Two casing implementations reached the same name: `smart_title_case` via
    `_case_segment`, and `normalise_output_fields` via `_case_core`. Only the
    first carried the four-letter rule, and the second runs LAST — so
    "VAMC REDDING VISN 21" left `smart_title_case` correct as
    "VAMC Redding VISN 21" and shipped as "Vamc Redding Visn 21". The rule is
    now defined once and consulted by both.
    """

    @pytest.mark.parametrize(
        "value,expected",
        [
            # The VA rows that surfaced it. Four letters, final pair carrying no
            # vowel — an acronym, not a word.
            ("VAMC REDDING VISN 21", "VAMC Redding VISN 21"),
            ("VAMC MIAMI VISN 8", "VAMC Miami VISN 8"),
            # The token that got the unpronounceable rule copied here originally.
            ("USDA - KERRVILLE MLRA OFFICE", "USDA - Kerrville MLRA Office"),
            ("UTSW MEDICAL CENTER", "UTSW Medical Center"),
        ],
    )
    def test_a_four_letter_acronym_survives_the_final_pass(self, value, expected):
        assert normalise_case(value, mode="name") == expected

    @pytest.mark.parametrize(
        "value,expected",
        [
            # The other half of the rule, and the reason the wordlist is asked
            # first: these all end in two consonants and are all words.
            ("FIRST NATIONAL BANK", "First National Bank"),
            ("WEST PARK LABS", "West Park Labs"),
            ("ACME TECH", "Acme Tech"),
            ("NORTH MILL WORKS", "North Mill Works"),
            # A four-letter word with a vowel in its final pair was never at risk.
            ("AMES RESEARCH CENTER", "Ames Research Center"),
            # A <=3-letter word. Its escape hatch is `_FORCE_TITLE_SHORT`, not
            # `_SHORT_ORG_WORDS` — `_case_core` does not consult the latter for a
            # token this short, which is why "SOUTHWEST GAS" shipped with one word
            # title-cased and one shouting.
            ("SOUTHWEST GAS", "Southwest Gas"),
            ("GAS TECHNOLOGY INSTITUTE", "Gas Technology Institute"),
        ],
    )
    def test_a_known_word_is_still_a_word(self, value, expected):
        assert normalise_case(value, mode="name") == expected

    @pytest.mark.parametrize(
        "token,keeps_supplied_case",
        [
            ("VAMC", True),
            ("VISN", True),
            ("UTSW", True),
            ("MLRA", True),
            ("BANK", False),
            ("LABS", False),
            ("MASS", False),
            ("WING", False),
            ("AMES", False),
        ],
    )
    def test_the_two_paths_agree_token_by_token(self, token, keeps_supplied_case):
        # The invariant the shared rule exists to hold. Asserted on tokens
        # rather than whole strings: `smart_title_case` and `normalise_case`
        # differ on other things (an "&"-joined token, a <=3-letter token in
        # name mode), and those divergences are deliberate and separate.
        from enrichment.names.title_case import _case_segment

        assert _case_segment(token) == normalise_case(token, mode="name")
        assert (_case_segment(token) == token) is keeps_supplied_case


class TestMemExpansion:
    """ "W A FOOTE MEM HOSPITAL" — the middle position is the only safe one.

    Whitespace is required on both sides. Leading or standalone, "MEM" is far
    more likely to be an acronym or a code than the word "Memorial", and this
    map has no way to tell them apart.
    """

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("W A FOOTE MEM HOSPITAL", "W A Foote Memorial Hospital"),
            ("Foote Mem Hospital", "Foote Memorial Hospital"),
        ],
    )
    def test_the_middle_position_expands(self, value, expected):
        from enrichment.names.text_utils import expand_abbreviations

        assert normalise_case(expand_abbreviations(value), mode="name") == expected

    @pytest.mark.parametrize(
        "value",
        [
            "MEM",  # standalone
            "MEM Hospital",  # leading
            "Huntsville Mem",  # trailing
            "MEMPHIS CLINIC",  # not the token at all
        ],
    )
    def test_standalone_leading_and_trailing_are_left_alone(self, value):
        from enrichment.names.text_utils import expand_abbreviations

        assert "Memorial" not in (expand_abbreviations(value) or "")


class TestASlashJoinsTwoIndependentlyCasedSegments:
    """Records 13333689 and 13337503 supplied "CALM/UCSD" and shipped
    "Calm/ucsd" — two acronyms mangled into one half-shouting word.

    Each half is cased correctly on its own: `CALM` reads as an acronym by
    shape (four letters ending in two consonants) and `UCSD` is allow-listed.
    Joined, the casers saw a single token that is not uniformly an acronym,
    title-cased it, and everything after the "/" went lower-case. The hyphen
    was already treated as a joiner ("DANA-FARBER" -> "Dana-Farber"); "/" is
    the same relationship written with a different character.

    Both casing paths split on it, through one shared definition — a
    separator handled in only one of them is a token the pass that runs last
    re-cases wrong on the way out, which is the bug `_shape_says_acronym` was
    factored out to end.
    """

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("CALM/UCSD", "CALM/UCSD"),
            ("UCLA/USC", "UCLA/USC"),
            ("LABORATORY/STE 150", "Laboratory/STE 150"),
            ("CHEMISTRY/BIOLOGY", "Chemistry/Biology"),
            # Regressions: the joiners that already worked, and the whole-value
            # rules that must not notice the change.
            ("DANA-FARBER", "Dana-Farber"),
            ("MCINTYRE", "McIntyre"),
            ("STERLING INDUSTRY LLC", "Sterling Industry LLC"),
            ("VAMC REDDING VISN 21", "VAMC Redding VISN 21"),
        ],
    )
    def test_smart_title_case_cases_each_segment(self, value, expected):
        from enrichment.names.title_case import smart_title_case

        assert smart_title_case(value) == expected

    @pytest.mark.parametrize(
        "value,expected",
        [
            ("CALM/UCSD", "CALM/UCSD"),
            ("LABORATORY/STE", "Laboratory/STE"),
            ("TECHNOLOGY-NIST", "Technology-NIST"),
            ("ICB&DD", "ICB&DD"),
        ],
    )
    def test_the_output_pass_agrees_with_it(self, value, expected):
        from enrichment.names.casing import _case_core

        assert _case_core(value, mode="name", first=True) == expected

    def test_a_mixed_case_value_is_left_alone(self):
        """Harbor/UCLA arrives already cased — neither path may touch it."""
        from enrichment.names.casing import _case_core
        from enrichment.names.title_case import smart_title_case

        assert smart_title_case("Harbor/UCLA") == "Harbor/UCLA"
        assert _case_core("Harbor/UCLA", mode="name", first=True) == "Harbor/UCLA"

    def test_casing_still_changes_nothing_but_letter_case(self):
        """The module's standing rule, restated for the new separator: the
        split must rejoin on the character it split at."""
        from enrichment.names.title_case import smart_title_case

        for value in ("CALM/UCSD", "A/B", "LABORATORY/STE 150", "X//Y"):
            out = smart_title_case(value)
            assert out is not None
            assert out.lower() == value.lower()
