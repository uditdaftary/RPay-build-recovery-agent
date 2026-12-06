"""Per-visitor sandboxes: a public visitor's pay, promise and dispute stay their own.

Every HTTP test runs against the in-memory sandbox store, and again against Postgres when
`STORE_TEST_DATABASE_URL` names a throwaway database (never `DATABASE_URL`; see
test_store.py). The Razorpay order call is faked and counted. Webhooks are signed with a
test-only secret and posted from a fresh, cookie-less client, because that is what Razorpay
is: a request with no visitor cookie and no operator key.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import audit, config, contact_history, razorpay_gateway, sandbox, server, store
from app.config import business_today
from app.ledger import balance_paise

OPERATOR_KEY = "sandbox-operator-key"
WEBHOOK_SECRET = "whsec_sandbox_test_only"
DSN = os.getenv("STORE_TEST_DATABASE_URL", "").strip()
VISITOR_EVENTS = {
    "promise.made",
    "dispute.raised",
    "order.created",
    "settlement.confirmed",
    "settlement.partial",
    "resolution_page.viewed",
}


class FakeGateway:
    def __init__(self) -> None:
        self.orders: list[dict[str, Any]] = []

    def create_order(self, amount_paise: int, receipt: str, notes: dict | None = None) -> dict:
        order = {"id": f"order_sbx_{len(self.orders) + 1}", "amount": amount_paise, "currency": "INR"}
        self.orders.append(order)
        return order


@pytest.fixture(params=["memory", "postgres"])
def backend(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    if request.param == "postgres":
        if not DSN:
            pytest.skip("STORE_TEST_DATABASE_URL is not set; Postgres sandbox checks skipped")
        monkeypatch.setenv("DATABASE_URL", DSN)
        store.reset_for_tests()
        with store._connect().connection() as conn:
            conn.execute(
                "TRUNCATE audit_events, invoice_runtime, sandbox_invoice_state, sandbox_orders, "
                "sandbox_payments, sandbox_events"
            )
    else:
        monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(audit, "AUDIT_DIR", tmp_path)
    monkeypatch.setattr(audit, "EVENT_LOG", tmp_path / "events.jsonl")
    monkeypatch.setenv("OPERATOR_API_KEY", OPERATOR_KEY)
    monkeypatch.setattr(config, "RAZORPAY_WEBHOOK_SECRET", WEBHOOK_SECRET)
    gateway = FakeGateway()
    monkeypatch.setattr(razorpay_gateway, "create_order", gateway.create_order)
    store.reset_sandboxes_for_tests()
    shared_before = deepcopy(server._SHARED_INVOICES)
    yield gateway
    server._SHARED_INVOICES.clear()
    server._SHARED_INVOICES.update(shared_before)
    store.reset_sandboxes_for_tests()
    if request.param == "postgres":
        store.reset_for_tests()


def _token() -> str:
    """A seeded invoice that is plainly overdue with nothing received or deducted."""
    return sorted(
        t
        for t, runtime in server._PRISTINE_RUNTIME.items()
        if runtime["status"] == "OVERDUE"
        and server._SHARED_INVOICES[t].get("amount_received_paise", 0) == 0
        and server._SHARED_INVOICES[t].get("tds_deducted_paise", 0) == 0
    )[-1]


def _visitor() -> TestClient:
    client = TestClient(app=server.app)
    assert client.get("/health").status_code == 200  # issues the signed cookie
    return client


def _sandbox_of(client: TestClient) -> sandbox.Visitor:
    visitor_id = server.verified_visitor_id(client.cookies.get(server.VISITOR_COOKIE))
    assert visitor_id is not None, "the visitor was not issued a signed cookie"
    return sandbox.Visitor(visitor_id)


def _invoice_as(scope: sandbox.Visitor | None, token: str) -> dict:
    with sandbox.entered(scope):
        invoice = server._lookup_invoice(token)
        assert invoice is not None
        return deepcopy(invoice)


def _promise(client: TestClient, token: str, days: int = 7):
    due = (business_today() + timedelta(days=days)).isoformat()
    return client.post("/api/promise", json={"token": token, "promised_date": due})


def _deliver_capture(order_id: str, amount_paise: int, payment_id: str) -> bytes:
    raw = json.dumps(
        {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {"id": payment_id, "order_id": order_id, "amount": amount_paise}
                }
            },
        }
    ).encode()
    return raw


def _post_webhook(raw: bytes) -> None:
    signature = hmac.new(WEBHOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    # A fresh client, no cookie, no operator key: exactly what Razorpay sends.
    with TestClient(app=server.app) as razorpay:
        response = razorpay.post(
            "/api/razorpay/webhook",
            content=raw,
            headers={"X-Razorpay-Signature": signature, "Content-Type": "application/json"},
        )
    assert response.status_code == 200, response.text


def _shared_events() -> list[dict]:
    with sandbox.entered(None):
        return audit.read_all()


def test_two_visitors_are_isolated(backend: FakeGateway) -> None:
    token = _token()
    alice, bob = _visitor(), _visitor()

    assert alice.post("/api/dispute", json={"token": token, "reason": "short delivered"}).status_code == 200
    # Alice's dispute shut her payment door and nobody else's.
    assert alice.post("/api/create-order", json={"token": token}).status_code == 400
    assert bob.post("/api/create-order", json={"token": token}).status_code == 200

    # A later date than Bob's would be "pushed back" if the two shared one promise.
    assert _promise(bob, token, days=5).status_code == 200
    carol = _visitor()
    assert _promise(carol, token, days=30).status_code == 200

    assert _invoice_as(_sandbox_of(alice), token)["status"] == "DISPUTED"
    assert _invoice_as(_sandbox_of(bob), token)["status"] == "PROMISED"
    assert _invoice_as(_sandbox_of(carol), token)["promised_date"] == (
        business_today() + timedelta(days=30)
    ).isoformat()


def test_visitor_sees_their_own_writes_tagged(backend: FakeGateway) -> None:
    token = _token()
    alice = _visitor()
    scope = _sandbox_of(alice)
    assert _promise(alice, token).status_code == 200

    assert _invoice_as(scope, token)["status"] == "PROMISED"
    own = sandbox.read_events(scope)
    assert "promise.made" in [row["event"] for row in own]
    assert all(row["sandbox"] == scope.sandbox_id for row in own)
    # And on the page itself, rebuilt on a later request.
    assert alice.get(f"/r/{token}").status_code == 200
    assert _invoice_as(scope, token)["promised_date"] is not None


def test_operator_sees_neither_visitors_writes(backend: FakeGateway) -> None:
    token = _token()
    alice, bob = _visitor(), _visitor()
    assert _promise(alice, token).status_code == 200
    assert bob.post("/api/dispute", json={"token": token, "reason": "wrong rate"}).status_code == 200

    assert _invoice_as(None, token)["status"] == "OVERDUE"
    shared = _shared_events()
    assert not [row for row in shared if row.get("event") in VISITOR_EVENTS], shared
    assert not [row for row in shared if "sandbox" in row]
    # The fold the agent decides from never sees a visitor's promise.
    debtor_id = server._SHARED_INVOICES[token]["debtor_id"]
    with sandbox.entered(None):
        history = contact_history.build(business_today())
    assert debtor_id not in history or history[debtor_id].active_promise_date is None

    with TestClient(server.app, headers={"X-Operator-Key": OPERATOR_KEY}) as operator:
        assert operator.post("/api/create-order", json={"token": token}).status_code == 200


def test_visitor_payment_settles_only_their_sandbox(backend: FakeGateway) -> None:
    token = _token()
    alice, bob = _visitor(), _visitor()
    order = alice.post("/api/create-order", json={"token": token})
    assert order.status_code == 200, order.text
    order_id = order.json()["order_id"]
    owed = balance_paise(_invoice_as(_sandbox_of(alice), token))

    _post_webhook(_deliver_capture(order_id, owed, "pay_sbx_full"))

    assert _invoice_as(_sandbox_of(alice), token)["status"] == "PAID"
    assert _invoice_as(_sandbox_of(bob), token)["status"] == "OVERDUE"
    assert _invoice_as(None, token)["status"] == "OVERDUE"
    assert bob.post("/api/create-order", json={"token": token}).status_code == 200
    assert alice.post("/api/create-order", json={"token": token}).status_code == 400

    settled = [r for r in sandbox.read_events(_sandbox_of(alice)) if r["event"] == "settlement.confirmed"]
    assert len(settled) == 1 and settled[0]["payment_id"] == "pay_sbx_full"
    assert not [r for r in _shared_events() if str(r.get("event")).startswith("settlement.")]


def test_redelivered_webhook_is_idempotent_in_the_sandbox(backend: FakeGateway) -> None:
    token = _token()
    alice = _visitor()
    scope = _sandbox_of(alice)
    order_id = alice.post("/api/create-order", json={"token": token, "amount_paise": 10_000}).json()[
        "order_id"
    ]

    raw = _deliver_capture(order_id, 10_000, "pay_sbx_part")
    _post_webhook(raw)
    _post_webhook(raw)  # Razorpay redelivers the identical bytes

    invoice = _invoice_as(scope, token)
    assert invoice["status"] == "PARTIALLY_PAID"
    assert invoice["amount_received_paise"] == 10_000, "a redelivered partial was credited twice"
    events = [r["event"] for r in sandbox.read_events(scope)]
    assert events.count("settlement.partial") == 1
    assert events.count("settlement.duplicate_ignored") == 1


def test_operator_order_still_settles_shared_state(backend: FakeGateway) -> None:
    token = _token()
    with TestClient(server.app, headers={"X-Operator-Key": OPERATOR_KEY}) as operator:
        order_id = operator.post("/api/create-order", json={"token": token}).json()["order_id"]
    assert store.sandbox_for_order(order_id) is None
    owed = balance_paise(_invoice_as(None, token))

    _post_webhook(_deliver_capture(order_id, owed, "pay_shared_full"))

    assert _invoice_as(None, token)["status"] == "PAID"
    # .get: the shared store's payment-claim rows carry no event name in their payload.
    assert [r.get("event") for r in _shared_events()].count("settlement.confirmed") == 1
    # The pristine ledger is what a visitor sees, whatever the operator has settled.
    assert _invoice_as(_sandbox_of(_visitor()), token)["status"] == "OVERDUE"


def test_visitor_without_identity_is_refused(
    backend: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(server, "_VISITOR_SECRET", None)
    token = _token()
    client = TestClient(server.app)

    assert client.get(f"/r/{token}").status_code == 200, "reads must still work"
    due = (business_today() + timedelta(days=7)).isoformat()
    for path, body in (
        ("/api/create-order", {"token": token}),
        ("/api/promise", {"token": token, "promised_date": due}),
        ("/api/dispute", {"token": token, "reason": "short delivered"}),
    ):
        response = client.post(path, json=body)
        assert response.status_code == 409, (path, response.text)
        assert response.json()["error"] == sandbox.WRITES_OFF_MESSAGE
    assert backend.orders == [], "the gateway was called for a refused visitor"
    assert _invoice_as(None, token)["status"] == "OVERDUE"
    assert not [r for r in _shared_events() if r.get("event") in VISITOR_EVENTS]


def test_full_sandbox_refuses_door_writes(
    backend: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sandbox, "MAX_EVENTS_PER_SANDBOX", 2)
    token = _token()
    alice = _visitor()
    alice.get(f"/r/{token}")
    alice.get(f"/r/{token}")
    response = _promise(alice, token)
    assert response.status_code == 429, response.text
    assert _invoice_as(_sandbox_of(alice), token)["status"] == "OVERDUE"


def test_sandbox_rows_expire_and_pruning_is_idempotent(backend: FakeGateway) -> None:
    if store.is_enabled():
        pytest.skip("the Postgres expiry is checked in test_store.py")
    token = _token()
    alice = _visitor()
    scope = _sandbox_of(alice)
    order_id = alice.post("/api/create-order", json={"token": token}).json()["order_id"]
    assert store.sandbox_for_order(order_id) == scope.sandbox_id

    store.prune_sandboxes(now=time.time() + 6 * 24 * 3600)
    assert store.sandbox_for_order(order_id) == scope.sandbox_id, "pruned before a week"

    week_on = time.time() + 8 * 24 * 3600
    store.prune_sandboxes(now=week_on)
    store.prune_sandboxes(now=week_on)
    assert store.sandbox_for_order(order_id) is None
    assert store.load_sandbox_invoices(scope.sandbox_id) == {}
    assert sandbox.read_events(scope) == []


def _post_signed(payload: dict) -> int:
    raw = json.dumps(payload).encode()
    signature = hmac.new(WEBHOOK_SECRET.encode(), raw, hashlib.sha256).hexdigest()
    with TestClient(app=server.app) as razorpay:
        return razorpay.post(
            "/api/razorpay/webhook",
            content=raw,
            headers={"X-Razorpay-Signature": signature, "Content-Type": "application/json"},
        ).status_code


def test_verified_ignored_event_returns_200(backend: FakeGateway) -> None:
    """A subscribed event we do not act on is still accepted, or Razorpay retries it."""
    assert _post_signed({"event": "order.paid", "payload": {}}) == 200
    ignored = [r for r in _shared_events() if r.get("event") == "webhook.ignored_event"]
    assert [r["razorpay_event"] for r in ignored] == ["order.paid"]


def test_verified_unmatched_order_returns_200(backend: FakeGateway) -> None:
    raw = _deliver_capture("order_nobody_made", 10_000, "pay_unmatched")
    _post_webhook(raw)
    unmatched = [r for r in _shared_events() if r.get("event") == "webhook.unmatched_order"]
    assert [r["order_id"] for r in unmatched] == ["order_nobody_made"]


def test_late_capture_after_sandbox_prune_returns_200(backend: FakeGateway) -> None:
    """A capture whose sandbox mapping has expired is accepted and credited to nobody."""
    if store.is_enabled():
        pytest.skip("the in-memory clock is what this ages; Postgres expiry is in test_store.py")
    token = _token()
    alice = _visitor()
    order_id = alice.post("/api/create-order", json={"token": token}).json()["order_id"]
    store.prune_sandboxes(now=time.time() + 8 * 24 * 3600)
    assert store.sandbox_for_order(order_id) is None

    _post_webhook(_deliver_capture(order_id, 10_000, "pay_late"))
    assert _invoice_as(None, token)["status"] == "OVERDUE"
    assert [r.get("order_id") for r in _shared_events() if r.get("event") == "webhook.unmatched_order"] == [order_id]


def test_a_freshly_booted_host_still_prunes(monkeypatch: pytest.MonkeyPatch) -> None:
    """time.monotonic() can start near zero; the first write must prune regardless."""
    store.reset_sandboxes_for_tests()
    calls: list[int] = []
    monkeypatch.setattr(store, "prune_sandboxes", lambda: calls.append(1))
    monkeypatch.setattr(store.time, "monotonic", lambda: 5.0)
    store._maybe_prune_sandboxes()
    store._maybe_prune_sandboxes()
    assert calls == [1]
    store.reset_sandboxes_for_tests()


def test_a_failed_prune_does_not_fail_the_write(monkeypatch: pytest.MonkeyPatch) -> None:
    store.reset_sandboxes_for_tests()

    def broken() -> None:
        raise RuntimeError("prune failed")

    monkeypatch.setattr(store, "prune_sandboxes", broken)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    store.save_sandbox_invoice("sbx-prune", "INV-1", {"status": "PROMISED"})
    assert store.load_sandbox_invoices("sbx-prune") == {"INV-1": {"status": "PROMISED"}}
    store.reset_sandboxes_for_tests()


def test_a_visitors_gateway_failure_reaches_the_operator_log(
    backend: FakeGateway, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Misconfiguration is about the deployment, so it must not vanish into a sandbox."""

    def unreachable(**_: Any) -> dict:
        raise ConnectionError("gateway down")

    monkeypatch.setattr(razorpay_gateway, "create_order", unreachable)
    alice = _visitor()
    assert alice.post("/api/create-order", json={"token": _token()}).status_code == 502
    failed = [r for r in _shared_events() if r.get("event") == "order.failed"]
    assert len(failed) == 1 and "sandbox" not in failed[0]
    assert "order.failed" not in [r["event"] for r in sandbox.read_events(_sandbox_of(alice))]
