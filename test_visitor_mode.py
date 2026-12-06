"""Visitor mode: read-only operator views, the signed visitor cookie, and the live budget.

The model is a fake client answering with the deterministic stand-in plus fake usage
metadata. Every test asserts how many times that client was called, because a fake that was
never installed degrades into quiet human handoffs that can still pass a weak assertion.
No test here reaches Gemini; conftest.py blocks the real client regardless.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from google.genai import errors

from app import audit, config, llm, store
from app.envelope import Channel, Language, Tone
from app.messages import DraftedMessage
from app.operator import _REVIEW_QUEUE, is_kill_switch_active, queue_for_review, set_kill_switch
from app.server import DEMO_DONE_COOKIE, VISITOR_COOKIE, app
from run_experiment import _deterministic_mock_llm, run_experiment

OPERATOR_KEY = "visitor-mode-operator-key"
DEBTOR_EMAIL = "ap.private@realbuyer.example"
DEBTOR_PHONE = "+919812345678"
OWNER_ADDRESS = "owner.private@inbox.example"
SECRETS = (DEBTOR_EMAIL, DEBTOR_PHONE, "9812345678", OWNER_ADDRESS)

PROMPT_TOKENS = 2_000
OUTPUT_TOKENS = 500


class FakeModels:
    """Answers like the model would, with billable usage attached."""

    def __init__(self, fail_first_with: Exception | None = None) -> None:
        self.calls: list[str] = []
        self.fail_first_with = fail_first_with

    def generate_content(self, *, model: str, contents: str, config: object) -> SimpleNamespace:
        self.calls.append(model)
        if self.fail_first_with is not None and len(self.calls) == 1:
            raise self.fail_first_with
        return SimpleNamespace(
            text=_deterministic_mock_llm(contents),
            usage_metadata=SimpleNamespace(
                prompt_token_count=PROMPT_TOKENS, total_token_count=PROMPT_TOKENS + OUTPUT_TOKENS
            ),
        )


def _actual_cost(model: str = "gemini-3.6-flash") -> int:
    return llm._cost_micro_usd(model, PROMPT_TOKENS, OUTPUT_TOKENS)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """A private audit log, an empty spend ledger and an empty review queue per test."""
    monkeypatch.setattr(audit, "AUDIT_DIR", tmp_path)
    monkeypatch.setattr(audit, "EVENT_LOG", tmp_path / "events.jsonl")
    monkeypatch.setenv("OPERATOR_API_KEY", OPERATOR_KEY)
    monkeypatch.setenv("LIVE_LLM_ALLOW_EPHEMERAL_BUDGET", "1")
    monkeypatch.setattr(config, "LLM_MODEL", "gemini-3.6-flash")
    monkeypatch.setattr(config, "LLM_FALLBACK_MODELS", ["gemini-3.5-flash-lite"])
    store.reset_live_spend_for_tests()
    _REVIEW_QUEUE.clear()
    set_kill_switch(False)
    yield
    store.reset_live_spend_for_tests()
    _REVIEW_QUEUE.clear()
    set_kill_switch(False)


@pytest.fixture
def fake_model(monkeypatch: pytest.MonkeyPatch) -> FakeModels:
    fake = FakeModels()
    monkeypatch.setattr(config, "GOOGLE_API_KEY", "fake-key-for-tests")
    monkeypatch.setattr(llm, "_get_client", lambda: SimpleNamespace(models=fake))
    return fake


def _caps(monkeypatch: pytest.MonkeyPatch, *, visitor: int, daily: int) -> None:
    monkeypatch.setattr(config, "LIVE_LLM_VISITOR_BUDGET_MICRO_USD", visitor)
    monkeypatch.setattr(config, "LIVE_LLM_DAILY_BUDGET_MICRO_USD", daily)


# --------------------------------------------------------------- operator access


# Every POST route on the app, with the access it is meant to have. A new POST route fails
# this test until someone decides which list it belongs in.
OPERATOR_ONLY_POSTS = {
    "/api/operator/kill-switch",
    "/api/operator/approve",
    "/api/operator/reject",
    "/api/mandate/simulate-webhook",  # simulator; writes a durable audit row
}
PUBLIC_POSTS = {
    "/api/create-order",  # debtor checkout; Razorpay signs the result
    "/api/verify-payment",  # signature-verified callback
    "/api/razorpay/webhook",  # signature-verified webhook
    "/api/promise",  # debtor door
    "/api/dispute",  # debtor door
    "/api/demo/decision",  # guided demo; model spend goes through the visitor budget
    "/demo/enter",  # guided demo; sets a UX cookie and redirects to a fixed page
}


def test_every_post_route_has_a_recorded_access_decision():
    posts = {
        route.path
        for route in app.routes
        if "POST" in getattr(route, "methods", set())
    }
    assert posts == OPERATOR_ONLY_POSTS | PUBLIC_POSTS


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("/api/operator/kill-switch", {"active": True}),
        ("/api/operator/approve", {"debtor_id": "DEB-201"}),
        ("/api/operator/reject", {"debtor_id": "DEB-201"}),
        ("/api/mandate/simulate-webhook", {"mandate_id": "man_1", "failure_code": "INSUFFICIENT_FUNDS"}),
    ],
)
@pytest.mark.parametrize("key", [None, "wrong-key", "ключ-не-тот"])
def test_mutating_operator_routes_refuse_a_visitor(path: str, body: dict, key: str | None):
    _queue_item()
    client = TestClient(app)
    headers = {"X-Operator-Key": key} if key else {}
    # Non-ASCII cannot travel in a header, so it goes through the query string.
    url = f"{path}?key={key}" if key and not key.isascii() else path
    res = client.post(url, json=body, headers=headers if key and key.isascii() else {})
    assert res.status_code == 401
    assert not is_kill_switch_active()
    assert len(_REVIEW_QUEUE.get("DEB-201", [])) == 1
    assert audit.read_recent("mandate.retry_planned", 5) == []


def test_the_mandate_simulator_rejects_unbounded_ids():
    client = TestClient(app, headers={"X-Operator-Key": OPERATOR_KEY})
    body = {"failure_code": "INSUFFICIENT_FUNDS"}
    assert client.post("/api/mandate/simulate-webhook", json={**body, "mandate_id": "m" * 65}).status_code == 422
    assert client.post("/api/mandate/simulate-webhook", json={**body, "mandate_id": "<script>"}).status_code == 422
    assert client.post("/api/mandate/simulate-webhook", json={**body, "mandate_id": "man_101"}).status_code == 200


def test_mutations_fail_closed_when_no_operator_key_is_configured(monkeypatch):
    monkeypatch.setenv("OPERATOR_API_KEY", "")
    res = TestClient(app).post(
        "/api/operator/kill-switch", json={"active": True}, headers={"X-Operator-Key": ""}
    )
    assert res.status_code == 401
    assert not is_kill_switch_active()


# --------------------------------------------------------------------- redaction


def _queue_item(debtor_id: str = "DEB-201") -> None:
    draft = DraftedMessage(
        debtor_id=debtor_id,
        channel=Channel.EMAIL,
        language=Language.EN,
        tone=Tone.FORMAL,
        subject=f"[to {DEBTOR_EMAIL}] Overdue invoice",
        body=f"[Delivery allowlist active: addressed to {DEBTOR_EMAIL} and redirected to "
        f"{OWNER_ADDRESS}.] Call us back on 98123 45678, 98123-45678 or {DEBTOR_PHONE}.",
        is_statutory=False,
        dark_pattern_clean=True,
        recipient_email=DEBTOR_EMAIL,
        recipient_phone=DEBTOR_PHONE,
    )
    queue_for_review(
        debtor_id=debtor_id,
        debtor_name="Private Buyer Pvt Ltd",
        strategy="REQUEST_PAYMENT",
        ask_amount_paise=1_000_000,
        reasoning=f"Reach {DEBTOR_EMAIL} first.",
        draft=draft,
    )


def _seed_contact_data(monkeypatch) -> None:
    monkeypatch.setenv(
        "DEBTOR_CONTACTS", json.dumps({"DEB-201": {"email": DEBTOR_EMAIL, "phone": DEBTOR_PHONE}})
    )
    monkeypatch.setenv("ALLOWED_RECIPIENT", OWNER_ADDRESS)
    _queue_item()
    audit.record(
        "channel.email_sent",
        debtor_id="DEB-201",
        recipient=OWNER_ADDRESS,
        intended_recipient=DEBTOR_EMAIL,
        redirected=True,
    )
    audit.record("channel.whatsapp_sent", debtor_id="DEB-201", recipient=DEBTOR_PHONE)
    audit.record(
        "decision.made",
        debtor_id="DEB-201",
        debtor_name="Private Buyer Pvt Ltd",
        strategy="REQUEST_PAYMENT",
        reasoning=f"Prior reply came from {DEBTOR_EMAIL.upper()}; due 2026-08-26, UTR930353157.",
        channel="email",
        language="en",
        tone="formal",
        action_class="AUTOMATABLE",
        review_required=False,
        confidence=0.9,
        rejected_actions=[],
    )


def _contains_contact(text: str) -> list[str]:
    lowered = text.lower()
    found = [s for s in SECRETS if s.lower() in lowered]
    # A spaced or dashed number ("98123 45678") must not slip past a literal search.
    if "9812345678" in re.sub(r"[\s-]", "", text):
        found.append("9812345678 (with separators)")
    return found


@pytest.mark.parametrize(
    "path",
    ["/operator", "/api/operator/queue", "/api/operator/export?format=json", "/api/operator/export?format=csv"],
)
def test_visitor_views_return_200_with_no_contact_data(monkeypatch, path: str):
    _seed_contact_data(monkeypatch)
    visitor = TestClient(app).get(path)
    assert visitor.status_code == 200
    assert _contains_contact(visitor.text) == []
    # Redaction must not eat the data that is not contact data.
    if "export" in path:
        assert "UTR930353157" in visitor.text and "2026-08-26" in visitor.text

    # Positive control: the same view with the key carries the addresses, so the visitor
    # assertion above is not passing on an empty page.
    operator = TestClient(app).get(path, headers={"X-Operator-Key": OPERATOR_KEY})
    assert operator.status_code == 200
    assert DEBTOR_EMAIL in operator.text or DEBTOR_EMAIL.upper() in operator.text


def test_operator_flag_in_queue_json_and_export_header(monkeypatch):
    _seed_contact_data(monkeypatch)
    client = TestClient(app)
    assert client.get("/api/operator/queue").json()["is_operator"] is False
    assert client.get("/api/operator/export").headers["x-operator-view"] == "false"
    authed = {"X-Operator-Key": OPERATOR_KEY}
    assert client.get("/api/operator/queue", headers=authed).json()["is_operator"] is True
    assert client.get("/api/operator/export", headers=authed).headers["x-operator-view"] == "true"
    assert client.get("/api/operator/export?format=xml").status_code == 400


def test_the_visitor_export_is_bounded_to_the_newest_events():
    limit = config.VISITOR_EXPORT_MAX_EVENTS
    for i in range(limit + 100):
        audit.record("test.bounded", seq=i)
    client = TestClient(app)

    visitor = client.get("/api/operator/export")
    assert visitor.headers["x-export-event-limit"] == str(limit)
    seqs = [e["seq"] for e in visitor.json() if e.get("event") == "test.bounded"]
    assert seqs == list(range(100, limit + 100))  # the newest, oldest first

    csv_rows = client.get("/api/operator/export?format=csv").text.strip().splitlines()
    assert len(csv_rows) == limit + 1  # header + bounded rows

    operator = client.get("/api/operator/export", headers={"X-Operator-Key": OPERATOR_KEY})
    assert operator.headers["x-export-event-limit"] == "none"
    assert len([e for e in operator.json() if e.get("event") == "test.bounded"]) == limit + 100


def test_the_visitor_queue_is_bounded_and_counted():
    for n in range(30):
        _queue_item(debtor_id=f"DEB-{300 + n}")
    client = TestClient(app, cookies={DEMO_DONE_COOKIE: "1"})

    visitor = client.get("/api/operator/queue").json()
    assert (len(visitor["queue"]), visitor["queue_total"], visitor["queue_limit"]) == (25, 30, 25)
    operator = client.get("/api/operator/queue", headers={"X-Operator-Key": OPERATOR_KEY}).json()
    assert (len(operator["queue"]), operator["queue_total"], operator["queue_limit"]) == (30, 30, None)

    page = client.get("/operator").text
    assert "DEB-324" in page and "DEB-325" not in page  # one row per debtor, first 25


# ---------------------------------------------------------------- visitor cookie


def test_first_request_issues_a_signed_httponly_lax_cookie():
    res = TestClient(app).get("/health")
    header = res.headers["set-cookie"]
    assert header.startswith(f"{VISITOR_COOKIE}=")
    assert "HttpOnly" in header and "SameSite=lax" in header
    assert "Secure" not in header  # plain http here; https sets it


def test_a_returning_visitor_keeps_their_id():
    client = TestClient(app)
    client.get("/health")
    res = client.get("/health")
    assert "set-cookie" not in res.headers


@pytest.mark.parametrize("tamper", ["signature", "id", "garbage"])
def test_a_forged_cookie_is_rejected_and_treated_as_a_new_visitor(monkeypatch, tamper: str):
    client = TestClient(app)
    genuine = client.get("/health").cookies[VISITOR_COOKIE]
    visitor_id, _, signature = genuine.rpartition(".")

    # The genuine visitor has spent their whole budget.
    _caps(monkeypatch, visitor=100_000, daily=10_000_000)
    reservation, _ = store.reserve_live_spend(visitor_id, llm.spend_day(), 100_000, 100_000, 10_000_000)
    assert reservation is not None

    forged = {
        "signature": f"{visitor_id}.{'0' * 64}",
        "id": f"{visitor_id[:-1]}{'A' if visitor_id[-1] != 'A' else 'B'}.{signature}",
        "garbage": "not-a-cookie",
    }[tamper]
    fresh = TestClient(app)
    fresh.cookies.set(VISITOR_COOKIE, forged)
    res = fresh.get("/api/results")
    assert res.status_code == 200
    reissued = res.cookies.get(VISITOR_COOKIE)
    assert reissued and reissued.rpartition(".")[0] != visitor_id
    # Treated as someone new: the full cap, not the genuine visitor's empty one.
    assert res.json()["remaining_usd"] == pytest.approx(0.1)


def test_a_missing_cookie_secret_does_not_take_the_app_down():
    for secret in ("", "too-short"):
        env = {**os.environ, "VISITOR_COOKIE_SECRET": secret, "DATABASE_URL": ""}
        env.setdefault("RAZORPAY_KEY_ID", "rzp_test_placeholder")
        env.setdefault("RAZORPAY_KEY_SECRET", "placeholder")
        proc = subprocess.run(
            [sys.executable, "-c", "import app.server; assert app.server._VISITOR_SECRET is None"],
            cwd=Path(__file__).parent,
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stderr
        assert "VISITOR_COOKIE_SECRET" in proc.stderr  # logged loudly at import


def test_without_a_cookie_secret_visitors_get_the_stand_in(monkeypatch, fake_model):
    from app import server

    monkeypatch.setattr(server, "_VISITOR_SECRET", None)
    client = TestClient(app)
    health = client.get("/health")
    assert health.status_code == 200
    assert "set-cookie" not in health.headers

    data = client.get("/api/results?live_llm=true").json()
    assert fake_model.calls == []
    assert data["live_mode"] == "offline" and data["live_available"] is False
    assert set(data["provenance_summary"]["offline_reasons"]) == {
        llm.VISITOR_IDENTITY_UNAVAILABLE,
        "policy_rule",
    }
    # The operator still runs live: only visitor mode depends on the secret.
    operator = client.get("/api/results?live_llm=true", headers={"X-Operator-Key": OPERATOR_KEY})
    assert operator.json()["live_mode"] == "live"


# ----------------------------------------------------------------- live budget


def test_the_budget_stops_a_batch_partway_and_labels_the_rest(monkeypatch, fake_model):
    monkeypatch.setattr(config, "LIVE_LLM_MAX_OUTPUT_TOKENS", 1_000)
    _caps(monkeypatch, visitor=60_000, daily=10_000_000)

    with llm.visitor_budget("visitor-a", standin=_deterministic_mock_llm) as budget:
        result = run_experiment(seed=42, live_llm=True)

    model_path = [d for d in result.agent_decisions if d.offline_reason != "policy_rule"]
    live = [d for d in model_path if d.live]
    offline = [d for d in model_path if not d.live]
    assert 0 < len(live) < len(model_path)
    assert len(fake_model.calls) == len(live) == budget.live_calls
    # Latched: once off, never back on. Live decisions are a prefix of the batch.
    assert model_path[: len(live)] == live
    assert {d.offline_reason for d in offline} == {llm.VISITOR_BUDGET_EXHAUSTED}

    spent, _ = store.live_spend("visitor-a", llm.spend_day())
    assert spent == budget.spent_micro_usd == len(live) * _actual_cost()
    assert spent <= 60_000


def test_concurrent_reservations_never_overspend():
    cap, each, workers = 50_000, 10_000, 24
    barrier = threading.Barrier(workers)
    results: list[str | None] = []
    lock = threading.Lock()

    def reserve() -> None:
        barrier.wait()
        reservation, _ = store.reserve_live_spend("visitor-c", "2026-12-05", each, cap, 10 * cap)
        with lock:
            results.append(reservation)

    threads = [threading.Thread(target=reserve) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sum(1 for r in results if r) == cap // each
    assert store.live_spend("visitor-c", "2026-12-05") == (cap, cap)


def test_settlement_is_idempotent():
    reservation, _ = store.reserve_live_spend("visitor-s", "2026-12-05", 9_000, 100_000, 100_000)
    assert store.settle_live_spend(reservation, 2_000) is True
    assert store.settle_live_spend(reservation, 2_000) is False
    assert store.live_spend("visitor-s", "2026-12-05") == (2_000, 2_000)


def test_the_daily_cap_stops_every_visitor(monkeypatch, fake_model):
    daily_cap = 120_000
    _caps(monkeypatch, visitor=10_000_000, daily=daily_cap)

    # One visitor with a large personal cap runs the day's budget out.
    with llm.visitor_budget("visitor-1", standin=_deterministic_mock_llm) as first:
        run_experiment(seed=42, live_llm=True)
    assert len(fake_model.calls) > 0
    assert first.offline_reason == llm.DAILY_BUDGET_EXHAUSTED

    # Whatever headroom is left is taken by someone else, so the day is exactly full.
    _, daily = store.live_spend("visitor-1", llm.spend_day())
    if daily < daily_cap:
        filler, _ = store.reserve_live_spend("filler", llm.spend_day(), daily_cap - daily, daily_cap, daily_cap)
        assert filler is not None
    calls_before_second = len(fake_model.calls)

    # A fresh visitor, untouched personal budget, gets nothing live.
    with llm.visitor_budget("visitor-2", standin=_deterministic_mock_llm):
        second = run_experiment(seed=42, live_llm=True)

    assert len(fake_model.calls) == calls_before_second
    model_path = [d for d in second.agent_decisions if d.offline_reason != "policy_rule"]
    assert {d.offline_reason for d in model_path} == {llm.DAILY_BUDGET_EXHAUSTED}
    assert store.live_spend("visitor-2", llm.spend_day()) == (0, daily_cap)


def test_an_error_response_releases_its_reservation(monkeypatch):
    fake = FakeModels(fail_first_with=errors.APIError(503, {"error": {"message": "busy"}}))
    monkeypatch.setattr(config, "GOOGLE_API_KEY", "fake-key-for-tests")
    monkeypatch.setattr(llm, "_get_client", lambda: SimpleNamespace(models=fake))
    _caps(monkeypatch, visitor=10_000_000, daily=10_000_000)

    with llm.visitor_budget("visitor-e", standin=_deterministic_mock_llm):
        completion = llm.complete("DEBTOR PROFILE:\n{}\n", response_schema=None)

    assert completion.live is True
    assert fake.calls == ["gemini-3.6-flash", "gemini-3.5-flash-lite"]
    spent, _ = store.live_spend("visitor-e", llm.spend_day())
    assert spent == _actual_cost("gemini-3.5-flash-lite")


def test_no_model_key_means_the_stand_in_and_no_spend(monkeypatch):
    monkeypatch.setattr(config, "GOOGLE_API_KEY", "")
    with llm.visitor_budget("visitor-k", standin=_deterministic_mock_llm):
        completion = llm.complete("DEBTOR PROFILE:\n{}\n")
    assert (completion.live, completion.offline_reason) == (False, llm.LIVE_MODEL_NOT_CONFIGURED)
    assert store.live_spend("visitor-k", llm.spend_day()) == (0, 0)
    assert llm.budget_status("visitor-k")["live_available"] is False


def test_a_per_process_ledger_refuses_visitor_live_calls_unless_opted_in(monkeypatch, fake_model):
    monkeypatch.delenv("LIVE_LLM_ALLOW_EPHEMERAL_BUDGET")
    assert not store.is_enabled()
    with llm.visitor_budget("visitor-x", standin=_deterministic_mock_llm):
        completion = llm.complete("DEBTOR PROFILE:\n{}\n")
    assert (completion.live, completion.offline_reason) == (False, llm.BUDGET_LEDGER_UNAVAILABLE)
    assert fake_model.calls == []
    assert llm.budget_status("visitor-x")["live_available"] is False

    monkeypatch.setenv("LIVE_LLM_ALLOW_EPHEMERAL_BUDGET", "1")
    with llm.visitor_budget("visitor-y", standin=_deterministic_mock_llm):
        assert llm.complete("DEBTOR PROFILE:\n{}\n").live is True


def test_the_deadline_hands_the_rest_of_a_run_to_the_stand_in(monkeypatch, fake_model):
    """A fake clock: every model call takes 10 s. 45 s deadline, 20 s per-attempt timeout,
    so attempts may start at t=0, 10 and 20; the one due at t=30 could outlive the deadline."""
    clock = {"now": 1_000.0}
    monkeypatch.setattr(llm.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(config, "LIVE_LLM_RUN_DEADLINE_SECONDS", 45.0)
    monkeypatch.setattr(config, "LLM_TIMEOUT_MS", 20_000)
    _caps(monkeypatch, visitor=10_000_000, daily=10_000_000)
    answer = fake_model.generate_content

    def slow(**kwargs):
        clock["now"] += 10
        return answer(**kwargs)

    monkeypatch.setattr(fake_model, "generate_content", slow)

    with llm.visitor_budget("visitor-t", standin=_deterministic_mock_llm) as budget:
        result = run_experiment(seed=42, live_llm=True)

    model_path = [d for d in result.agent_decisions if d.offline_reason != "policy_rule"]
    assert [d.live for d in model_path[:3]] == [True, True, True]
    assert {d.offline_reason for d in model_path[3:]} == {llm.DEADLINE}
    assert len(fake_model.calls) == 3
    # Nothing left reserved: the three calls settled to their actual cost.
    assert store._reservations == {}
    assert store.live_spend("visitor-t", llm.spend_day())[0] == budget.spent_micro_usd == 3 * _actual_cost()


def test_the_run_deadline_sits_under_the_vercel_function_limit():
    vercel = json.loads((Path(__file__).parent / "vercel.json").read_text(encoding="utf-8"))
    max_duration = vercel["functions"]["api/index.py"]["maxDuration"]
    assert max_duration - config.LIVE_LLM_RUN_DEADLINE_SECONDS >= 10


# ------------------------------------------------------------ results labelling


def test_results_api_labels_a_mixed_run_and_reports_the_budget(monkeypatch, fake_model):
    monkeypatch.setattr(config, "LIVE_LLM_MAX_OUTPUT_TOKENS", 1_000)
    _caps(monkeypatch, visitor=60_000, daily=10_000_000)

    res = TestClient(app).get("/api/results?live_llm=true")
    assert res.status_code == 200
    data = res.json()

    assert data["live_requested"] is True
    assert data["live_mode"] == "mixed"
    assert data["is_live_llm"] is False  # a mixed run never claims to be live
    summary = data["provenance_summary"]
    assert summary["live"] == len(fake_model.calls) > 0
    assert summary["offline_reasons"][llm.VISITOR_BUDGET_EXHAUSTED] > 0
    assert all(
        ("live" in row and "offline_reason" in row) for row in data["decision_provenance"]
    )
    assert all("agent_live" in row for row in data["adjudication_matrix"])
    assert data["cap_usd"] == pytest.approx(0.06)
    assert 0 <= data["remaining_usd"] < 0.06
    assert data["is_operator"] is False and data["live_budget_applies"] is True
    assert isinstance(data["live_available"], bool)


def test_results_api_offline_run_is_labelled_offline():
    data = TestClient(app).get("/api/results").json()
    assert data["live_mode"] == "offline" and data["is_live_llm"] is False
    assert set(data["provenance_summary"]["offline_reasons"]) == {
        llm.OFFLINE_EVALUATOR,
        "policy_rule",
    }
    for field in ("remaining_usd", "cap_usd", "live_available"):
        assert field in data


def test_an_operator_is_never_capped_but_their_spend_is_logged(monkeypatch, fake_model, caplog):
    # Both caps at zero, and no durable ledger opt-in: a visitor would get nothing live.
    _caps(monkeypatch, visitor=0, daily=0)
    monkeypatch.delenv("LIVE_LLM_ALLOW_EPHEMERAL_BUDGET")
    caplog.set_level("INFO", logger="app.llm")
    client = TestClient(app)
    res = client.get("/api/results?live_llm=true", headers={"X-Operator-Key": OPERATOR_KEY})
    data = res.json()
    assert data["live_mode"] == "live"
    calls = len(fake_model.calls)
    assert calls == data["provenance_summary"]["live"] > 0
    assert data["is_operator"] is True and data["live_budget_applies"] is False
    # Logged per call and in total, and never charged to the visitor ledger.
    assert sum("operator live call" in r.getMessage() for r in caplog.records) == calls
    total = f"{calls} live calls, {calls * _actual_cost()} micro-USD"
    assert any(total in r.getMessage() for r in caplog.records)
    assert store.live_spend("anyone", llm.spend_day()) == (0, 0)


def test_redaction_leaves_operator_data_unchanged_in_memory(monkeypatch):
    """Redaction returns a copy; the live queue an operator acts on keeps its recipient."""
    with patch.dict(os.environ, {"DEBTOR_CONTACTS": json.dumps({"DEB-201": {"email": DEBTOR_EMAIL}})}):
        _queue_item()
        TestClient(app).get("/api/operator/queue")
    assert _REVIEW_QUEUE["DEB-201"][0]["recipient_email"] == DEBTOR_EMAIL


# ------------------------------------------------------- free-text redaction shapes


@pytest.mark.parametrize(
    "contact",
    [
        "98 1234 5678",
        "981-234-5678",
        "98123 45678",
        "98123.45678",
        "00919812345678",
        "+91 98123 45678",
        "0091 98123 45678",
        "022-2345 6789",
        "(022) 2345 6789",
        "ap@acme.example",
        "ap%40acme.example",
        "AP%40ACME.EXAMPLE",
    ],
)
def test_free_text_contacts_are_redacted_without_a_directory_entry(monkeypatch, contact: str):
    from app.contacts import REDACTED, redact_contacts

    monkeypatch.delenv("DEBTOR_CONTACTS", raising=False)
    monkeypatch.delenv("ALLOWED_RECIPIENT", raising=False)
    text = redact_contacts(f"Dispute: wrong goods. Call {contact} after 5pm.")
    assert REDACTED in text
    assert not re.search(r"\d{4}", re.sub(r"[\s\-.()]", "", text)), text
    assert "acme" not in text.lower()


def test_redaction_keeps_what_is_not_contact_data():
    from app.contacts import redact_contacts

    text = (
        "Due 2026-08-26, sent 2026-12-05T10:00:00+00:00, call at 2026-12-05 10:00, "
        "Rs 1,23,456 under UTR930353157 on INV-4184, 12.5% concession, 3 of 7 kept, 45 days."
    )
    assert redact_contacts(text) == text


def test_structured_contacts_are_redacted_whatever_their_type():
    from app.contacts import REDACTED, redact_contacts

    out = redact_contacts(
        {
            "recipient_phone": 919812345678,
            "to": ["ap@acme.example", "ops@acme.example"],
            "by_address": {"ap@acme.example": 1, "ops@acme.example": 2},
            "redirected": True,
            "phone": None,
        }
    )
    assert out["recipient_phone"] == REDACTED
    assert out["to"] == [REDACTED, REDACTED]
    assert sorted(out["by_address"].values()) == [1, 2]  # both kept under redacted keys
    assert "acme" not in json.dumps(out)
    assert out["redirected"] is True and out["phone"] is None


def test_a_visitor_written_dispute_reason_is_redacted_in_the_export(monkeypatch):
    monkeypatch.delenv("DEBTOR_CONTACTS", raising=False)
    audit.record(
        "dispute.raised",
        invoice_id="INV-4184",
        reason="Short delivery. Reach our AP desk on 98 1234 5678 or ap%40buyer.example.",
    )
    export = TestClient(app).get("/api/operator/export").text
    assert "1234 5678" not in export and "buyer.example" not in export
    assert "Short delivery" in export


# ------------------------------------------------- the results page names who decided


def _results_page(path: str = "/results?live_llm=true"):
    from bs4 import BeautifulSoup

    response = TestClient(app, cookies={DEMO_DONE_COOKIE: "1"}).get(path)
    assert response.status_code == 200
    return BeautifulSoup(response.text, "html.parser"), response.text


def test_a_mixed_run_wears_a_mixed_badge_and_a_label_on_every_row(monkeypatch, fake_model):
    monkeypatch.setattr(config, "LIVE_LLM_MAX_OUTPUT_TOKENS", 1_000)
    _caps(monkeypatch, visitor=60_000, daily=10_000_000)

    soup, text = _results_page()
    badge = soup.find(id="run-provenance").get_text(strip=True)
    live_calls = len(fake_model.calls)
    assert badge.startswith("Mixed run: ") and f"{live_calls} live" in badge
    assert "mock" not in text.lower()
    # Each archetype says who decided it, and a mixed run shows both kinds.
    kinds = {el["data-provenance"] for el in soup.select("[data-provenance]")}
    assert {"live", "offline"} <= kinds
    # Why the live request fell short, in a sentence, with the count.
    notes = soup.select_one(".run-notes").get_text(" ", strip=True)
    assert "Your live budget is used up" in notes
    # The request is honoured on the form, not the outcome.
    assert soup.find(id="input-live-llm").has_attr("checked")


def test_an_offline_run_says_so_and_has_no_notes_when_live_was_not_asked_for():
    soup, text = _results_page("/results")
    assert soup.find(id="run-provenance").get_text(strip=True) == "Offline stand-in, not a model"
    assert "mock" not in text.lower()
    assert soup.select_one(".run-notes") is None
    assert not soup.find(id="input-live-llm").has_attr("checked")
    # The one archetype a fixed rule decides says so rather than claiming a stand-in.
    assert "Policy rule" in {el.get_text(strip=True) for el in soup.select("[data-provenance]")}


def test_the_evaluation_form_and_reset_link_carry_a_verified_key(monkeypatch):
    # Issue 42: the form dropped ?key=, so a key holder's non-default seed came back 401.
    monkeypatch.setenv("OPERATOR_API_KEY", "results-key")
    soup, _ = _results_page("/results?key=results-key&seed=7")
    form = soup.find(id="eval-form")
    fields = {i["name"]: i.get("value") for i in form.find_all("input") if i.get("name")}
    assert fields["key"] == "results-key" and fields["seed"] == "7"
    reset = next(a for a in soup.find_all("a") if a.get_text(strip=True).startswith("Reset"))
    assert "key=results-key" in reset["href"]

    # Submitting the form exactly as the browser would still reaches the page.
    submitted = {name: value for name, value in fields.items() if value is not None}
    resubmit = TestClient(app).get("/results", params=submitted, follow_redirects=False)
    assert resubmit.status_code == 200


def test_the_evaluation_form_carries_no_key_for_a_visitor_or_a_forged_one(monkeypatch):
    monkeypatch.setenv("OPERATOR_API_KEY", "results-key")
    for path in ("/results", "/results?key=not-the-key"):
        soup, text = _results_page(path)
        assert soup.find(id="eval-form").find("input", attrs={"name": "key"}) is None
        assert "not-the-key" not in text
