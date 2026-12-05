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
# `%40` is a URL-encoded `@`: an address pasted from a link still names a person.
_EMAIL = re.compile(r"[A-Za-z0-9._+-]+(?:@|%40)[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", re.IGNORECASE)
# Any run of 10 to 13 digits, optionally behind `+` or `00`, with up to two separator
# characters (space, dash, dot, parentheses) between digits: covers mobiles in any grouping
# (98123 45678, 98 1234 5678, 981-234-5678), 0091/+91 prefixes and landlines such as
# (022) 2345 6789. It does not start inside a word, so `UTR930353157` survives, and dates,
# comma-formatted amounts and times stay under ten digits per run.
_PHONE = re.compile(r"(?<![\w+])(?:\+|00)?\d(?:[\s\-.()]{0,2}\d){9,12}(?!\w)")
# A run that spans an ISO date is a date followed by a time or a second date, not a phone.
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _scrub_phone(match: re.Match[str]) -> str:
    return match.group(0) if _ISO_DATE.search(match.group(0)) else REDACTED


def _known_contact_patterns() -> list[re.Pattern[str]]:
    """Exact matches for every configured contact, emails before phones, longest first.

    A phone is matched on its last ten digits with an optional space or dash between any
    two, so "+91 98123 45678" in a directory still catches "98123-45678" in a draft.
    """
    emails = {allowed_recipient().strip()}
    phones: set[str] = set()
    for entry in _load().values():
        if isinstance(entry, dict):
            emails.add(str(entry.get("email") or "").strip())
            digits = re.sub(r"\D", "", str(entry.get("phone") or ""))
            if len(digits) >= 10:
                phones.add(digits[-10:])
    patterns = [
        re.compile(re.escape(email).replace("@", "(?:@|%40)"), re.IGNORECASE)
        for email in sorted((e for e in emails if e), key=len, reverse=True)
    ]
    patterns.extend(re.compile(r"[\s-]?".join(phone)) for phone in sorted(phones))
    return patterns


def redact_contacts(value: Any) -> Any:
    """A copy of `value` with every email address and phone number replaced.

    Three nets, because any one alone misses something: known contact values from the
    directory and `ALLOWED_RECIPIENT` (exact, case-insensitive), any value under a contact
    key, and email/phone patterns in free text such as a redirected draft's body or a
    visitor-written dispute reason. Dictionary keys are scrubbed too: a map keyed by
    address would otherwise publish every address in its keys.
    """
    known = _known_contact_patterns()

    def scrub_text(text: str) -> str:
        for pattern in known:
            text = pattern.sub(REDACTED, text)
        text = _EMAIL.sub(REDACTED, text)
        return _PHONE.sub(_scrub_phone, text)

    def scrub_key(key: Any, taken: set[str]) -> Any:
        if not isinstance(key, str):
            return key
        scrubbed = scrub_text(key)
        # Two addresses collapse to the same redacted key; keep both values.
        candidate, n = scrubbed, 1
        while candidate in taken:
            n += 1
            candidate = f"{scrubbed}#{n}"
        return candidate

    def walk(node: Any, under_contact_key: bool = False) -> Any:
        if isinstance(node, dict):
            out: dict[Any, Any] = {}
            for k, v in node.items():
                out[scrub_key(k, set(out))] = walk(v, str(k) in _CONTACT_KEYS)
            return out
        if isinstance(node, list | tuple):
            return [walk(item, under_contact_key) for item in node]
        if under_contact_key and node is not None and not isinstance(node, bool):
            # Any scalar under a contact key, not only strings: a phone stored as an int
            # is still a phone.
            if isinstance(node, str) and not node.strip():
                return node
            return REDACTED
        if isinstance(node, str):
            return scrub_text(node)
        return node

    return walk(value)
