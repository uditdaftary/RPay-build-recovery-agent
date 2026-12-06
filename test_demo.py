"""The guided demo: the scenario module, the /demo page and the decision endpoint.

The demo is a showcase of the real engine, so these tests check that what it shows is the
engine's own output (not text in a template), that it labels live and offline decisions
without blending them, and that a visitor's run touches no shared state.
"""

from __future__ import annotations

import pytest

from app import audit, demo, llm
from app.envelope import ActionClass, Channel, Language, Strategy, Tone
from app.operator import _REVIEW_QUEUE
from app.strategist import (
    MODEL_OUTPUT_UNPARSEABLE,
    MODEL_UNAVAILABLE,
    StrategistDecision,
)


@pytest.fixture(autouse=True)
def _private_state(monkeypatch: pytest.MonkeyPatch, tmp_path):
    """A private audit log and an empty review queue, so 'nothing was written' is checkable."""
    monkeypatch.setattr(audit, "AUDIT_DIR", tmp_path)
    monkeypatch.setattr(audit, "EVENT_LOG", tmp_path / "events.jsonl")
    _REVIEW_QUEUE.clear()
    yield
    _REVIEW_QUEUE.clear()


def _decision(*, live: bool, reason: str | None = None) -> StrategistDecision:
    return StrategistDecision(
        debtor_id="DEB-018",
        debtor_name="Mahalaxmi Hardware",
        strategy=Strategy.REQUEST_PAYMENT,
        channel=Channel.EMAIL,
        language=Language.EN,
        tone=Tone.FIRM,
        reasoning="r",
        confidence=0.9,
        action_class=ActionClass.AUTOMATABLE,
    ).label(live=live, offline_reason=reason)


def test_the_case_hands_templates_only_the_agent_view():
    case = demo.load_case()
    assert case is not None and case.debtor["debtor_id"] == demo.DEMO_DEBTOR_ID
    # The raw ledger row carries the hidden behaviour parameters; the view must not.
    assert "behaviour" in case.debtor
    assert "behaviour" not in case.debtor_view
    assert case.merchant["udyam_activity"] == "trading"
    assert len(case.invoices) >= 3


def test_the_locks_are_the_envelopes_and_each_carries_its_reason():
    case = demo.load_case()
    view = demo.envelope_view(case)
    assert [lever.strategy for lever in view["levers"]] == [s.value for s in Strategy]
    locked = {lever.strategy: lever.reason for lever in view["levers"] if lever.locked}
    # Three different reasons, one of them the trader's exclusion from the statutory route.
    assert set(locked) == {"RESOLVE_DISPUTE", "RECONCILE", "ESCALATE"}
    assert "trader" in locked["ESCALATE"]
    assert all(reason for reason in locked.values())
    assert view["locked"] == 3 and view["msme_eligible"] is False


def test_the_offline_run_decides_inside_a_scratch_log_and_touches_nothing_shared():
    case = demo.load_case()
    run = demo.run(case, demo.standin_scope)

    assert run.decision.strategy not in demo.NO_MESSAGE
    assert run.decision.live is False
    assert run.decision.offline_reason == llm.OFFLINE_EVALUATOR
    # The row step 5 shows is the one the engine wrote for this very decision.
    assert run.log_row["event"] == "decision.made"
    assert run.log_row["strategy"] == run.decision.strategy.value
    assert run.log_row["debtor_id"] == demo.DEMO_DEBTOR_ID
    assert run.message is not None and run.message.body

    # A logged contact starts a debtor's cooldown, so the real log must not hear about it.
    assert audit.read_all() == []
    assert _REVIEW_QUEUE == {}


def test_a_decision_that_contacts_nobody_has_no_message(monkeypatch: pytest.MonkeyPatch):
    case = demo.load_case()

    def wait(prompt: str, **_: object) -> str:
        return (
            '{"strategy": "WAIT", "channel": "none", "language": "en", "tone": "neutral",'
            ' "ask_amount_paise": 0, "reasoning": "hold", "rejected_actions": [],'
            ' "confidence": 0.8, "review_required": false}'
        )

    run = demo.run(case, lambda: llm.override_complete(wait))
    assert run.decision.strategy == Strategy.WAIT
    assert run.message is None


@pytest.mark.parametrize(
    ("decision", "kind"),
    [
        (_decision(live=True), "live"),
        (_decision(live=False, reason=llm.OFFLINE_EVALUATOR), "offline"),
        (_decision(live=False, reason=llm.VISITOR_BUDGET_EXHAUSTED), "offline"),
        (_decision(live=False, reason=MODEL_UNAVAILABLE), "failed"),
        (_decision(live=False, reason=MODEL_OUTPUT_UNPARSEABLE), "failed"),
    ],
)
def test_every_decision_gets_exactly_one_provenance_label(decision, kind):
    label = demo.provenance(decision)
    assert label["kind"] == kind
    assert label["label"] and label["detail"]
    # A failed live call is never described as the stand-in answering.
    if kind == "failed":
        assert "stand-in answered" not in label["detail"]


def test_the_comparison_is_the_published_run_for_all_twenty_debtors():
    result = demo.comparison()
    assert result["total"] == 20 and len(result["rows"]) == 20
    assert result["calendar_distribution"] == {"ESCALATE": 20}
    assert sum(result["agent_distribution"].values()) == 20
    assert demo.DEMO_DEBTOR_ID in {row["debtor_id"] for row in result["rows"]}


def test_the_resolution_link_is_a_relative_invoice_id():
    case = demo.load_case()
    token = demo.resolution_token(case)
    assert token in {invoice["invoice_id"] for invoice in case.invoices}
