"""Where a debtor's contact details come from, and the last gate before a message leaves.

Two separate concerns, deliberately kept apart, because either one alone can put a dunning
notice in a stranger's inbox:

  1. **Resolution.** Which address belongs to this debtor. Never the ledger:
     `data/ledger.json` is the experiment's seed and its seed-42 fingerprint is the
     reproducibility claim `verify_all.py` Gate 3 enforces, so contacts live beside it
     rather than inside it. A debtor with no entry is not guessed at - the pipeline routes
     them to a human, which is the behaviour the recipient-synthesis fix established.

  2. **Delivery allowlist.** Which addresses this deployment may actually write to.
     Resolution can be wrong - a stale contacts file, a typo, a debtor id collision - and
     the cost of being wrong is a legal threat sent to an uninvolved third party. So the
     allowlist is enforced at the dispatch boundary, independently of whatever resolution
     produced, and live sending refuses to arm without one.

`ALLOWED_RECIPIENT` is read from the environment and never committed: this repository goes
public at submission, and a personal address in the tree is a permanent disclosure.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from app.config import PROJECT_ROOT

logger = logging.getLogger(__name__)

CONTACTS_PATH = PROJECT_ROOT / "data" / "contacts.json"


class SendMode:
    """How far an outbound message is allowed to travel."""

    SANDBOX = "sandbox"
    LIVE = "live"


def send_mode() -> str:
    """The configured mode, defaulting to the one that cannot reach anybody.

    Live sending additionally requires both a Resend key and an allowlist. Refusing to arm
    rather than silently degrading means a misconfigured deployment writes to the outbox
    and says so, instead of either mailing strangers or appearing to send nothing.
    """
    requested = os.getenv("SEND_MODE", SendMode.SANDBOX).strip().lower()
    if requested != SendMode.LIVE:
        return SendMode.SANDBOX
    if not os.getenv("RESEND_API_KEY", "").strip():
        logger.warning("SEND_MODE=live but RESEND_API_KEY is unset; staying in sandbox")
        return SendMode.SANDBOX
    if not allowed_recipient():
        logger.warning("SEND_MODE=live but ALLOWED_RECIPIENT is unset; staying in sandbox")
        return SendMode.SANDBOX
    return SendMode.LIVE


def allowed_recipient() -> str:
    """The single address this deployment may write to, or empty if none is configured."""
    return os.getenv("ALLOWED_RECIPIENT", "").strip()


def _load() -> dict[str, dict[str, Any]]:
    """Contacts from the environment first, then the gitignored file, else nothing.

    The environment wins because that is how a serverless deployment supplies them: there
    is no writable filesystem to put a file on.
    """
    raw = os.getenv("DEBTOR_CONTACTS", "").strip()
    if raw:
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            # Loud, because the consequence of silently reading no contacts is a pipeline
            # that routes the entire book to human review and looks merely cautious.
            logger.error("DEBTOR_CONTACTS is not valid JSON; no contacts resolved from it")
            return {}
    return _load_file(CONTACTS_PATH)


def _load_file(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        logger.error("%s is not valid JSON; no contacts resolved from it", path)
        return {}


def for_debtor(debtor_id: str) -> tuple[str | None, str | None]:
    """(email, phone) for one debtor. Either may be None, and None means ask a human."""
    entry = _load().get(debtor_id) or {}
    email = (entry.get("email") or "").strip() or None
    phone = (entry.get("phone") or "").strip() or None
    return email, phone


def resolve_delivery(intended_email: str) -> tuple[str, str | None]:
    """The address to actually write to, and the intended one when it was overridden.

    Returns `(delivery_address, redirected_from)`. `redirected_from` is None when the two
    are the same, and otherwise names the address the message was really for, so the
    redirect is visible in the message and in the audit row rather than being silent.
    """
    allowed = allowed_recipient()
    if not allowed or intended_email.strip().lower() == allowed.strip().lower():
        return intended_email, None
    return allowed, intended_email


# ------------------------------------------------------------------------- redaction
#
# The operator console, its queue API and the audit export are readable without a key, and
# all three carry contact data: queued items hold the recipient, `channel.*` audit rows hold
# the delivered and intended addresses, and a redirected draft names the intended address in
# its subject and body. Anything shown to a visitor passes through `redact_contacts` first.

REDACTED = "[redacted]"

# Keys whose string value is a contact by construction, wherever they appear.
_CONTACT_KEYS = frozenset(
    {
        "email",
        "phone",
        "recipient",
        "recipient_email",
        "recipient_phone",
        "intended_recipient",
        "redirected_from",
        "to",
    }
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
# A `+`-prefixed international number, or a bare Indian mobile (ten digits starting 6-9,
# optionally behind 91). Deliberately narrow: dates, amounts and `UTR123456789` survive.
_PHONE = re.compile(r"\+\d[\d \-]{7,15}\d|(?<![\w+])(?:91)?[6-9]\d{9}(?!\w)")


def _known_contact_values() -> list[str]:
    values = [allowed_recipient()]
    for entry in _load().values():
        if isinstance(entry, dict):
            values.extend(str(entry.get(key) or "") for key in ("email", "phone"))
    # Longest first, so an address is never half-replaced by a shorter one inside it.
    return sorted({value.strip() for value in values if value.strip()}, key=len, reverse=True)


def redact_contacts(value: Any) -> Any:
    """A copy of `value` with every email address and phone number replaced.

    Three nets, because any one alone misses something: known contact values from the
    directory and `ALLOWED_RECIPIENT` (exact, case-insensitive), any string under a contact
    key, and email/phone patterns in free text such as a redirected draft's body.
    """
    known = [re.compile(re.escape(v), re.IGNORECASE) for v in _known_contact_values()]

    def scrub_text(text: str) -> str:
        for pattern in known:
            text = pattern.sub(REDACTED, text)
        text = _EMAIL.sub(REDACTED, text)
        return _PHONE.sub(REDACTED, text)

    def walk(node: Any, key: str | None = None) -> Any:
        if isinstance(node, dict):
            return {k: walk(v, str(k)) for k, v in node.items()}
        if isinstance(node, list | tuple):
            return [walk(item) for item in node]
        if isinstance(node, str):
            if key in _CONTACT_KEYS and node.strip():
                return REDACTED
            return scrub_text(node)
        return node

    return walk(value)
