"""Per-visitor sandboxes for the public demo.

Anyone with the link can pay, promise or dispute on the resolution page. Those doors used to
write the operator's state, so one visitor's test payment closed an invoice for everyone
after them and showed up in the operator's audit trail as if a debtor had paid. Now a
request without a verified operator key is a visitor, and a visitor's writes land in a
sandbox keyed by the signed visitor cookie: they see the seeded ledger plus their own
changes, and nobody else's.

The scope is a request-scoped ContextVar, set by the server's middleware and reset when the
request ends, so the invoice helpers keep their signatures and read it themselves. Three
states:

  - `None`, the default: shared state. Operators, and every caller outside a request - the
    pipeline, the experiment, the Razorpay webhook (which enters a sandbox explicitly only
    after resolving an order to one), scripts and tests.
  - `Visitor(sandbox_id)`: reads the pristine ledger plus that sandbox; writes only to it.
  - `Visitor(None)`: a visitor with no identity, because VISITOR_COOKIE_SECRET is unset.
    Reads the pristine ledger; every write is refused. Never shared state.

Isolated evaluation runs (`run_experiment.isolated_audit_log`) take precedence over all
three in `audit`, so the seeded benchmark never reads or writes a sandbox.
"""

from __future__ import annotations

import contextvars
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from app import store

logger = logging.getLogger(__name__)

# Per sandbox. A visit is a page view and a handful of door presses; 500 audit rows is
# hundreds of visits. Orders are capped lower because each one is a call to Razorpay.
MAX_EVENTS_PER_SANDBOX = 500
MAX_ORDERS_PER_SANDBOX = 25

WRITES_OFF_MESSAGE = (
    "Paying, promising a date and raising a dispute are switched off in this public demo "
    "right now, so nothing on this page can be changed. The invoice is shown as seeded."
)
SANDBOX_FULL_MESSAGE = (
    "This demo session has reached its limit of actions. It clears automatically within "
    "7 days."
)


@dataclass(frozen=True)
class Visitor:
    """A request without a verified operator key. `sandbox_id` is None without an identity."""

    sandbox_id: str | None


_scope: contextvars.ContextVar[Visitor | None] = contextvars.ContextVar(
    "sandbox_scope", default=None
)

# The server's per-scope invoice view, cached for the request. Lives here so that entering
# any scope also drops it: a view built for one sandbox must never serve another.
view_cache: contextvars.ContextVar[tuple[Visitor, dict[str, dict]] | None] = (
    contextvars.ContextVar("sandbox_view_cache", default=None)
)


def current() -> Visitor | None:
    """The scope of the code running now: None for shared state, else the visitor."""
    return _scope.get()


@contextmanager
def entered(scope: Visitor | None) -> Iterator[None]:
    """Run a block in `scope`, restoring the previous scope afterwards."""
    scope_token = _scope.set(scope)
    view_token = view_cache.set(None)
    try:
        yield
    finally:
        view_cache.reset(view_token)
        _scope.reset(scope_token)


def require_id(scope: Visitor) -> str:
    """The sandbox to write to. A backstop: the doors refuse an identity-less visitor first."""
    if scope.sandbox_id is None:
        raise RuntimeError(
            "a visitor without an identity has no sandbox to write to; the caller should have "
            "refused the write"
        )
    return scope.sandbox_id


def record(scope: Visitor, entry: dict[str, Any]) -> None:
    """Store an audit row a visitor caused in their sandbox, tagged with its id."""
    entry["sandbox"] = scope.sandbox_id
    if scope.sandbox_id is None:
        # Deliberately dropped: there is nowhere private to put it, and the shared log is the
        # operator's. Debug, not warning - every page view without an identity lands here.
        logger.debug("not recording %s from a visitor without an identity", entry.get("event"))
        return
    if not store.append_sandbox_event(scope.sandbox_id, entry, MAX_EVENTS_PER_SANDBOX):
        logger.warning(
            "sandbox is full (%d rows); dropped audit row %s",
            MAX_EVENTS_PER_SANDBOX,
            entry.get("event"),
        )


def has_room(scope: Visitor, *, order: bool = False) -> bool:
    """Whether a door may write: under the event cap, and the order cap when creating one."""
    sandbox_id = require_id(scope)
    if store.count_sandbox_events(sandbox_id) >= MAX_EVENTS_PER_SANDBOX:
        return False
    return not order or store.count_sandbox_orders(sandbox_id) < MAX_ORDERS_PER_SANDBOX


def read_events(scope: Visitor) -> list[dict[str, Any]]:
    """A visitor's own audit rows, oldest first. Empty without an identity."""
    if scope.sandbox_id is None:
        return []
    return store.read_sandbox_events(scope.sandbox_id)
