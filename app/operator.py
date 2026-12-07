"""Operator state manager, Review-First queue, and Master Kill Switch.

Implements Razorpay Agent Design Principles:
1. "Turn off any agent at any time. One tap. Immediate." (Master Kill Switch).
2. "Review-first mode for high-stakes actions." (Review Queue).
3. Exportable audit logs in JSON and CSV.
"""

from __future__ import annotations

import csv
import io
import json
import threading
import time
from dataclasses import asdict
from typing import Any

from app import audit, store
from app.channels import dispatch_message
from app.contacts import redact_contacts
from app.ledger import format_inr
from app.messages import DraftedMessage

_OPERATOR_LOCK = threading.Lock()
_KILL_SWITCH_ACTIVE: bool = False
_REVIEW_QUEUE: dict[str, list[dict[str, Any]]] = {}


def set_kill_switch(active: bool) -> bool:
    """Set the master kill switch state immediately across all pipeline dispatchers.

    Durable when a store is configured. "Turn off any agent at any time, one tap,
    immediate" is a claim about the whole system, and a process global only ever turned off
    the instance that happened to serve the request.
    """
    global _KILL_SWITCH_ACTIVE
    with _OPERATOR_LOCK:
        _KILL_SWITCH_ACTIVE = active
        if store.is_enabled():
            store.set_kill_switch(active)
        audit.record(
            "system.kill_switch_activated" if active else "system.kill_switch_deactivated",
            timestamp=int(time.time()),
        )
    return active


def is_kill_switch_active() -> bool:
    """Check whether the master kill switch is currently engaged.

    Reads the store first. Failing closed on a store error would halt every agent whenever
    the database blinks; failing open would ignore an engaged switch. Neither is safe by
    default, so the error is raised to the caller rather than guessed at - an operator
    console that cannot reach its own state must say so.
    """
    if store.is_enabled():
        return store.get_kill_switch()
    with _OPERATOR_LOCK:
        return _KILL_SWITCH_ACTIVE


def queue_for_review(
    debtor_id: str,
    debtor_name: str,
    strategy: str,
    ask_amount_paise: int,
    reasoning: str,
    draft: DraftedMessage,
    recipient_email: str | None = None,
    recipient_phone: str | None = None,
    debtor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Place a high-stakes action into the operator review-first queue."""
    email = (
        recipient_email
        or getattr(draft, "recipient_email", None)
        or (debtor.get("email") if debtor else None)
    )
    phone = (
        recipient_phone
        or getattr(draft, "recipient_phone", None)
        or (debtor.get("phone") if debtor else None)
    )
    with _OPERATOR_LOCK:
        item = {
            "debtor_id": debtor_id,
            "debtor_name": debtor_name,
            "strategy": strategy,
            "ask_amount_paise": ask_amount_paise,
            "ask_amount_display": format_inr(ask_amount_paise),
            "reasoning": reasoning,
            "channel": draft.channel.value,
            "language": draft.language.value,
            "tone": draft.tone.value,
            "is_statutory": draft.is_statutory,
            "subject": draft.subject,
            "body": draft.body,
            "recipient_email": email,
            "recipient_phone": phone,
            "queued_at": int(time.time()),
        }
        if store.is_enabled():
            store.enqueue_review(debtor_id, item)
        else:
            _REVIEW_QUEUE.setdefault(debtor_id, []).append(item)
        audit.record(
            "operator.review_queued",
            debtor_id=debtor_id,
            strategy=strategy,
            is_statutory=draft.is_statutory,
        )
    return item


def get_review_queue(limit: int | None = None) -> list[dict[str, Any]]:
    """Items waiting in review-first mode; at most `limit` of them when one is given."""
    if store.is_enabled():
        return store.list_review_queue(limit)
    with _OPERATOR_LOCK:
        items = [item for items in _REVIEW_QUEUE.values() for item in items]
    return items if limit is None else items[:limit]


def review_queue_count() -> int:
    if store.is_enabled():
        return store.count_review_queue()
    with _OPERATOR_LOCK:
        return sum(len(items) for items in _REVIEW_QUEUE.values())


def review_queue_window(limit: int) -> list[dict[str, Any]]:
    """Each debtor's oldest pending item, at most `limit` of them: the rows the console renders.

    One row per debtor because `approve_review_item` and `reject_review_item` take a debtor
    id and act on that debtor's oldest item. A flat first-N would hand the first few
    debtors' whole backlogs the window and leave every later debtor without buttons.
    """
    if store.is_enabled():
        return store.review_queue_window(limit)
    with _OPERATOR_LOCK:
        return [items[0] for items in _REVIEW_QUEUE.values() if items][:limit]


def _requeue(debtor_id: str, item: dict[str, Any]) -> None:
    """Return a popped item to the head of its debtor's queue."""
    if store.is_enabled():
        store.requeue_review_item(debtor_id, item)
        return
    with _OPERATOR_LOCK:
        _REVIEW_QUEUE.setdefault(debtor_id, []).insert(0, item)


def approve_review_item(debtor_id: str) -> dict[str, Any] | None:
    """Approve a queued action and dispatch outbound communication immediately."""
    # The kill switch is checked before anything is taken off the queue, so a halted agent
    # leaves the queue exactly as it found it.
    if is_kill_switch_active():
        if review_queue_count() == 0:
            return None
        audit.record("operator.approval_blocked_by_kill_switch", debtor_id=debtor_id)
        return {"approved": False, "error": "master kill switch is currently active"}

    if store.is_enabled():
        item = store.pop_review_item(debtor_id)
        if item is None:
            return None
    else:
        with _OPERATOR_LOCK:
            items = _REVIEW_QUEUE.get(debtor_id)
            if not items:
                return None
            item = items.pop(0)
            if not items:
                _REVIEW_QUEUE.pop(debtor_id, None)

    from app.envelope import Channel, Language, Tone

    draft = DraftedMessage(
        debtor_id=item["debtor_id"],
        channel=Channel(item["channel"]),
        language=Language(item["language"]),
        tone=Tone(item["tone"]),
        subject=item["subject"],
        body=item["body"],
        is_statutory=item["is_statutory"],
        dark_pattern_clean=True,
        recipient_email=item.get("recipient_email"),
        recipient_phone=item.get("recipient_phone"),
    )

    res = dispatch_message(
        draft,
        recipient_email=item.get("recipient_email"),
        recipient_phone=item.get("recipient_phone"),
    )
    if not res.success:
        # Put it back at the head of the queue. The pop above happens before the dispatch
        # is attempted, so a transient failure - a 429, a network blip, a missing recipient -
        # would otherwise delete a human-approved statutory notice with no way to retry.
        # Head, not tail, because the queue is FIFO and this item was the oldest.
        _requeue(debtor_id, item)
        audit.record(
            "operator.review_dispatch_failed",
            debtor_id=debtor_id,
            strategy=item["strategy"],
            error=res.error,
        )
        return {
            "approved": False,
            "error": f"Dispatch failed: {res.error}",
            "requeued": True,
            "dispatch_result": asdict(res),
        }

    audit.record(
        "operator.review_approved",
        debtor_id=debtor_id,
        strategy=item["strategy"],
        dispatched_message_id=res.message_id,
    )
    return {"approved": True, "dispatch_result": asdict(res)}


def reject_review_item(debtor_id: str, reason: str = "Operator manual rejection") -> bool:
    """Reject a queued action and log the human decision reason."""
    if store.is_enabled():
        item = store.pop_review_item(debtor_id)
        if item is None:
            return False
        audit.record(
            "operator.review_rejected",
            debtor_id=debtor_id,
            strategy=item["strategy"],
            reason=reason,
            operator_reason=reason,
        )
        return True

    with _OPERATOR_LOCK:
        items = _REVIEW_QUEUE.get(debtor_id)
        if not items:
            return False

        item = items.pop(0)
        if not items:
            _REVIEW_QUEUE.pop(debtor_id, None)

    audit.record(
        "operator.review_rejected",
        debtor_id=debtor_id,
        strategy=item["strategy"],
        reason=reason,
        operator_reason=reason,
    )
    return True


def _sanitize_csv_cell(val: Any) -> Any:
    if isinstance(val, str) and val and val[0] in ("=", "+", "-", "@", "\t", "\r"):
        return f"'{val}"
    return val


def export_audit_events(
    format_type: str = "json", *, redact: bool = False, limit: int | None = None
) -> str:
    """Export the append-only audit trail in JSON or CSV format.

    `limit` exports only the newest `limit` events, read bounded at the source; `redact`
    scrubs contact details from that bounded set before formatting. Both are for a reader
    without an operator key, who must not be able to make the server read the whole log.
    """
    events = audit.read_all() if limit is None else audit.read_latest(limit)
    if redact:
        events = redact_contacts(events)
    if format_type.lower() == "csv":
        output = io.StringIO()
        standard_keys = ["event", "ts", "debtor_id", "invoice_id", "strategy", "reason", "error"]
        other_keys: list[str] = []
        for e in events:
            for k in e:
                if k not in standard_keys and k not in other_keys:
                    other_keys.append(k)
        fieldnames = standard_keys + other_keys
        writer = csv.DictWriter(output, fieldnames=fieldnames, extrasaction="ignore")
        writer.writeheader()
        for e in events:
            sanitized_e = {k: _sanitize_csv_cell(v) for k, v in e.items()}
            writer.writerow(sanitized_e)
        return output.getvalue()

    return json.dumps(events, indent=2, default=str)
