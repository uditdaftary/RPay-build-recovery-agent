"""The guided demo: one seeded debtor taken through the real engine.

Nothing here is a recording. `run` calls the same `decide_for_debtor`, envelope and message
drafter the pipeline uses, on a debtor from `data/ledger.json`, and reads the audit row the
decision wrote. Two properties are deliberate:

  * It runs inside `isolated_audit_log`. A real `decision.made` row with a channel starts the
    debtor's contact cooldown, and `contact_history` folds the shared log on every decision,
    so a visitor's demo must not lock the money asks for the next visitor. The row is read
    back from the scratch log, so step 5 shows the row the engine really wrote.
  * The caller chooses the model scope. The server passes the visitor's live budget, or the
    offline stand-in; this module never opens a path to the model itself.

The debtor is chosen, not computed: a trading supplier, six overdue invoices, no TDS and no
dispute, so three levers are locked with different reasons and the calendar baseline would
send a statutory demand the supplier is not entitled to make.
"""

from __future__ import annotations

import functools
import json
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass
from datetime import date
from typing import Any

from app import audit, llm
from app.config import PROJECT_ROOT
from app.envelope import NO_HISTORY, Channel, Strategy, evaluate_envelope
from app.ledger import agent_view
from app.messages import DraftedMessage, draft_message_for_decision
from app.strategist import (
    MODEL_OUTPUT_UNPARSEABLE,
    MODEL_UNAVAILABLE,
    POLICY_RULE,
    StrategistDecision,
    _resolution_url,
    decide_for_debtor,
)
from run_experiment import _deterministic_mock_llm, isolated_audit_log, run_experiment

DEMO_DEBTOR_ID = "DEB-018"

# The benchmark step reads the published run, the same one /results opens on.
BENCHMARK_SEED = 42
BENCHMARK_AS_OF = "2026-08-26"

# Strategies that contact nobody, so there is no message to draft or show.
NO_MESSAGE = frozenset({Strategy.WAIT, Strategy.HUMAN_HANDOFF})

ModelScope = Callable[[], AbstractContextManager[Any]]

# Why a decision did not come from the live model, as a sentence for a visitor. The keys are
# the constants in app.llm and app.strategist; an unlisted reason is shown as given.
OFFLINE_REASONS: dict[str, str] = {
    llm.OFFLINE_EVALUATOR: "The offline stand-in answered. It is a fixed rule set that imitates the model's output format, not a model.",
    llm.LIVE_MODEL_NOT_CONFIGURED: "No Gemini key is configured on this server, so the offline stand-in answered.",
    llm.BUDGET_LEDGER_UNAVAILABLE: "The live spend ledger is unavailable, so no live call was made and the offline stand-in answered.",
    llm.VISITOR_IDENTITY_UNAVAILABLE: "This visit could not be identified, so no live budget could be charged and the offline stand-in answered.",
    llm.DEADLINE: "The live run reached its time limit, so the offline stand-in answered.",
    llm.VISITOR_BUDGET_EXHAUSTED: "Your live budget is used up, so the offline stand-in answered.",
    llm.DAILY_BUDGET_EXHAUSTED: "Today's live budget for all visitors is used up, so the offline stand-in answered.",
    POLICY_RULE: "A fixed policy rule decided this account. No model was asked.",
    MODEL_UNAVAILABLE: "The live model could not be reached, so the account went to a person. The stand-in was not used.",
    MODEL_OUTPUT_UNPARSEABLE: "The live model's answer could not be read, so the account went to a person. The stand-in was not used.",
}

# The two reasons where a live call was attempted and failed. The decision is a human
# handoff, which is neither a live answer nor the stand-in, so it gets its own label.
_LIVE_FAILURES = frozenset({MODEL_UNAVAILABLE, MODEL_OUTPUT_UNPARSEABLE})


@dataclass(frozen=True)
class DemoCase:
    as_of: str
    # The raw ledger row still carries the hidden behaviour parameters. It goes to the
    # engine, which projects it with `agent_view`; templates only ever see `debtor_view`.
    debtor: dict[str, Any]
    merchant: dict[str, Any]
    invoices: list[dict[str, Any]]

    @property
    def debtor_view(self) -> dict[str, Any]:
        return agent_view(self.debtor)


@dataclass(frozen=True)
class Lever:
    strategy: str
    locked: bool
    reason: str | None


@dataclass(frozen=True)
class DemoRun:
    decision: StrategistDecision
    message: DraftedMessage | None
    log_row: dict[str, Any]


@functools.cache
def _ledger() -> dict[str, Any] | None:
    path = PROJECT_ROOT / "data" / "ledger.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def ledger_summary() -> dict[str, Any] | None:
    ledger = _ledger()
    if ledger is None:
        return None
    return {
        "seed": ledger["seed"],
        "as_of": ledger["as_of"],
        "debtors": len(ledger["debtors"]),
        "invoices": len(ledger["invoices"]),
        "merchants": len(ledger["merchants"]),
    }


def load_case(debtor_id: str = DEMO_DEBTOR_ID) -> DemoCase | None:
    """The demo debtor with their merchant and invoices, or None when the ledger is absent."""
    ledger = _ledger()
    if ledger is None:
        return None
    debtor = next((d for d in ledger["debtors"] if d["debtor_id"] == debtor_id), None)
    if debtor is None:
        return None
    merchant = next(m for m in ledger["merchants"] if m["merchant_id"] == debtor["merchant_id"])
    invoices = [i for i in ledger["invoices"] if i["debtor_id"] == debtor_id]
    return DemoCase(as_of=ledger["as_of"], debtor=debtor, merchant=merchant, invoices=invoices)


def envelope_view(case: DemoCase) -> dict[str, Any]:
    """The policy envelope for the case: every strategy, open or locked, and why.

    Evaluated with `NO_HISTORY`, the same history `run` hands the decision, so the locks on
    screen are the locks the decision ran under.
    """
    envelope = evaluate_envelope(case.debtor_view, case.invoices, case.merchant, history=NO_HISTORY)
    levers = [
        Lever(
            strategy=strategy.value,
            locked=strategy in envelope.excluded_reasons,
            reason=envelope.excluded_reasons.get(strategy),
        )
        for strategy in Strategy
    ]
    return {
        "levers": levers,
        "locked": sum(1 for lever in levers if lever.locked),
        "msme_eligible": envelope.is_msme_eligible,
        "msme_reason": envelope.msme_eligibility_reason,
        "collectible_paise": envelope.collectible_paise,
    }


def standin_scope() -> AbstractContextManager[Any]:
    """The deterministic stand-in, with no model call and no budget involved."""
    return llm.override_complete(_deterministic_mock_llm)


def run(case: DemoCase, scope: ModelScope) -> DemoRun:
    """Decide, draft and read back the logged row, all inside a scratch audit log."""
    with isolated_audit_log(), scope():
        decision = decide_for_debtor(
            case.debtor,
            case.invoices,
            case.merchant,
            as_of_date=case.as_of,
            history=NO_HISTORY,
        )
        message = None
        if decision.strategy not in NO_MESSAGE and decision.channel != Channel.NONE:
            message = draft_message_for_decision(
                decision,
                case.debtor_view,
                case.invoices,
                case.merchant,
                as_of=date.fromisoformat(case.as_of),
            )
        rows = audit.read_recent("decision.made", 1)
    if not rows:
        raise RuntimeError("the demo decision wrote no decision.made row to the scratch log")
    return DemoRun(decision=decision, message=message, log_row=rows[-1])


def provenance(decision: StrategistDecision) -> dict[str, str]:
    """Who made this decision, in the three kinds a page may show. Never blended."""
    return provenance_of(decision.live, decision.offline_reason)


def provenance_of(live: bool, offline_reason: str | None) -> dict[str, str]:
    """`provenance` from the two fields a decision carries, for rows that hold only those."""
    detail = OFFLINE_REASONS.get(offline_reason or "", offline_reason or "")
    if live:
        return {
            "kind": "live",
            "label": "Live Gemini",
            "detail": "A live model call made this decision, charged to the live budget.",
        }
    if offline_reason in _LIVE_FAILURES:
        return {"kind": "failed", "label": "Live model failed", "detail": detail}
    # A rule decided it and no model was asked, so "stand-in" would name the wrong thing.
    label = "Policy rule" if offline_reason == POLICY_RULE else "Offline stand-in"
    return {"kind": "offline", "label": label, "detail": detail}


def resolution_token(case: DemoCase, decision: StrategistDecision | None = None) -> str | None:
    """The invoice id the debtor's page opens on: the decision's link, else the oldest balance."""
    url = decision.resolution_url if decision is not None else None
    if url is None:
        url = _resolution_url(case.invoices, Strategy.REQUEST_PAYMENT)
    return url.rsplit("/", 1)[-1] if url else None


def message_view(message: DraftedMessage | None) -> dict[str, Any] | None:
    if message is None:
        return None
    view = asdict(message)
    # Enum members as plain strings, so the page and the JSON carry the same values.
    for key in ("channel", "language", "tone"):
        view[key] = str(view[key].value if hasattr(view[key], "value") else view[key])
    return view


def _tally(distribution: dict[str, int]) -> list[tuple[str, int]]:
    """Strategy counts, most used first, ties in strategy order."""
    order = {s.value: i for i, s in enumerate(Strategy)}
    return sorted(distribution.items(), key=lambda item: (-item[1], order.get(item[0], len(order))))


def comparison() -> dict[str, Any]:
    """Calendar baseline against the agent for every debtor in the published run.

    Always the offline stand-in at the benchmark seed, so anyone can reproduce it. The
    page says so; a live decision in step 2 does not change this table.
    """
    result = run_experiment(seed=BENCHMARK_SEED, as_of=BENCHMARK_AS_OF)
    baseline = {b.debtor_id: b for b in result.baseline_decisions}
    rows = [
        {
            "debtor_id": a.debtor_id,
            "debtor_name": a.debtor_name,
            "calendar": baseline[a.debtor_id].strategy.value,
            "agent": a.strategy.value,
        }
        for a in result.agent_decisions
        if a.debtor_id in baseline
    ]
    metrics = result.comparative_metrics
    return {
        "rows": rows,
        "seed": result.seed,
        "as_of": result.as_of,
        "calendar_distribution": metrics["baseline_distribution"],
        "agent_distribution": metrics["agent_distribution"],
        "calendar_tally": _tally(metrics["baseline_distribution"]),
        "agent_tally": _tally(metrics["agent_distribution"]),
        "total": metrics["total_evaluated_debtors"],
    }
