"""Serve a captured benchmark run instead of recomputing it.

A live-LLM run costs two minutes and real model budget, and it is not repeatable: asked
again on the same seed, the model can escalate a different account. A recorded demo needs
one fixed run, so `runs/seed<N>_live.json` -- the output of
`python run_experiment.py --seed <N> --live-llm --output json --save <path>` -- is replayed
verbatim.

Nothing here invents a number. The file is a real run's output; a missing file, or one
computed for a different `as_of`, falls through to running the experiment for real rather
than serving a run that does not match what was asked for.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from app.baseline import BaselineDecision
from app.config import PROJECT_ROOT
from app.envelope import Strategy
from app.llm import OFFLINE_EVALUATOR
from app.strategist import StrategistDecision
from run_experiment import ExperimentResult, PortfolioMetrics, refresh_action_labels

logger = logging.getLogger(__name__)

REPLAY_DIR = PROJECT_ROOT / "runs"


def replay_path(seed: int) -> Path:
    """Where a captured live run for `seed` is expected to live."""
    return REPLAY_DIR / f"seed{seed}_live.json"


def load(seed: int, as_of: str | None = None) -> ExperimentResult | None:
    """Return the captured run for `seed`, or None when there is nothing to replay.

    `as_of` must match the run that was captured. Statutory ageing is computed against it,
    so replaying a run under a date it was not computed for would show days-overdue and
    interest that belong to a different clock.
    """
    path = replay_path(seed)
    if not path.exists():
        return None

    try:
        payload: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        # Loud, and then fall through to a real run: a corrupt capture must not be the
        # reason the results page 500s, but it must not pass unnoticed either.
        logger.warning("cannot replay %s, running the experiment instead: %s", path, exc)
        return None

    if as_of and payload.get("as_of") != as_of:
        logger.warning(
            "captured run %s is as-of %s, not %s; running the experiment instead",
            path,
            payload.get("as_of"),
            as_of,
        )
        return None

    agent_decisions = [_labelled(d, payload["is_live_llm"]) for d in payload["agent_decisions"]]
    baseline_decisions = [
        BaselineDecision(**{**d, "strategy": Strategy(d["strategy"])})
        for d in payload["baseline_decisions"]
    ]
    return ExperimentResult(
        seed=payload["seed"],
        as_of=payload["as_of"],
        is_live_llm=payload["is_live_llm"],
        portfolio=PortfolioMetrics(**payload["portfolio"]),
        agent_decisions=agent_decisions,
        baseline_decisions=baseline_decisions,
        comparative_metrics=payload["comparative_metrics"],
        # The action strings are rebuilt through the shared formatter (money), and the verdict is
        # read through to today's casing. The decisions, their model-written reasoning, every
        # rationale and the rest of each verdict are served as captured.
        adjudication_matrix=[
            _current_wording(row)
            for row in refresh_action_labels(
                payload["adjudication_matrix"], agent_decisions, baseline_decisions
            )
        ],
    )


def _current_wording(row: dict[str, Any]) -> dict[str, Any]:
    """A captured matrix row with its verdict in today's sentence case.

    The capture is evidence and is never rewritten, and it predates "Agent wins". The
    figures are untouched; only the capitalisation of the authored verdict is read through.
    """
    verdict = row.get("verdict")
    if isinstance(verdict, str) and verdict.startswith("Agent Win"):
        return {**row, "verdict": "Agent wins" + verdict.removeprefix("Agent Win")}
    return row


def _labelled(row: dict[str, Any], run_was_live: bool) -> StrategistDecision:
    """Rebuild a captured decision with its live/offline label.

    Captures written since decisions carried a label keep their own. Older captures only
    say whether the run was live, so every row inherits that; a policy-rule decision inside
    such a capture (an opted-out debtor) is labelled with its run rather than as offline.
    """
    live = bool(row.get("live", run_was_live))
    reason = row.get("offline_reason") or (None if live else OFFLINE_EVALUATOR)
    return StrategistDecision.model_validate(row).label(live=live, offline_reason=reason)


def write_decisions_to_audit(seed: int) -> int:
    """Replay the captured run's decisions into the audit log the operator console reads.

    `run_experiment` runs inside `isolated_audit_log`, deliberately: a benchmark must not
    write into the log the live envelope folds. That isolation is also why a captured run
    never appears on /operator. This puts those decisions -- the real ones, from the file --
    into the log through the same writer a live decision uses, marked with the capture they
    came from so the trail says where they were made.

    Idempotent: a second call for a run already present writes nothing.
    """
    from app import audit

    # The one shape a `decision.made` row has. Re-implementing it here is how the operator
    # console ends up rendering rows that are missing half their fields.
    from app.strategist import _record_decision

    result = load(seed)
    if result is None:
        raise FileNotFoundError(f"no captured run to replay at {replay_path(seed)}")

    marker = replay_path(seed).name
    already = sum(
        1
        for row in audit.read_recent("decision.made", len(result.agent_decisions))
        if row.get("replayed_from") == marker
    )
    if already >= len(result.agent_decisions):
        return 0

    for decision in result.agent_decisions:
        _record_decision(decision, replayed_from=marker)

    return len(result.agent_decisions)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Replay a captured live run into the audit log")
    parser.add_argument("--seed", type=int, default=2026, help="Seed of the captured run (default: 2026)")
    parser.add_argument(
        "--write-audit",
        action="store_true",
        help="Write the captured run's decisions into the audit log the operator console reads",
    )
    args = parser.parse_args()

    if not args.write_audit:
        run = load(args.seed)
        if run is None:
            raise SystemExit(f"no captured run at {replay_path(args.seed)}")
        print(f"{replay_path(args.seed)}: seed {run.seed}, as-of {run.as_of}, live_llm={run.is_live_llm}")
        print(f"  {len(run.agent_decisions)} agent decisions, {len(run.baseline_decisions)} baseline decisions")
        print(f"  agent: {run.comparative_metrics.get('agent_distribution')}")
        print(f"  baseline: {run.comparative_metrics.get('baseline_distribution')}")
        raise SystemExit(0)

    written = write_decisions_to_audit(args.seed)
    if written:
        print(f"wrote {written} decision.made rows from {replay_path(args.seed).name} to the audit log")
    else:
        print(f"{replay_path(args.seed).name} is already in the audit log; nothing written")
