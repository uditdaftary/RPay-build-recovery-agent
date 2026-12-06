"""Durable state, when a durable place to put it exists.

The audit log is not a record of decisions, it is an input to them: `contact_history`
folds it on every decision, so a lost `settlement.confirmed` row resumes chasing a debtor
who has already paid. On a single machine an append-only file is the right answer and
stays the default. On serverless there is no durable filesystem and no shared memory
between invocations, so the same file loses settlements, forgets promises, and leaves the
kill switch set on one instance and clear on the next.

`DATABASE_URL` is the switch. Set, this module owns the four pieces of state that have to
outlive a request; unset, every caller keeps the filesystem and in-memory behaviour it had
before, which is what the test suite and the seeded benchmark run against.

Nothing here is on the decision path in file mode, and the benchmark forces file mode
regardless (see `run_experiment.isolated_audit_log`), so a `/results` run stays a pure
function of its seed and costs no round trips.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

logger = logging.getLogger(__name__)

# `.env` is loaded here rather than inherited from `app.config`, which validates Razorpay
# credentials at import and raises without them - this module has to be usable before those
# are provisioned. Without it `DATABASE_URL` is invisible to any entrypoint that does not
# import `app.config` first, so a bare `from app import store` silently reported no durable
# backend while one was configured.
load_dotenv(Path(__file__).resolve().parent.parent / ".env")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS audit_events (
    id      bigserial PRIMARY KEY,
    ts      timestamptz NOT NULL DEFAULT now(),
    event   text NOT NULL,
    payload jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_events_debtor_idx
    ON audit_events ((payload->>'debtor_id'));

CREATE TABLE IF NOT EXISTS invoice_runtime (
    invoice_id text PRIMARY KEY,
    state      jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS operator_state (
    key   text PRIMARY KEY,
    value jsonb NOT NULL
);

CREATE TABLE IF NOT EXISTS review_queue (
    id        bigserial PRIMARY KEY,
    debtor_id text NOT NULL,
    item      jsonb NOT NULL,
    queued_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS review_queue_debtor_idx ON review_queue (debtor_id, id);

CREATE TABLE IF NOT EXISTS llm_spend_daily (
    day             date PRIMARY KEY,
    spent_micro_usd bigint NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS llm_spend_visitor (
    visitor_id      text PRIMARY KEY,
    spent_micro_usd bigint NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS llm_spend_reservation (
    id                 text PRIMARY KEY,
    visitor_id         text NOT NULL,
    day                date NOT NULL,
    reserved_micro_usd bigint NOT NULL,
    created_at         timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS sandbox_invoice_state (
    sandbox_id text NOT NULL,
    invoice_id text NOT NULL,
    state      jsonb NOT NULL,
    touched_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (sandbox_id, invoice_id)
);

CREATE TABLE IF NOT EXISTS sandbox_orders (
    order_id   text PRIMARY KEY,
    sandbox_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS sandbox_orders_sandbox_idx ON sandbox_orders (sandbox_id);

CREATE TABLE IF NOT EXISTS sandbox_payments (
    sandbox_id text NOT NULL,
    payment_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (sandbox_id, payment_id)
);

CREATE TABLE IF NOT EXISTS sandbox_events (
    id         bigserial PRIMARY KEY,
    sandbox_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    payload    jsonb NOT NULL
);
CREATE INDEX IF NOT EXISTS sandbox_events_sandbox_idx ON sandbox_events (sandbox_id, id);

-- What the weekly prune deletes by.
CREATE INDEX IF NOT EXISTS sandbox_invoice_state_touched_idx ON sandbox_invoice_state (touched_at);
CREATE INDEX IF NOT EXISTS sandbox_orders_created_idx ON sandbox_orders (created_at);
CREATE INDEX IF NOT EXISTS sandbox_payments_created_idx ON sandbox_payments (created_at);
CREATE INDEX IF NOT EXISTS sandbox_events_created_idx ON sandbox_events (created_at);
"""

_pool_lock = threading.Lock()
_pool: Any = None
_schema_ready = False


def database_url() -> str:
    """The configured Postgres DSN, or empty string for filesystem mode.

    Read at call time rather than import time: Vercel injects environment variables into
    the function runtime, and a module-level constant captured at cold start in a process
    that imported this before the environment was populated would pin the wrong mode.
    """
    return os.getenv("DATABASE_URL", "").strip()


def is_enabled() -> bool:
    """Whether durable state is available. False means every caller keeps its old path."""
    return bool(database_url())


def _connect() -> Any:
    """One pooled connection. Import is lazy so psycopg stays an optional dependency."""
    global _pool, _schema_ready
    from psycopg_pool import ConnectionPool

    dsn = database_url()
    if not dsn:
        # Fail immediately rather than letting psycopg fall back to a default local
        # connection and time out after 30 seconds. On a serverless function that hang is
        # the whole request budget, and the cause - an unset variable - is not in the
        # timeout message.
        raise RuntimeError(
            "DATABASE_URL is not set, so there is no durable store to reach. Callers must "
            "check store.is_enabled() before using it."
        )

    with _pool_lock:
        if _pool is None:
            # Small: a serverless instance serves few concurrent requests and a large pool
            # against a connection-limited Postgres is how a deploy exhausts the database
            # rather than the function.
            _pool = ConnectionPool(dsn, min_size=0, max_size=4, open=True)
            # Closed deterministically rather than by the garbage collector: the pool's
            # own finaliser joins its worker threads, and doing that during interpreter
            # shutdown raises PythonFinalizationError on every exit.
            atexit.register(reset_for_tests)
        if not _schema_ready:
            with _pool.connection() as conn:
                conn.execute(_SCHEMA)
            _schema_ready = True
    return _pool


def reset_for_tests() -> None:
    """Drop the cached pool so a test can point the module at a different database."""
    global _pool, _schema_ready
    with _pool_lock:
        if _pool is not None:
            _pool.close()
        _pool = None
        _schema_ready = False


# --------------------------------------------------------------------------- audit log


def append_event(entry: dict[str, Any]) -> None:
    """Append one audit row. The caller has already stamped `ts` and `event`."""
    pool = _connect()
    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO audit_events (event, payload) VALUES (%s, %s)",
            (str(entry.get("event", "")), json.dumps(entry, ensure_ascii=False, default=str)),
        )


def read_recent_events(event: str, limit: int) -> list[dict[str, Any]]:
    """The newest `limit` rows for one event name, oldest first.

    The filter and the bound are pushed into SQL because `read_events` has no LIMIT and
    the table grows by a row per decision per pipeline run: the operator console was
    selecting the whole log to render 25 lines of it.
    """
    pool = _connect()
    with pool.connection() as conn:
        rows = conn.execute(
            "SELECT payload FROM audit_events WHERE event = %s ORDER BY id DESC LIMIT %s",
            (event, limit),
        ).fetchall()
    return [row[0] for row in reversed(rows)]


def read_latest_events(limit: int) -> list[dict[str, Any]]:
    """The newest `limit` audit rows of any event, oldest first, bounded in SQL."""
    pool = _connect()
    with pool.connection() as conn:
        rows = conn.execute(
            "SELECT payload FROM audit_events ORDER BY id DESC LIMIT %s", (limit,)
        ).fetchall()
    return [row[0] for row in reversed(rows)]


def read_events() -> list[dict[str, Any]]:
    """Every audit row in insertion order.

    Ordered by the serial id, not by `ts`: two rows written in the same millisecond have
    the same stamp, and `contact_history` reads later rows as superseding earlier ones.
    """
    pool = _connect()
    with pool.connection() as conn:
        rows = conn.execute("SELECT payload FROM audit_events ORDER BY id").fetchall()
    return [row[0] for row in rows]


# ------------------------------------------------------------------- invoice lifecycle


def load_invoice_runtime() -> dict[str, dict[str, Any]]:
    """The mutable half of every invoice, keyed by invoice id.

    Only the runtime lifecycle lives here. The ledger-derived fields stay immutable in
    memory because `data/ledger.json` is the experiment's seed and has to stay
    byte-identical.
    """
    pool = _connect()
    with pool.connection() as conn:
        rows = conn.execute("SELECT invoice_id, state FROM invoice_runtime").fetchall()
    return {row[0]: row[1] for row in rows}


def save_invoice_runtime(invoice_id: str, state: dict[str, Any]) -> None:
    pool = _connect()
    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO invoice_runtime (invoice_id, state) VALUES (%s, %s) "
            "ON CONFLICT (invoice_id) DO UPDATE SET state = EXCLUDED.state",
            (invoice_id, json.dumps(state, default=str)),
        )


def claim_payment(invoice_id: str, payment_id: str) -> bool:
    """Register a capture, returning False if this payment was already applied.

    The webhook's replay guard. Razorpay redelivers, and a redelivered *partial* leaves the
    status PARTIALLY_PAID, so a status check would let it through and double-credit. In
    filesystem mode a process lock is enough; across lambdas only the database can decide,
    so the claim is a conditional insert and the row itself is the lock.
    """
    pool = _connect()
    with pool.connection() as conn:
        row = conn.execute(
            "INSERT INTO audit_events (event, payload) "
            "SELECT %s, %s WHERE NOT EXISTS ("
            "  SELECT 1 FROM audit_events "
            "  WHERE event = %s AND payload->>'invoice_id' = %s AND payload->>'payment_id' = %s"
            ") RETURNING id",
            (
                "settlement.payment_claimed",
                json.dumps({"invoice_id": invoice_id, "payment_id": payment_id}),
                "settlement.payment_claimed",
                invoice_id,
                payment_id,
            ),
        ).fetchone()
    return row is not None


# -------------------------------------------------------------------- operator controls


def get_kill_switch() -> bool:
    pool = _connect()
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT value FROM operator_state WHERE key = 'kill_switch'"
        ).fetchone()
    return bool(row[0]) if row else False


def set_kill_switch(active: bool) -> bool:
    pool = _connect()
    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO operator_state (key, value) VALUES ('kill_switch', %s) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (json.dumps(bool(active)),),
        )
    return bool(active)


def enqueue_review(debtor_id: str, item: dict[str, Any]) -> None:
    pool = _connect()
    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO review_queue (debtor_id, item) VALUES (%s, %s)",
            (debtor_id, json.dumps(item, default=str)),
        )


def list_review_queue(limit: int | None = None) -> list[dict[str, Any]]:
    """Queued items, oldest first; the oldest `limit` of them when one is given."""
    pool = _connect()
    with pool.connection() as conn:
        # LIMIT NULL is no limit in Postgres, so one statement serves both.
        rows = conn.execute(
            "SELECT item FROM review_queue ORDER BY id LIMIT %s", (limit,)
        ).fetchall()
    return [row[0] for row in rows]


def count_review_queue() -> int:
    pool = _connect()
    with pool.connection() as conn:
        row = conn.execute("SELECT count(*) FROM review_queue").fetchone()
    return int(row[0]) if row else 0


def review_queue_window(limit: int) -> list[dict[str, Any]]:
    """Each debtor's oldest queued item, oldest first, at most `limit` of them.

    What the console renders: approve and reject act on a debtor's oldest item, so one row
    per debtor is exactly what the buttons need, and the bound sits in SQL rather than
    after a full read of a queue that grows by a drafted message per run.
    """
    pool = _connect()
    with pool.connection() as conn:
        rows = conn.execute(
            "SELECT item FROM ("
            "  SELECT DISTINCT ON (debtor_id) id, item FROM review_queue "
            "  ORDER BY debtor_id, id"
            ") oldest ORDER BY id LIMIT %s",
            (limit,),
        ).fetchall()
    return [row[0] for row in rows]


def pop_review_item(debtor_id: str) -> dict[str, Any] | None:
    """Take the oldest queued action for a debtor, or None.

    `FOR UPDATE SKIP LOCKED` so two operators clicking Approve at the same moment take two
    different items rather than dispatching the same notice twice.
    """
    pool = _connect()
    with pool.connection() as conn:
        row = conn.execute(
            "DELETE FROM review_queue WHERE id = ("
            "  SELECT id FROM review_queue WHERE debtor_id = %s "
            "  ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED"
            ") RETURNING item",
            (debtor_id,),
        ).fetchone()
    return row[0] if row else None


def requeue_review_item(debtor_id: str, item: dict[str, Any]) -> None:
    """Put a popped item back at the head after a failed dispatch.

    A negative id keeps it ahead of everything already queued without renumbering the
    sequence, which preserves the FIFO the operator sees.
    """
    pool = _connect()
    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO review_queue (id, debtor_id, item) "
            "VALUES ((SELECT COALESCE(MIN(id), 0) - 1 FROM review_queue), %s, %s)",
            (debtor_id, json.dumps(item, default=str)),
        )


# ------------------------------------------------------------------- live-model spend
#
# Visitor model spend is the one piece of state here with an in-memory twin in this module
# rather than in its caller: the reservation has to be atomic in both modes, and keeping the
# two implementations side by side is how they stay the same rule.
#
# A reservation is the worst case of one model call, taken against both the visitor's cap
# and the day's cap before the call is made, and settled to the real cost afterwards. A
# process that dies between the two leaves the worst case charged, which over-counts: the
# safe direction for a cap.

VISITOR_BUDGET_EXHAUSTED = "visitor_budget_exhausted"
DAILY_BUDGET_EXHAUSTED = "daily_budget_exhausted"

_spend_lock = threading.Lock()
_visitor_spend: dict[str, int] = {}
_daily_spend: dict[str, int] = {}
_reservations: dict[str, tuple[str, str, int]] = {}


class _Refused(Exception):
    """Raised inside a reservation transaction to roll it back."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def reserve_live_spend(
    visitor_id: str,
    day: str,
    amount_micro_usd: int,
    visitor_cap_micro_usd: int,
    daily_cap_micro_usd: int,
) -> tuple[str | None, str | None]:
    """Reserve `amount` against both caps at once. Returns (reservation_id, refusal_reason).

    Exactly one of the two is None. `day` is an ISO date (UTC, chosen by the caller).

    Postgres: each cap is a single `UPDATE ... WHERE spent + amount <= cap RETURNING`. Under
    READ COMMITTED that is atomic, because the UPDATE locks the row and re-evaluates the
    WHERE against the latest committed version once the lock is granted, so two concurrent
    reservations cannot both pass on a stale total. BUG-049's `INSERT ... WHERE NOT EXISTS`
    races precisely because there is no row yet for either transaction to lock; the
    `ON CONFLICT DO NOTHING` inserts below make sure the row exists before it is updated.
    Both caps are taken in one transaction, always daily first then visitor, so a refusal
    on the second rolls back the first and two transactions cannot deadlock on lock order.
    """
    if amount_micro_usd < 0:
        raise ValueError("a reservation cannot be negative")
    reservation_id = uuid.uuid4().hex

    if not is_enabled():
        with _spend_lock:
            daily = _daily_spend.get(day, 0)
            visitor = _visitor_spend.get(visitor_id, 0)
            if daily + amount_micro_usd > daily_cap_micro_usd:
                return None, DAILY_BUDGET_EXHAUSTED
            if visitor + amount_micro_usd > visitor_cap_micro_usd:
                return None, VISITOR_BUDGET_EXHAUSTED
            _daily_spend[day] = daily + amount_micro_usd
            _visitor_spend[visitor_id] = visitor + amount_micro_usd
            _reservations[reservation_id] = (visitor_id, day, amount_micro_usd)
        return reservation_id, None

    pool = _connect()
    try:
        with pool.connection() as conn, conn.transaction():
            conn.execute(
                "INSERT INTO llm_spend_daily (day) VALUES (%s::date) ON CONFLICT DO NOTHING", (day,)
            )
            conn.execute(
                "INSERT INTO llm_spend_visitor (visitor_id) VALUES (%s) ON CONFLICT DO NOTHING",
                (visitor_id,),
            )
            if conn.execute(
                "UPDATE llm_spend_daily SET spent_micro_usd = spent_micro_usd + %s "
                "WHERE day = %s::date AND spent_micro_usd + %s <= %s RETURNING spent_micro_usd",
                (amount_micro_usd, day, amount_micro_usd, daily_cap_micro_usd),
            ).fetchone() is None:
                raise _Refused(DAILY_BUDGET_EXHAUSTED)
            if conn.execute(
                "UPDATE llm_spend_visitor SET spent_micro_usd = spent_micro_usd + %s "
                "WHERE visitor_id = %s AND spent_micro_usd + %s <= %s RETURNING spent_micro_usd",
                (amount_micro_usd, visitor_id, amount_micro_usd, visitor_cap_micro_usd),
            ).fetchone() is None:
                raise _Refused(VISITOR_BUDGET_EXHAUSTED)
            conn.execute(
                "INSERT INTO llm_spend_reservation (id, visitor_id, day, reserved_micro_usd) "
                "VALUES (%s, %s, %s::date, %s)",
                (reservation_id, visitor_id, day, amount_micro_usd),
            )
    except _Refused as refused:
        return None, refused.reason
    return reservation_id, None


def settle_live_spend(reservation_id: str, actual_micro_usd: int) -> bool:
    """Replace a reservation's worst case with what the call actually cost.

    Idempotent: the reservation is consumed by the first settlement, so a second one for
    the same id changes nothing and returns False. An actual cost above the reservation is
    charged as is - the money was spent whether or not the estimate covered it.
    """
    if actual_micro_usd < 0:
        raise ValueError("a settlement cannot be negative")

    if not is_enabled():
        with _spend_lock:
            held = _reservations.pop(reservation_id, None)
            if held is None:
                return False
            visitor_id, day, reserved = held
            delta = actual_micro_usd - reserved
            _daily_spend[day] = _daily_spend.get(day, 0) + delta
            _visitor_spend[visitor_id] = _visitor_spend.get(visitor_id, 0) + delta
        return True

    pool = _connect()
    with pool.connection() as conn, conn.transaction():
        row = conn.execute(
            "DELETE FROM llm_spend_reservation WHERE id = %s "
            "RETURNING visitor_id, day, reserved_micro_usd",
            (reservation_id,),
        ).fetchone()
        if row is None:
            return False
        visitor_id, day, reserved = row
        delta = actual_micro_usd - reserved
        # Same lock order as reserve_live_spend: daily, then visitor.
        conn.execute(
            "UPDATE llm_spend_daily SET spent_micro_usd = spent_micro_usd + %s WHERE day = %s",
            (delta, day),
        )
        conn.execute(
            "UPDATE llm_spend_visitor SET spent_micro_usd = spent_micro_usd + %s "
            "WHERE visitor_id = %s",
            (delta, visitor_id),
        )
    return True


def live_spend(visitor_id: str, day: str) -> tuple[int, int]:
    """(visitor's lifetime spend, the day's spend across everyone), in micro-USD."""
    if not is_enabled():
        with _spend_lock:
            return _visitor_spend.get(visitor_id, 0), _daily_spend.get(day, 0)

    pool = _connect()
    with pool.connection() as conn:
        visitor = conn.execute(
            "SELECT spent_micro_usd FROM llm_spend_visitor WHERE visitor_id = %s", (visitor_id,)
        ).fetchone()
        daily = conn.execute(
            "SELECT spent_micro_usd FROM llm_spend_daily WHERE day = %s::date", (day,)
        ).fetchone()
    return (visitor[0] if visitor else 0), (daily[0] if daily else 0)


def reset_live_spend_for_tests() -> None:
    """Clear the in-memory spend ledger."""
    with _spend_lock:
        _visitor_spend.clear()
        _daily_spend.clear()
        _reservations.clear()


# -------------------------------------------------------------------- visitor sandboxes
#
# A public visitor's pay, promise and dispute land here, never in `invoice_runtime` or
# `audit_events`: those are the operator's state and an input to the agent's decisions, and
# one visitor's payment must not change the demo the next visitor sees. Separate tables
# rather than tagged rows in the shared ones, because these expire after a week and the
# audit log is append-only, and because public traffic must not grow the log the envelope
# folds in full on every decision.
#
# Same layout as the spend ledger: each Postgres statement sits beside its in-memory twin.
# Without DATABASE_URL the twin is process memory - ephemeral, per instance, gone on restart
# - which is fine for local development and the test suite and nothing else.

SANDBOX_TTL_SECONDS = 7 * 24 * 60 * 60
# Pruning rides on writes rather than a cron (there is none on serverless), at most this
# often per process. The DELETE is idempotent, so two instances pruning at once is harmless.
_SANDBOX_PRUNE_INTERVAL_SECONDS = 10 * 60

_sandbox_lock = threading.Lock()
_sandbox_invoices: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_sandbox_orders: dict[str, tuple[float, str]] = {}
_sandbox_payments: dict[tuple[str, str], float] = {}
_sandbox_events: dict[str, list[tuple[float, dict[str, Any]]]] = {}
# None until the first prune. Not 0.0: time.monotonic() counts from an unspecified point
# (boot, on Linux), so a host up for under the interval would never prune.
_last_sandbox_prune: float | None = None


def _as_stored(value: dict[str, Any]) -> dict[str, Any]:
    """What a jsonb round trip returns, so both modes hand back the same shapes."""
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def prune_sandboxes(now: float | None = None) -> None:
    """Delete every sandbox row older than SANDBOX_TTL_SECONDS. Idempotent.

    `now` (epoch seconds) is for the in-memory twin's tests; Postgres uses its own clock.
    """
    if not is_enabled():
        cutoff = (time.time() if now is None else now) - SANDBOX_TTL_SECONDS
        with _sandbox_lock:
            for key in [k for k, (ts, _) in _sandbox_invoices.items() if ts < cutoff]:
                del _sandbox_invoices[key]
            for key in [k for k, (ts, _) in _sandbox_orders.items() if ts < cutoff]:
                del _sandbox_orders[key]
            for key in [k for k, ts in _sandbox_payments.items() if ts < cutoff]:
                del _sandbox_payments[key]
            for sandbox_id in list(_sandbox_events):
                kept = [row for row in _sandbox_events[sandbox_id] if row[0] >= cutoff]
                if kept:
                    _sandbox_events[sandbox_id] = kept
                else:
                    del _sandbox_events[sandbox_id]
        return
    ttl = (SANDBOX_TTL_SECONDS,)
    pool = _connect()
    with pool.connection() as conn:
        conn.execute(
            "DELETE FROM sandbox_invoice_state WHERE touched_at < now() - make_interval(secs => %s)",
            ttl,
        )
        conn.execute(
            "DELETE FROM sandbox_orders WHERE created_at < now() - make_interval(secs => %s)", ttl
        )
        conn.execute(
            "DELETE FROM sandbox_payments WHERE created_at < now() - make_interval(secs => %s)", ttl
        )
        conn.execute(
            "DELETE FROM sandbox_events WHERE created_at < now() - make_interval(secs => %s)", ttl
        )


def _maybe_prune_sandboxes() -> None:
    global _last_sandbox_prune
    now = time.monotonic()
    if _last_sandbox_prune is not None and now - _last_sandbox_prune < _SANDBOX_PRUNE_INTERVAL_SECONDS:
        return
    _last_sandbox_prune = now
    try:
        prune_sandboxes()
    except Exception:
        # Soft on purpose: pruning is housekeeping riding on a visitor's write, and that
        # write should not fail because of it. The next interval retries.
        logger.warning("sandbox prune failed; retrying next interval", exc_info=True)


def load_sandbox_invoices(sandbox_id: str) -> dict[str, dict[str, Any]]:
    """One sandbox's runtime overlay, keyed by invoice id."""
    if not is_enabled():
        with _sandbox_lock:
            return {
                invoice_id: _as_stored(state)
                for (owner, invoice_id), (_, state) in _sandbox_invoices.items()
                if owner == sandbox_id
            }
    pool = _connect()
    with pool.connection() as conn:
        rows = conn.execute(
            "SELECT invoice_id, state FROM sandbox_invoice_state WHERE sandbox_id = %s",
            (sandbox_id,),
        ).fetchall()
    return {row[0]: row[1] for row in rows}


def save_sandbox_invoice(sandbox_id: str, invoice_id: str, state: dict[str, Any]) -> None:
    """Upsert one invoice's runtime state in one sandbox. Bounded by the ledger's invoices."""
    _maybe_prune_sandboxes()
    if not is_enabled():
        with _sandbox_lock:
            _sandbox_invoices[(sandbox_id, invoice_id)] = (time.time(), _as_stored(state))
        return
    pool = _connect()
    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO sandbox_invoice_state (sandbox_id, invoice_id, state) "
            "VALUES (%s, %s, %s) ON CONFLICT (sandbox_id, invoice_id) "
            "DO UPDATE SET state = EXCLUDED.state, touched_at = now()",
            (sandbox_id, invoice_id, json.dumps(state, default=str)),
        )


def count_sandbox_orders(sandbox_id: str) -> int:
    if not is_enabled():
        with _sandbox_lock:
            return sum(1 for _, owner in _sandbox_orders.values() if owner == sandbox_id)
    pool = _connect()
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT count(*) FROM sandbox_orders WHERE sandbox_id = %s", (sandbox_id,)
        ).fetchone()
    return int(row[0]) if row else 0


def map_sandbox_order(order_id: str, sandbox_id: str) -> None:
    """Remember which sandbox created a Razorpay order, for the webhook to route by.

    Server-side and written before the order id reaches the browser, so the routing never
    rests on anything the client or the payment's notes could carry.
    """
    _maybe_prune_sandboxes()
    if not is_enabled():
        with _sandbox_lock:
            _sandbox_orders.setdefault(order_id, (time.time(), sandbox_id))
        return
    pool = _connect()
    with pool.connection() as conn:
        conn.execute(
            "INSERT INTO sandbox_orders (order_id, sandbox_id) VALUES (%s, %s) "
            "ON CONFLICT (order_id) DO NOTHING",
            (order_id, sandbox_id),
        )


def sandbox_for_order(order_id: str) -> str | None:
    """The sandbox that created this order, or None for an operator's (shared) order."""
    if not is_enabled():
        with _sandbox_lock:
            held = _sandbox_orders.get(order_id)
        return held[1] if held else None
    pool = _connect()
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT sandbox_id FROM sandbox_orders WHERE order_id = %s", (order_id,)
        ).fetchone()
    return row[0] if row else None


def claim_sandbox_payment(sandbox_id: str, payment_id: str) -> bool:
    """The sandbox's replay guard: False if this capture was already applied in it.

    A primary key and ON CONFLICT, not the shared path's INSERT ... WHERE NOT EXISTS, which
    has no row to lock and so lets two concurrent redeliveries both through.
    """
    _maybe_prune_sandboxes()
    if not is_enabled():
        with _sandbox_lock:
            if (sandbox_id, payment_id) in _sandbox_payments:
                return False
            _sandbox_payments[(sandbox_id, payment_id)] = time.time()
            return True
    pool = _connect()
    with pool.connection() as conn:
        row = conn.execute(
            "INSERT INTO sandbox_payments (sandbox_id, payment_id) VALUES (%s, %s) "
            "ON CONFLICT DO NOTHING RETURNING payment_id",
            (sandbox_id, payment_id),
        ).fetchone()
    return row is not None


def count_sandbox_events(sandbox_id: str) -> int:
    if not is_enabled():
        with _sandbox_lock:
            return len(_sandbox_events.get(sandbox_id, ()))
    pool = _connect()
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT count(*) FROM sandbox_events WHERE sandbox_id = %s", (sandbox_id,)
        ).fetchone()
    return int(row[0]) if row else 0


def append_sandbox_event(sandbox_id: str, entry: dict[str, Any], cap: int) -> bool:
    """Append one audit row to a sandbox, unless it already holds `cap`. False if refused.

    The cap is checked inside the INSERT, so it holds to within a row or two under
    concurrency, which is all a per-visitor bound needs.
    """
    _maybe_prune_sandboxes()
    if not is_enabled():
        with _sandbox_lock:
            rows = _sandbox_events.setdefault(sandbox_id, [])
            if len(rows) >= cap:
                return False
            rows.append((time.time(), _as_stored(entry)))
            return True
    pool = _connect()
    with pool.connection() as conn:
        row = conn.execute(
            "INSERT INTO sandbox_events (sandbox_id, payload) SELECT %s, %s "
            "WHERE (SELECT count(*) FROM sandbox_events WHERE sandbox_id = %s) < %s "
            "RETURNING id",
            (sandbox_id, json.dumps(entry, ensure_ascii=False, default=str), sandbox_id, cap),
        ).fetchone()
    return row is not None


def read_sandbox_events(sandbox_id: str) -> list[dict[str, Any]]:
    """One sandbox's audit rows, oldest first."""
    if not is_enabled():
        with _sandbox_lock:
            return [_as_stored(row) for _, row in _sandbox_events.get(sandbox_id, ())]
    pool = _connect()
    with pool.connection() as conn:
        rows = conn.execute(
            "SELECT payload FROM sandbox_events WHERE sandbox_id = %s ORDER BY id", (sandbox_id,)
        ).fetchall()
    return [row[0] for row in rows]


def reset_sandboxes_for_tests() -> None:
    """Clear the in-memory sandboxes."""
    global _last_sandbox_prune
    with _sandbox_lock:
        _sandbox_invoices.clear()
        _sandbox_orders.clear()
        _sandbox_payments.clear()
        _sandbox_events.clear()
    _last_sandbox_prune = None
