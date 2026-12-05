"""G4: invalid format or length."""

from __future__ import annotations

from api.models.enrichment import EnrichmentRecord
from enrichment.names.text_utils import country_to_iso_code, is_blank
from issues.checks import _POSTAL_FORMATS, _SAP_NAME_LIMIT, _names


def _detect_format(record: EnrichmentRecord, found: set[str]) -> None:
    # G4-NAME-015 — the combined name block exceeds the SAP 140-char limit.
    combined = sum(len(nm) for nm in _names(record) if nm)
    if combined > _SAP_NAME_LIMIT:
        found.add("G4-NAME-015")

    # G4-ADDR-026 — postal code present but does not match its country format.
    if not is_blank(record.postal_code):
        iso = country_to_iso_code(record.country_region_key)
        fmt = _POSTAL_FORMATS.get(iso) if iso else None
        if fmt and not fmt.match((record.postal_code or "").strip()):
            found.add("G4-ADDR-026")

    # G4-ADDR-027 — country present but not in canonical ISO 2-letter form.
    if not is_blank(record.country_region_key):
        raw = (record.country_region_key or "").strip()
        iso = country_to_iso_code(raw)
        if iso is None or raw.upper() != iso:
            found.add("G4-ADDR-027")
