"""UC 7: person and contact names in name fields."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from clients.llm.openai_client import OpenAIClient

import logging
import re

logger = logging.getLogger(__name__)

ATTN_RE = re.compile(
    r"\b(?:attn|att|attention)\b\s*[:\-]?\s*(.+)",
    re.IGNORECASE,
)


# Titles that unambiguously indicate a person.
TITLE_PREFIX_RE = re.compile(
    r"^\s*(?:Dr\.?|Prof\.?|Professor|Mr\.?|Mrs\.?|Ms\.?|Mx\.?|Sir|"
    r"Ir\.?|Engr\.?|Rev\.?|Hon\.?)\s+[A-Z][\w\-']+(?:\s+[A-Z][\w\-']+){0,3}\s*$",
    re.IGNORECASE,
)


# Signals that the token is an organisation/department, not a person.
ORG_SIGNAL_RE = re.compile(
    r"\b(?:Inc|Corp|Corporation|Ltd|LLC|LLP|GmbH|AG|SA|Co|Company|"
    r"University|College|Institute|School|Hospital|Centre|Center|"
    r"Department|Dept|Division|Div|Laboratory|Laboratories|Lab|Labs|"
    r"Group|Research|Facility|Facilities|Core|Unit|"
    r"Medical|Clinic|Foundation|Trust|Partners|Associates|"
    r"Services|Systems|Technologies|Sciences|Engineering|"
    r"Office|Desk|Receiving|Shipping|Billing|Accounting|Purchasing|"
    r"Warehouse|Storeroom|Stockroom|Dock|Mailroom|Mail\s*Room)\b",
    re.IGNORECASE,
)


# A bare plain-name pattern: 2-3 capitalised words. A word may carry an
# internal hyphen or apostrophe with a following capital ("Macdonald-Korth",
# "O'Brien", "Smith-Jones") — without that, hyphenated surnames never surface
# for person classification.
_NAME_WORD = r"[A-Z][a-z]+(?:[-'][A-Za-z][a-z]*)*"


# IGNORECASE so an ALL-CAPS SAP export ("ALBERT KAKKIS") is detected as well as
# mixed case; the candidate is title-cased by ``titlecase_person`` before it
# reaches the classifier / Contact field.
PLAIN_NAME_RE = re.compile(
    rf"^\s*{_NAME_WORD}\s+(?:[A-Z]\.?\s+)?{_NAME_WORD}(?:\s+{_NAME_WORD})?\s*$",
    re.IGNORECASE,
)


def titlecase_person(text: str) -> str:
    """Title-case a person name token-wise for the Contact field.

    Only ALL-CAPS or all-lower tokens are re-cased ("ALBERT" → "Albert",
    "F" → "F"); already-mixed-case tokens are preserved so "McIntyre",
    "O'Brien" and "de la Cruz" survive. ``str.title`` handles apostrophes and
    hyphens ("O'BRIEN" → "O'Brien", "SMITH-JONES" → "Smith-Jones"). Person
    names — not org names — so no acronym preservation (unlike smart_title_case).
    """
    if not text:
        return text
    out = []
    for tok in text.split():
        cased = tok.title() if (tok.isupper() or tok.islower()) else tok
        # Restore the internal capital in an "Mc" surname ("MCINTYRE" → title →
        # "Mcintyre" → "McIntyre"). "Mac" is left alone (mangles ordinary names).
        m = re.match(r"^(Mc)([a-z])(.+)$", cased)
        if m:
            cased = f"{m.group(1)}{m.group(2).upper()}{m.group(3)}"
        out.append(cased)
    return " ".join(out)


# Trailing academic / professional credentials that decorate a person name
# ("John Anderson, PhD", "Jane Smith M.D.", "Sam Lee, MSc, MBA"). Stripped
# before person classification so the bare name surfaces.
_CREDENTIALS_RE = re.compile(
    r"(?:,?\s*\b(?:Ph\.?\s*D|D\.?\s*Phil|M\.?\s*D|M\.?\s*S\.?c?|M\.?\s*B\.?\s*A|"
    r"M\.?\s*P\.?\s*H|B\.?\s*S\.?c?|B\.?\s*A|D\.?\s*D\.?\s*S|D\.?\s*V\.?\s*M|"
    r"R\.?\s*N|J\.?\s*D|LL\.?\s*[MB]|P\.?\s*E|C\.?\s*P\.?\s*A|Esq|FACS|FRCP)\.?)+\s*$",
    re.IGNORECASE,
)


def person_candidate(text: str | None) -> str | None:
    """Normalise a field value to a bare person-name candidate for the LLM
    person/org classifier, or None.

    Strips trailing credentials ("John Anderson, PhD" → "John Anderson") and
    reorders a single "Last, First" comma form ("Smith, John" → "John Smith").
    Returns None when the normalised value carries an organisation signal or is
    not a plain 2-3 word name — so the LLM still makes the final call, but on a
    clean candidate.
    """
    if not text or not text.strip():
        return None
    s = _CREDENTIALS_RE.sub("", text.strip()).strip(" ,;")
    if s.count(",") == 1:
        last, first = (p.strip() for p in s.split(","))
        if last and first and " " not in last and not ORG_SIGNAL_RE.search(s):
            s = f"{first} {last}"
    s = re.sub(r"\s+", " ", s).strip()
    if not s or ORG_SIGNAL_RE.search(s):
        return None
    if not PLAIN_NAME_RE.match(s):
        return None
    return titlecase_person(s)


_MULTI_CONTACT_SEPARATOR_RE = re.compile(
    r"\s+(?:and|or)\s+|\s*&\s*|[;/]|\s\+\s",
    re.IGNORECASE,
)


def has_multiple_contacts(contact: str | None) -> bool:
    """Return True if *contact* names more than one person.

    Detects strong separators (``and``, ``or``, ``&``, ``;``, ``/``,
    `` + ``). A comma is more ambiguous because ``Last, First`` is a
    legitimate single-person form, so comma triggers a multi-contact
    verdict only when **all** comma-separated parts look like full
    names (>= 2 tokens each).
    """
    if not contact:
        return False
    s = contact.strip()
    if not s:
        return False
    if _MULTI_CONTACT_SEPARATOR_RE.search(s):
        return True
    if "," in s:
        parts = [p.strip() for p in s.split(",") if p.strip()]
        if len(parts) >= 2 and all(len(p.split()) >= 2 for p in parts):
            return True
    return False


def strip_contact_trailing_junk(name: str) -> str:
    """Remove phone numbers or trailing organisation tails from an
    extracted contact name."""
    # Strip anything after a slash/pipe/semicolon
    name = re.split(r"[/|;]", name, maxsplit=1)[0]
    # Strip trailing phone patterns
    name = re.sub(r"\s*\(?\+?\d[\d\s\-()]{6,}\d\)?\s*$", "", name)
    return name.strip(" ,.;:-")


def extract_contact_from_field(
    text: str, allow_llm: bool = False, llm_client: OpenAIClient | None = None
) -> tuple[str | None, str, str | None]:
    """Attempt to extract a contact person from *text*.

    Returns ``(contact_or_None, text_after_removal, reason)``.

    Strategy:
      Pattern B1 — starts with a known title (Dr., Prof., ...) and
                   otherwise matches a person-name shape. Deterministic.
      Pattern B2 — a plain 2-3 word capitalised token with NO org
                   signals, NO address, NO email. Optionally asks the
                   LLM to classify person vs organisation.

    Note: Pattern A ("Attn:" prefix) is handled upstream in the main
    preprocess loop with its own org-signal guard, so it is NOT
    re-applied here.
    """
    if not text:
        return None, text, None

    stripped = text.strip()

    # Pattern B1: title prefix + capitalised name. Strip trailing credentials
    # first so "Dr. Jane Smith, PhD" still matches → contact "Dr. Jane Smith".
    core = _CREDENTIALS_RE.sub("", stripped).strip(" ,;")
    if TITLE_PREFIX_RE.match(core):
        return core, "", "title-prefix"

    # Pattern B2: plain name without title. Only if:
    #   - no org signal words
    #   - matches a 2-3 word capitalised pattern
    #   - allow_llm was enabled
    if (
        allow_llm
        and llm_client is not None
        and not ORG_SIGNAL_RE.search(stripped)
        and PLAIN_NAME_RE.match(stripped)
    ):
        try:
            verdict = _llm_classify_person_or_org(llm_client, stripped)
        except Exception as exc:
            logger.info("Preprocess: LLM person-classifier failed: %s", exc)
            verdict = None
        if verdict == "person":
            return stripped, "", "llm-person"

    return None, text, None


def _llm_classify_person_or_org(llm_client, text: str) -> str | None:
    """Return 'person', 'organisation', or None (low confidence).

    Synchronous-style wrapper expecting an async client; caller must
    await the classify. But preprocess is synchronous by design, so
    this path is only invoked from within an async helper. We keep
    the signature sync here and rely on the orchestrator's async
    wrapper to run it.
    """
    raise NotImplementedError("Call _llm_classify_person_or_org_async instead — preprocess is sync")
