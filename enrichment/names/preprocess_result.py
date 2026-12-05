"""The preprocessing result container and the slot names it uses."""

from __future__ import annotations

from dataclasses import dataclass, field

from enrichment.web.domain_resolver import EMAIL_SEPARATOR, split_emails

# The address block, in slot order. Name slots come from ``enrichment.names.name_slots``
# so every name rule shares one definition; the street block is local because
# nothing outside preprocessing walks it.
STREET_SLOTS: tuple[str, ...] = (
    "street1",
    "street2",
    "street3",
    "street4",
    "street5",
)


@dataclass
class PreprocessResult:
    name1: str | None = None
    name2: str | None = None
    name3: str | None = None
    name4: str | None = None
    name5: str | None = None
    care_of: str | None = None
    contact: str | None = None
    email: str | None = None
    street1: str | None = None
    street2: str | None = None
    street3: str | None = None
    street4: str | None = None
    street5: str | None = None
    # A named building pulled out of a name field (e.g. "Neil Armstrong
    # Operations and Checkout Building"). Routed to the Building output by
    # the orchestrator — it is a physical location, not a department.
    building: str | None = None
    use_cases: list[int] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    # Names where UC 11 normalised a DBA variant to "DBA". Downstream
    # tiers must not strip the marker — if an LLM canonicalisation drops
    # it, finalise() re-prepends "DBA " to the enriched value.
    dba_fields: set[str] = field(default_factory=set)
    # UC 15 (Case A): preprocessing extracted a person from a c/o or
    # ATTN prefix on Name 2 and the field is now empty. Tier 2A will
    # naturally fire on (name2=null, contact set, domain), but we
    # surface the flag explicitly so callers / tests can assert it.
    trigger_dept_lookup: bool = False
    # A person name was extracted from Name 1 (the institution slot), leaving
    # Name 1 empty. The orchestrator uses this to run a person-affiliation
    # web lookup so the discovered institution + department can be fetched.
    name1_was_person: bool = False
    # Name slots holding a value one of the street→name routers fetched out of
    # a STREET field, rather than a value supplied in the name block. Resolved
    # from `street_sourced_values` at the very end of preprocess_record, once
    # UC 14 packing and the UC 12 dedupe have settled which slot holds what.
    names_from_street: set[str] = field(default_factory=set)
    # The values those routers moved, recorded as each one fires. Values and
    # not slot names, because the packing moves a value between slots — a slot
    # recorded at routing time would name the wrong value by the end.
    street_sourced_values: list[str] = field(default_factory=list)
    #: Values UC 16 split out of Name 1, recorded as the split fires. Values
    #: and not slot names, for the same reason `street_sourced_values` is:
    #: UC 14's pack moves a value between slots after the split, and a slot
    #: recorded at split time would name the wrong value by the end.
    split_values: list[str] = field(default_factory=list)
    #: Resolved at the very end, alongside `names_from_street`: slot ->
    #: `dept_block` origin, for the slots whose value did not simply stay
    #: where the record put it. Empty for a record that arrived intact.
    slot_origins: dict[str, str] = field(default_factory=dict)
    # A site qualifier taken off a name slot whose place CONTRADICTS the
    # record's own city/state — "Veracyte, Inc. - South San Francisco, CA" on
    # a record addressed in Pine Brook, NJ. The qualifier comes off the name
    # either way (it is not part of the organisation's name, and carrying it
    # there is why no registry matches), but the two places are a question
    # only a steward can settle, so the finding is handed up rather than
    # dropped with the text. Rendered as `name-states-another-site`; the first
    # such conflict wins, and it reads "Name 2 states X; record says Y".
    site_conflict: str | None = None

    def note(self, uc: int, reason: str) -> None:
        if uc not in self.use_cases:
            self.use_cases.append(uc)
        self.flags.append(reason)

    def add_email(self, address: str) -> str:
        """Record *address* in ``email``, keeping every address already there.

        Returns ``"new"`` (the field was empty), ``"duplicate"`` (this address
        is already on the record) or ``"conflict"`` (a DIFFERENT address was
        already captured) — the caller raises ``email-conflict`` on the last.

        A conflict APPENDS, and that is the whole point of this method. Both
        addresses are the record's own and the pipeline has no basis for
        choosing between them: "USE6-INVOICES@SHELL.COM" in a name column and
        "email invoices to: USG5-Invoices@Shell.com" in a street line are two
        routing addresses one Shell record carries, not one right answer and
        one mistake. Keeping the first and abandoning the second lost the
        second — left in a Name column, where no consumer looks for an email,
        or (UC 15) discarded with the slot. Both ship, in the column that
        means "email", and the flag asks a steward which one the mail is for.

        ``enrichment.web.domain_resolver`` reads the column back the same way, so a
        second address does not change what any domain or affiliation lookup
        resolves — those take the first (:func:`~enrichment.web.domain_resolver.
        first_email`).
        """
        candidate = (address or "").strip()
        if not candidate:
            return "empty"
        existing = split_emails(self.email)
        if not existing:
            # A non-blank field holding something that does not parse as an
            # address is still what the record states; it is not overwritten.
            raw = (self.email or "").strip()
            existing = [raw] if raw else []
        if not existing:
            self.email = candidate
            return "new"
        if any(e.lower() == candidate.lower() for e in existing):
            return "duplicate"
        self.email = EMAIL_SEPARATOR.join([*existing, candidate])
        return "conflict"
