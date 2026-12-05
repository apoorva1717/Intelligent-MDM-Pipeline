"""The address result container and the street-type and directional abbreviation tables."""

from __future__ import annotations

from dataclasses import dataclass, field

STREET_TYPE_ABBREVIATIONS: dict[str, str] = {
    "STREET": "St",
    "STR": "St",
    "AVENUE": "Ave",
    "AVE": "Ave",
    "BOULEVARD": "Blvd",
    "BLVD": "Blvd",
    "DRIVE": "Dr",
    "DR": "Dr",
    "ROAD": "Rd",
    "RD": "Rd",
    "LANE": "Ln",
    "LN": "Ln",
    "COURT": "Ct",
    "CT": "Ct",
    "HIGHWAY": "Hwy",
    "HWY": "Hwy",
    "PARKWAY": "Pkwy",
    "PKWY": "Pkwy",
    "ROUTE": "Rte",
    "RT": "Rte",
}


DIRECTIONAL_ABBREVIATIONS: dict[str, str] = {
    "NORTHWEST": "NW",
    "NORTHEAST": "NE",
    "SOUTHWEST": "SW",
    "SOUTHEAST": "SE",
    "NORTH": "N",
    "SOUTH": "S",
    "EAST": "E",
    "WEST": "W",
}


@dataclass
class AddressResult:
    street_cleaned: str | None = None
    street_2_cleaned: str | None = None
    street_3_cleaned: str | None = None
    street_4_cleaned: str | None = None
    street_5_cleaned: str | None = None
    suite: str | None = None
    building: str | None = None
    floor: str | None = None
    room: str | None = None
    unit: str | None = None
    mail_stop: str | None = None
    po_box_extracted: str | None = None
    care_of_enriched: str | None = None
    unloading_point: str | None = None
    mail_code: str | None = None
    # Department detected in an address field (via c/o + Attn payload or
    # LLM residual). The orchestrator places it into the first empty
    # name slot (name2, then name3); see ``merge_into_result``.
    department_addendum: str | None = None
    # Inferred city/state/zip when a full address was crammed into one
    # field. The orchestrator only populates the record's empty slots.
    city_inferred: str | None = None
    state_inferred: str | None = None
    zip_inferred: str | None = None
    unclear_address_info: str | None = None
    # Name-field values rewritten by the address stage. When a street
    # address that a later tier wrote into a name field (e.g. "104 Rhines
    # Hall" in Name 2) is pulled out into a street slot, the cleaned
    # remainder — or ``None`` when the whole value was an address — is
    # recorded here so the orchestrator can update the name output and
    # mark the slot cleared. See ``merge_into_result``.
    name_overrides: dict[str, str | None] = field(default_factory=dict)
    address_issues: list[str] = field(default_factory=list)

    def issue(self, code: str) -> None:
        if code not in self.address_issues:
            self.address_issues.append(code)
