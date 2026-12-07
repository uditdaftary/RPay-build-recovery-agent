"""Data behind the home page. Nothing on the page is typed in; it is computed here.

The page shows one debtor from the seed-42 ledger run through the real policy envelope and
the offline strategist (the deterministic stand-in that `run_experiment.py` uses), and the
twenty-debtor benchmark that same run produces. Two things follow from that:

  * No outcome is authored. Which levers are locked, why, and which one the agent throws are
    read off `evaluate_envelope` and the strategist's own decision, so the page cannot
    drift from the code it describes.
  * Every figure is offline, seed 42. The live-model figures (the recorded run and the
    ablation) live in `LIVE_EVIDENCE` below, kept apart so a live number never sits in an
    offline figure.

The result is a pure function of the seed, so it is computed once per process.
"""

from __future__ import annotations

import logging
import re
from copy import deepcopy
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from app.envelope import NO_HISTORY, ActionClass, Strategy, evaluate_envelope
from app.ledger import agent_view, balance_paise, generate
from run_experiment import run_experiment

logger = logging.getLogger(__name__)

# The same published run `/results` serves. server.py pins its own copy and a test holds the
# two equal; the import runs one way (server imports this module), so it cannot be shared.
SEED = 42
AS_OF = "2026-08-26"

# The debtor the lever frame is drawn for. Chosen because it is the ledger's published
# dispute case (matrix case 3), five of its eight levers lock, Escalate is held on three
# independent grounds, and the lever the agent throws carries a resolution link. Other
# debtors lock more (DEB-008 locks seven) but throw WAIT, which has no link to follow.
# Which levers lock and which one is thrown are computed, never stated here.
FEATURED_DEBTOR_ID = "DEB-020"

# Escalation ladder order: hold off, reconcile, ask, take a date, negotiate, resolve,
# escalate, hand off. Reads left to right as increasing intervention.
LEVER_ORDER: tuple[Strategy, ...] = (
    Strategy.WAIT,
    Strategy.RECONCILE,
    Strategy.REQUEST_PAYMENT,
    Strategy.OBTAIN_PROMISE,
    Strategy.NEGOTIATE_PARTIAL,
    Strategy.RESOLVE_DISPUTE,
    Strategy.ESCALATE,
    Strategy.HUMAN_HANDOFF,
)

# Short plate text for a lock, matched against the envelope's own reason. First match wins,
# so the specific phrasings come before the generic "dispute". A reason that matches nothing
# is shown clipped and logged, and a test sweeps every debtor on the book so none does.
_GUARDRAIL_LABELS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(pattern, re.IGNORECASE), text)
    for pattern, text in (
        (r"no disputed invoices", "No dispute to resolve"),
        (r"opted out", "Opted out"),
        (r"no collectible balance", "Nothing collectible"),
        (r"no TDS discrepancy", "Nothing to reconcile"),
        (r"cooldown", "Contact cooldown"),
        (r"escalations already sent", "Escalation ceiling"),
        (r"open promise", "Promise running"),
        (r"too small", "Balance too small"),
        (r"trader", "Trader outside MSMED"),
        (r"udyam|msmed", "Outside MSMED"),
        (r"unknown", "Account value unknown"),
        (r"exposure|relationship", "Relationship protected"),
        (r"dispute", "Open dispute"),
    )
)
_FALLBACK_LABEL_LENGTH = 28

# The recorded live-model evidence. It is not recomputed at request time: the saved runs
# live in `runs/`, which the deployment bundle does not carry. `test_home.py` recomputes every
# figure from those files with the ablation's own scorer, so a change to either side fails.
LIVE_EVIDENCE: dict[str, Any] = {
    "captured": {"seed": 2026, "calendar_notices": 19, "withheld": 18},
    "ablation": {
        "seeds": (2026, 7, 42, 1729),
        "debtors": 79,
        "calendar_notices": 78,
        "live_withheld": 68,
        "live_sent": 10,
        "envelope_withheld": 34,
        "envelope_sent": 44,
        "live_protected_sent": 1,
        "envelope_protected_sent": 21,
        "calendar_protected_sent": 53,
        "labelled": 56,
        "live_labelled_correct": 45,
        "reliable_late_payers": 9,
        "reliable_late_payers_waited": 0,
        "model_decisions": 79,
        "handoffs_chosen": 0,
        # Legal notices the live arm sent on seed 2026 in the captured run, the first
        # ablation run and the repeat, in that order.
        "notices_by_run": (1, 2, 3),
    },
}


def guardrail_label(reason: str) -> str:
    """The short plate text for one ground an envelope reason gives."""
    for pattern, text in _GUARDRAIL_LABELS:
        if pattern.search(reason):
            return text
    logger.warning("no short guardrail label for envelope reason %r", reason)
    return reason[:_FALLBACK_LABEL_LENGTH]


def _sentence(clause: str) -> str:
    clause = clause.strip()
    clause = clause[:1].upper() + clause[1:]
    return clause if clause.endswith(".") else f"{clause}."


def split_grounds(reason: str) -> list[dict[str, str]]:
    """The independent grounds behind one lock. The envelope joins them with "; also "."""
    return [
        {"label": guardrail_label(clause), "text": _sentence(clause)}
        for clause in reason.split("; also ")
    ]


@lru_cache(maxsize=1)
def _compute() -> dict[str, Any]:
    experiment = run_experiment(seed=SEED, as_of=AS_OF)
    ledger = generate(seed=SEED)
    ledger["as_of"] = AS_OF

    merchants = {m["merchant_id"]: m for m in ledger["merchants"]}
    debtors = {d["debtor_id"]: d for d in ledger["debtors"]}
    invoices_by_debtor: dict[str, list[dict[str, Any]]] = {}
    for invoice in ledger["invoices"]:
        invoices_by_debtor.setdefault(invoice["debtor_id"], []).append(invoice)

    agent_by_id = {d.debtor_id: d for d in experiment.agent_decisions}
    baseline_by_id = {d.debtor_id: d for d in experiment.baseline_decisions}

    # The envelope the strategist consulted for this debtor, evaluated the same way
    # `decide_for_debtor` does: agent view only, no running history.
    debtor = debtors[FEATURED_DEBTOR_ID]
    invoices = invoices_by_debtor[FEATURED_DEBTOR_ID]
    merchant = merchants[debtor["merchant_id"]]
    envelope = evaluate_envelope(agent_view(debtor), invoices, merchant, history=NO_HISTORY)
    decision = agent_by_id[FEATURED_DEBTOR_ID]

    levers = []
    for number, strategy in enumerate(LEVER_ORDER, start=1):
        reason = envelope.excluded_reasons.get(strategy)
        levers.append(
            {
                "number": number,
                "strategy": strategy.value,
                "locked": reason is not None,
                "chosen": strategy == decision.strategy,
                "grounds": split_grounds(reason) if reason else [],
                "review_first": (
                    reason is None
                    and envelope.action_classes[strategy] == ActionClass.REVIEW_REQUIRED
                ),
            }
        )

    resolution_path = urlsplit(decision.resolution_url).path if decision.resolution_url else None
    resolution_invoice = next(
        (inv for inv in invoices if resolution_path and resolution_path.endswith(inv["invoice_id"])),
        None,
    )

    board = [
        {
            "debtor_id": agent.debtor_id,
            "name": agent.debtor_name,
            "days_overdue": baseline_by_id[agent.debtor_id].days_overdue,
            "calendar": baseline_by_id[agent.debtor_id].strategy.value,
            "agent": agent.strategy.value,
        }
        for agent in experiment.agent_decisions
    ]

    metrics = experiment.comparative_metrics
    matrix = experiment.adjudication_matrix
    return {
        "seed": SEED,
        "as_of": AS_OF,
        "debtor": {
            "id": debtor["debtor_id"],
            "name": debtor["name"],
            "supplier": merchant["name"],
            "invoice_id": resolution_invoice["invoice_id"] if resolution_invoice else None,
            "invoice_count": len(invoices),
            "amount_paise": balance_paise(resolution_invoice) if resolution_invoice else 0,
            "days_overdue": resolution_invoice["days_overdue"] if resolution_invoice else 0,
            "invoice_state": str(resolution_invoice["state"]) if resolution_invoice else None,
        },
        "levers": levers,
        "locked_count": sum(1 for lever in levers if lever["locked"]),
        "free_strategies": [lever["strategy"] for lever in levers if not lever["locked"]],
        "decision": {
            "strategy": decision.strategy.value,
            "channel": decision.channel.value,
            "tone": decision.tone.value,
            "reasoning": decision.reasoning,
            "rejected": [
                {"strategy": r.strategy.value, "reason": r.reason}
                for r in decision.rejected_actions
            ],
            "review_required": decision.review_required,
            "resolution_path": resolution_path,
        },
        "board": board,
        "portfolio": {
            "debtors": experiment.portfolio.total_debtors,
            "invoices": experiment.portfolio.total_invoices,
        },
        "offline": {
            "debtors": metrics["total_evaluated_debtors"],
            "agent_distribution": dict(metrics["agent_distribution"]),
            "calendar_distribution": dict(metrics["baseline_distribution"]),
            "agent_touches": metrics["agent_touches"],
            "calendar_touches": metrics["baseline_touches"],
            "matrix_total": len(matrix),
            "matrix_agent_wins": sum(1 for row in matrix if row["verdict"].startswith("Agent wins")),
            "oldest_invoice_past_day_30": sum(1 for row in board if row["days_overdue"] > 30),
        },
        "live": LIVE_EVIDENCE,
    }


def home_context() -> dict[str, Any]:
    """A copy, so a caller that decorates the context cannot change the next request's."""
    return deepcopy(_compute())
