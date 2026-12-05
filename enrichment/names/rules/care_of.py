"""UC 15: c/o and ATTN lines, named buildings and site fragments in name slots."""

from __future__ import annotations

import re

from enrichment.names.name_slots import DEPT_SLOTS
from enrichment.names.preprocess_result import PreprocessResult
from enrichment.names.rules.common import (
    _CO_ATTN_PREFIX_RE,
    _DEPT_KEYWORDS_RE,
    _DEPT_LEAD_RE,
    _LEGAL_SUFFIX_RE,
    _is_ap_reference,
    _is_recg_reference,
    _looks_like_name_content,
    _named_building,
    _segment_is_address,
)
from enrichment.names.rules.contacts import _ORG_SIGNAL_RE, _PLAIN_NAME_RE, _TITLE_PREFIX_RE
from enrichment.names.rules.emails import _EMAIL_RE

# Parenthetical noise (e.g. "(guest)", "(visitor)") stripped from the
# payload after prefix removal but before classification.
_PARENTHETICAL_NOISE_RE = re.compile(r"\s*\([^)]*\)\s*")


# A value made up ENTIRELY of location-descriptor + identifier groups —
# "Wing C", "Annex D Pod 2", "Bay 4", "Floor 3 Room 12". These are address
# sub-locations, not organisational names, and are moved verbatim (as one
# unit) to an empty street slot. Each identifier must look like an identifier
# (contains a digit, or is 1-2 chars) so "Wing Commander" is NOT matched.
_LOC_DESCRIPTORS = (
    r"Wing|Annex|Pod|Bay|Block|Module|Dock|Gate|Level|Hall|Pavilion|Tower|"
    r"Suite|Ste|Unit|Floor|Fl|Room|Rm|Bldg|Building|Mail\s*Stop|MS"
)


_LOC_ID = r"(?:[\w]*\d[\w]*|[A-Za-z]{1,2})"


# Descriptor and identifier may be separated by whitespace OR a hyphen
# ("Wing C", "Wing-C", "Pod-2").
_LOCATION_FRAGMENT_RE = re.compile(
    rf"^(?:(?:{_LOC_DESCRIPTORS})\.?[\s\-]+{_LOC_ID}\b[\s,]*)+$",
    re.IGNORECASE,
)


def _location_fragment(text: str | None) -> str | None:
    """Return the trimmed value when *text* is purely location sub-locations
    (e.g. "Wing C", "Annex D Pod 2"), else None."""
    if not text or not text.strip():
        return None
    stripped = re.sub(r"\s+", " ", text.strip())
    return stripped if _LOCATION_FRAGMENT_RE.match(stripped) else None


# A campus / site label sitting in a name field — "Sarasota Campus", "West
# Campus", "Golden Colorado Campus", "Oxford Science Park". A campus says
# WHERE the organisation sits, not which part of it this record is, so it is
# an address line and belongs in a street slot, never in the Name block.
#
# The designator must be the TRAILING word, with one to three qualifying words
# in front of it. That is what separates a site label from a department that
# merely happens to sit on a campus ("Campus Health Services", "Campus Store",
# "North Campus Research Complex"), which stays a Name value.
_SITE_DESIGNATOR = r"Campus|Science\s+Park|Research\s+Park|Technology\s+Park|Business\s+Park"


_SITE_FRAGMENT_RE = re.compile(
    rf"^(?:[\w&'’\-\.]+\s+){{1,3}}(?:{_SITE_DESIGNATOR})$",
    re.IGNORECASE,
)


def _site_fragment(text: str | None) -> str | None:
    """Return the trimmed value when *text* is a bare campus / science-park
    site label ("Sarasota Campus"), else None.

    A value carrying a house number or a street type ("1700 Campus Dr",
    "Campus Box 7212") is a street line the address extractor already routes,
    and a value with a department signal is a unit of the organisation — both
    return None.
    """
    if not text or not text.strip():
        return None
    stripped = re.sub(r"\s+", " ", text.strip())
    if "," in stripped or "|" in stripped:
        return None
    if re.match(r"^\d", stripped):
        return None
    if _DEPT_KEYWORDS_RE.search(stripped) or _DEPT_LEAD_RE.match(stripped):
        return None
    if _segment_is_address(stripped) or _named_building(stripped):
        return None
    return stripped if _SITE_FRAGMENT_RE.match(stripped) else None


# "Services" as the trailing word (e.g. "Fabrication Outage Services").
_TRAILING_SERVICES_RE = re.compile(r"\bServices\s*$", re.IGNORECASE)


# Job titles that, even without a c/o prefix, indicate the value is
# metadata about a person rather than a sub-organisation.
_JOB_TITLE_TAIL_RE = re.compile(
    r"\b("
    r"Manager|Director|Supervisor|Coordinator|Specialist|"
    r"Officer|Lead|Head|Chair|Administrator|Analyst|"
    r"Representative|Executive|Foreman|Assistant|"
    r"Buyer|Planner|Controller"
    r")\s*$",
    re.IGNORECASE,
)


# Title prefix used for the contact-vs-care_of split (Case A).
_TITLE_STRIP_RE = re.compile(
    r"^\s*(?:Dr|Prof|Professor|Mr|Mrs|Ms|Mx|Sir|Ir|Engr|Rev|Hon)\.?\s+",
    re.IGNORECASE,
)


def _strip_co_attn_prefix(text: str) -> tuple[str, bool]:
    """Return (payload, had_prefix). Prefix is stripped at most once."""
    if not text:
        return text, False
    m = _CO_ATTN_PREFIX_RE.match(text)
    if not m:
        return text.strip(), False
    return text[m.end() :].strip(), True


def _strip_parenthetical_noise(text: str) -> str:
    # Strips parenthetical noise like "(guest)" and tidies surrounding
    # whitespace. Does NOT strip trailing periods — they're load-bearing
    # for legal suffixes like "Inc." that Case B relies on.
    cleaned = _PARENTHETICAL_NOISE_RE.sub(" ", text)
    return re.sub(r"\s+", " ", cleaned).strip(" ,;:-")


# A name field that OPENS with a bracketed span, then carries more text:
# "(Julius-Maximilians Universität Würzburg) Gieshügeler Str.46".
_LEADING_BRACKET_RE = re.compile(r"^\s*[(\[{]([^(){}\[\]]*)[)\]}]\s*(.+)$", re.DOTALL)


def _leading_bracketed_name(value: str | None) -> tuple[str, str] | None:
    """Split "(Org) rest" into ``(org, rest)`` when the org is in the brackets.

    UC 12 drops a bracketed span because a TRAILING one is a disambiguator
    ("3M (Detroit)"). A LEADING one is the opposite shape: the typist opened
    with the organisation and ran the address on after it, so dropping the
    span would keep the street and throw the name away.

    Returns None unless the value opens with a closed bracket, has text after
    it, and the bracketed content reads as name-block content — so
    "(guest) John Smith" and "(US) Widgets Ltd" fall through to the plain
    strip. Position alone is not enough; what is inside has to be a name.
    """
    if not value:
        return None
    m = _LEADING_BRACKET_RE.match(value)
    if not m:
        return None
    inner = re.sub(r"\s+", " ", m.group(1)).strip(" ,;:-/|")
    rest = re.sub(r"\s+", " ", m.group(2)).strip(" ,;:-/|")
    if not inner or not rest:
        return None
    if not _looks_like_name_content(inner):
        return None
    return inner, rest


def _is_department_payload(text: str) -> bool:
    if not text:
        return False
    if _DEPT_KEYWORDS_RE.search(text):
        return True
    if _is_ap_reference(text):
        return True
    if _is_recg_reference(text):
        return True
    if _TRAILING_SERVICES_RE.search(text):
        return True
    return False


def _has_legal_suffix(text: str) -> bool:
    return bool(text and _LEGAL_SUFFIX_RE.search(text))


# Long-form legal-entity suffixes → canonical abbreviation. These long
# forms are unambiguous legal designators (a name never contains
# "Aktiengesellschaft" or "Incorporated" as a distinctive word), so they
# are collapsed to the short form during preprocessing. This keeps a name
# like "Carl Zeiss Aktiengesellschaft" on the SAME enrichment path as its
# sibling "Carl Zeiss AG": both then feed the identical string into ROR,
# the company-canonical LLM, the SERP query, and search-term derivation.
# Without it the long form misses ROR, passes the raw suffix into the web
# search, and resolves to an unrelated site.
_LEGAL_LONGFORM_SUBS = [
    (re.compile(r"\bGesellschaft\s+mit\s+beschr[äa]nkter\s+Haftung\b", re.IGNORECASE), "GmbH"),
    (re.compile(r"\bLimited\s+Liability\s+Company\b", re.IGNORECASE), "LLC"),
    (re.compile(r"\bLimited\s+Liability\s+Partnership\b", re.IGNORECASE), "LLP"),
    (re.compile(r"\bAktiengesellschaft\b", re.IGNORECASE), "AG"),
    (re.compile(r"\bIncorporated\b", re.IGNORECASE), "Inc"),
    (re.compile(r"\bCorporation\b", re.IGNORECASE), "Corp"),
]


def _normalise_legal_suffix(text: str | None) -> tuple[str, bool]:
    """Collapse long-form legal suffixes to their canonical abbreviation.

    Returns ``(normalised_text, changed)``. Bare ambiguous words
    ("Limited", "Company") are intentionally left alone — they appear as
    real name components ("Limited Brands", "The Walt Disney Company").
    """
    if not text:
        return text or "", False
    out = text
    for pat, repl in _LEGAL_LONGFORM_SUBS:
        out = pat.sub(repl, out)
    out = re.sub(r"\s+", " ", out).strip()
    return out, out != text


def _is_job_title(text: str) -> bool:
    return bool(text and _JOB_TITLE_TAIL_RE.search(text))


def _strip_title(name: str) -> str:
    return _TITLE_STRIP_RE.sub("", name).strip()


def _extract_co_attn_from_slot(
    res: PreprocessResult,
    slot: str,
    llm_person_verdicts: dict[str, str],
) -> bool:
    """Apply the 5-case c/o + ATTN classifier to one department slot.

    Mutates *res* in place. Returns True if the slot was rewritten or
    cleared so the caller can skip the legacy UC 7 Pattern A loop for
    that field.

    Runs for every slot below Name 1: a "c/o" or "ATTN:" prefix is just as
    likely to land in Name 3 or Name 4 as in Name 2 — the SAP entry order
    decides which, and the routing decision is identical either way. Name 1
    is excluded because it holds the organisation, not routing text.
    """
    val = getattr(res, slot)
    if not val or not val.strip():
        return False

    payload, had_prefix = _strip_co_attn_prefix(val)
    payload = _strip_parenthetical_noise(payload)
    if not payload:
        # Prefix-only value ("Attn:") — nothing to route, just clear it.
        if had_prefix:
            setattr(res, slot, None)
            res.note(15, f"{slot} cleared — prefix only, no payload")
            return True
        return False

    # ── Case D: Email ────────────────────────────────────────────────
    email_match = _EMAIL_RE.search(payload)
    if email_match:
        email = email_match.group(0)
        payload_is_just_email = re.sub(r"\s+", " ", payload).strip() == email
        if had_prefix or payload_is_just_email:
            outcome = res.add_email(email)
            if outcome == "conflict":
                # Both are kept. This branch used to record neither — it
                # flagged the conflict and then cleared the slot regardless,
                # so the address it had just refused to write went nowhere.
                res.note(
                    15,
                    f"Case D: second email '{email}' in {slot} — kept "
                    f"alongside the address already captured, flag for review",
                )
                if "email-conflict" not in res.flags:
                    res.flags.append("email-conflict")
            else:
                res.note(15, f"Case D: email extracted from {slot} ({email})")
            setattr(res, slot, None)
            return True

    # ── No prefix: only Case E (clear job title) fires ───────────────
    if not had_prefix:
        if _is_job_title(payload):
            _set_care_of(res, slot, payload)
            setattr(res, slot, None)
            res.note(15, f"Case E: job title routed to care_of ({payload!r})")
            return True
        return False

    # ── Case C: Department / Functional Unit ─────────────────────────
    if _is_department_payload(payload):
        setattr(res, slot, payload)
        res.note(15, f"Case C: department/unit kept in {slot} (prefix stripped, was {val!r})")
        return True

    # ── Case B: Company ──────────────────────────────────────────────
    if _has_legal_suffix(payload):
        _set_care_of(res, slot, payload)
        setattr(res, slot, None)
        res.note(15, f"Case B: company routed to care_of ({payload!r})")
        return True

    # ── Case A: Person ───────────────────────────────────────────────
    # Slash-separated payload — pull the leading segment if it looks
    # like a person name, flag the trailing remainder for manual review.
    flagged_slash = False
    candidate = payload
    if "/" in payload:
        before = payload.split("/", 1)[0].strip()
        if before:
            candidate = before
            flagged_slash = True

    has_title = bool(_TITLE_PREFIX_RE.match(candidate))
    verdict_person = (
        candidate.lower() in llm_person_verdicts
        and llm_person_verdicts[candidate.lower()] == "person"
    )
    # 2-3 capitalised words, no org-signal, no job-title tail — when
    # the user has explicitly typed a c/o or ATTN prefix the shape is
    # strong enough evidence on its own (the LLM verdict path remains
    # for borderline values like single-token surnames).
    is_plain_name = (
        bool(_PLAIN_NAME_RE.match(candidate))
        and not _ORG_SIGNAL_RE.search(candidate)
        and not _is_job_title(candidate)
    )

    if has_title or is_plain_name or verdict_person:
        care_of_value = candidate
        contact_value = _strip_title(candidate) or candidate
        if (
            res.contact
            and res.contact.strip()
            and res.contact.strip().lower() != contact_value.lower()
        ):
            res.note(
                15,
                f"Case A: person '{contact_value}' in {slot} but Contact already populated — flag for review",
            )
            res.flags.append("contact-conflict")
        else:
            res.contact = contact_value
        _set_care_of(res, slot, care_of_value)
        setattr(res, slot, None)
        # The department lookup's precondition is an empty Name 2. Clearing a
        # lower slot does not create one, so only Name 2 triggers it.
        if slot == "name2":
            res.trigger_dept_lookup = True
        if flagged_slash:
            res.flags.append(
                f"{slot} had slash-separated payload — only leading person "
                f"name retained ({candidate!r}); remainder needs manual review"
            )
        res.note(15, f"Case A: person routed to care_of+contact ({candidate!r})")
        return True

    # ── Case E: Fallback ─────────────────────────────────────────────
    _set_care_of(res, slot, payload)
    setattr(res, slot, None)
    res.note(15, f"Case E: unclassified payload routed to care_of ({payload!r})")
    return True


def _set_care_of(res: PreprocessResult, slot: str, value: str) -> None:
    """Write *value* to care_of, or flag when a different one is already there.

    With the classifier running across every department slot, two slots can
    each produce a c/o payload. The first one wins — Name 2 is scanned before
    Name 3 — and the loser is reported rather than silently dropped.
    """
    existing = (res.care_of or "").strip()
    if existing and existing.lower() != value.strip().lower():
        res.note(
            15,
            f"c/o payload {value!r} from {slot} discarded — Care Of already holds {existing!r}",
        )
        res.flags.append("care-of-conflict")
        return
    res.care_of = value


def _extract_co_attn_from_names(
    res: PreprocessResult,
    llm_person_verdicts: dict[str, str],
) -> set[str]:
    """Run the c/o + ATTN classifier across every department slot.

    Returns the set of slots it handled, so the caller can skip the legacy
    UC 7 Pattern A loop for exactly those fields.
    """
    handled: set[str] = set()
    for slot in DEPT_SLOTS:
        if _extract_co_attn_from_slot(res, slot, llm_person_verdicts):
            handled.add(slot)
    return handled
