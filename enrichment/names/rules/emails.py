"""UC 8: e-mail addresses in name fields (copied, never removed)."""

from __future__ import annotations

import re

_EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}",
)


#: What a source system writes in FRONT of an address it is routing mail to:
#: "email invoices to:", "remit to", "AP e-mail". Once UC 8 has taken the
#: address into its own column this is all that is left of the field, and it
#: names nothing. Tested only on a field an address was just removed FROM, so
#: a slot that says "Invoices" and nothing else — a routing desk, like
#: Accounts Payable — is never read as a label.
_EMAIL_LABEL_WORDS = frozenset(
    {
        "email",
        "e",
        "mail",
        "mailto",
        "send",
        "sent",
        "submit",
        "forward",
        "to",
        "for",
        "at",
        "via",
        "please",
        "all",
        "invoice",
        "invoices",
        "invoicing",
        "billing",
        "bill",
        "bills",
        "remit",
        "remittance",
        "remittances",
        "payment",
        "payments",
        "statement",
        "statements",
        "ap",
        "a",
        "p",
        "accounts",
        "payable",
        "address",
        "addresses",
        "contact",
    }
)


def _is_email_label_only(text: str | None) -> bool:
    """True when *text* is nothing but the label that introduced an address."""
    if not text or not text.strip():
        return False
    words = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", text)]
    return bool(words) and all(w in _EMAIL_LABEL_WORDS for w in words)


def _find_emails(text: str) -> list[str]:
    """Every email address in *text*, in order, deduplicated case-insensitively.

    All of them, not the first: one field routinely carries two ("Invoices
    ap@acme.com / ap2@acme.com"), and returning one meant the rest were
    stripped out of the field by UC 8's removal pass without ever reaching
    the Email column.

    The source string is not modified here; UC 8 removes what it captured.
    """
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in _EMAIL_RE.finditer(text):
        value = match.group(0)
        if value.lower() in seen:
            continue
        seen.add(value.lower())
        found.append(value)
    return found
