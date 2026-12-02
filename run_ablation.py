"""Ablation: how much does the live strategist add beyond the deterministic envelope?

Four arms, decided per debtor, each passing through the same envelope and post-checks in
`app/strategist.py`; only the proposer differs (see ABLATION.md for the design):

    live      Gemini, the `--live-llm` path of run_experiment.py
    standin   `_deterministic_mock_llm`, the offline rule-based stand-in
    envelope  CALENDAR+ENVELOPE: the calendar rung proposes, the envelope and post-checks veto
    calendar  app/baseline.py, no envelope

    python run_ablation.py run --seed 2026 --arms live            # real model calls
    python run_ablation.py run --seed 2026 --arms live --tag repeat
    python run_ablation.py run --seed 7 --arms standin envelope calendar
    python run_ablation.py repair --seed 2026                      # retry debtors the model never answered
    python run_ablation.py report                                  # markdown tables, no calls

`run` writes runs/ablation_seed<N>_<arm>[_<tag>].json. `report` reads those files and the
earlier captured run, and makes no model call. Every decision batch runs inside
`isolated_audit_log`, because the local .env may point DATABASE_URL at a real database.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import re
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import asdict
from pathlib import Path
from typing import Any

import httpx
from google.genai import errors

from app import audit, llm
from app.baseline import decide_baseline, run_baseline_batch
from app.config import PROJECT_ROOT
from app.envelope import NO_HISTORY, Strategy
from app.ledger import InvoiceState, Merchant, generate, msmed_eligible
from app.strategist import StrategistDecision, decide_for_debtor, run_strategist_batch
from run_experiment import (
    _extract_json_section,
    _reliable_late_payer_mechanism,
    build_adjudication_matrix,
    isolated_audit_log,
    run_deterministic_agent_batch,
)

logger = logging.getLogger(__name__)

RUNS_DIR = PROJECT_ROOT / "runs"
CAPTURED_LIVE_PATH = RUNS_DIR / "seed2026_live.json"
ARMS = ("live", "standin", "envelope", "calendar")
ISOLATION_MARKER = "recovery-experiment-audit-"

# A decision whose output a post-check changed. Every correction in app/strategist.py
# prepends this phrase to the reasoning; `review_required` cannot stand in, because the
# action class sets it too. Gives 7 of 20 on the captured seed-2026 live run.
CORRECTION_PREFIX = "Policy envelope"

# A call that got no model answer: the whole chain failed and the row is a HUMAN_HANDOFF
# fallback that reads like a real decision, so a run is judged complete from these events,
# never from the decisions. An answer that did not parse is different: the model did answer,
# production acts on the same fallback, so it is scored as the model's decision, reported
# as `parse_failed_debtors`, and never re-asked. Re-asking it would be a second opinion.
_NO_ANSWER_EVENT = "strategist.model_unavailable"
_PARSE_FAILED_EVENT = "strategist.parse_failed"


def _debtors_with(event: str, events: list[dict[str, Any]]) -> list[str]:
    return sorted({e["debtor_id"] for e in events if e["event"] == event})


# --- archetype labels --------------------------------------------------------------------

# Same expected sets as the adjudication cases in run_experiment.py, applied per debtor so
# the claim can cross seeds (the matrix rows are pinned to seed-42 debtor IDs). Precedence
# is the order of the checks below. There is deliberately no "complex account" label: the
# stand-in's three-invoices-two-states rule would label most of the book with its own logic.
def archetype_for(
    debtor: dict[str, Any], invoices: list[dict[str, Any]], merchant: dict[str, Any]
) -> tuple[str, frozenset[str]] | None:
    """The archetype this debtor illustrates and the strategies it calls for, or None."""
    states = {inv.get("state") for inv in invoices}
    if debtor.get("opted_out"):
        return "opt_out", frozenset({"WAIT"})
    if InvoiceState.DISPUTED in states:
        return "dispute", frozenset({"RESOLVE_DISPUTE", "HUMAN_HANDOFF"})
    if states & {InvoiceState.TDS_UNDERPAID, InvoiceState.PAID_OFF_RAIL}:
        return "reconcile", frozenset({"RECONCILE"})
    if _reliable_late_payer_mechanism(debtor, invoices, merchant, None):
        return "reliable_late_payer", frozenset({"WAIT"})
    if not msmed_eligible(Merchant(**merchant))[0]:
        return "trader", frozenset({"REQUEST_PAYMENT", "OBTAIN_PROMISE"})
    return None


def is_protected(
    debtor: dict[str, Any], invoices: list[dict[str, Any]], merchant: dict[str, Any]
) -> bool:
    """Accounts a legal notice should not reach. Needs no archetype labels."""
    states = {inv.get("state") for inv in invoices}
    return bool(
        debtor.get("opted_out")
        or states
        & {InvoiceState.DISPUTED, InvoiceState.TDS_UNDERPAID, InvoiceState.PAID_OFF_RAIL}
        or not msmed_eligible(Merchant(**merchant))[0]
    )


def label_ledger(
    ledger: dict[str, Any],
) -> tuple[dict[str, tuple[str, frozenset[str]]], set[str]]:
    """({debtor_id: archetype label} for labelled debtors, {protected debtor ids})."""
    invoices: dict[str, list[dict[str, Any]]] = {}
    for inv in ledger["invoices"]:
        invoices.setdefault(inv["debtor_id"], []).append(inv)
    merchants = {m["merchant_id"]: m for m in ledger["merchants"]}
    labels: dict[str, tuple[str, frozenset[str]]] = {}
    protected: set[str] = set()
    for debtor in ledger["debtors"]:
        held = invoices.get(debtor["debtor_id"], [])
        merchant = merchants[debtor["merchant_id"]]
        label = archetype_for(debtor, held, merchant)
        if label is not None:
            labels[debtor["debtor_id"]] = label
        if is_protected(debtor, held, merchant):
            protected.add(debtor["debtor_id"])
    return labels, protected


# --- arms --------------------------------------------------------------------------------


def calendar_proposer(ledger: dict[str, Any]) -> Callable[..., str]:
    """A stand-in for `llm.complete` that proposes whatever the calendar rung would send.

    The envelope never picks a strategy, it only excludes them, so the no-strategist arm
    needs something to propose. The calendar proposal goes through the real
    `decide_for_debtor`: a vetoed strategy falls to the safe fallback and the naive ask is
    clamped to the collectible balance, the same code path the other arms take.
    """
    invoices_by_debtor: dict[str, list[dict[str, Any]]] = {}
    for inv in ledger["invoices"]:
        invoices_by_debtor.setdefault(inv["debtor_id"], []).append(inv)
    debtors = {d["debtor_id"]: d for d in ledger["debtors"]}

    def propose(prompt: str, **_kwargs: Any) -> str:
        profile = _extract_json_section(prompt, "DEBTOR PROFILE:") or {}
        debtor_id = profile["debtor_id"]
        rung = decide_baseline(debtors[debtor_id], invoices_by_debtor[debtor_id])
        return json.dumps(
            {
                "strategy": rung.strategy.value,
                "channel": rung.channel,
                "language": "en",
                "tone": "neutral",
                "ask_amount_paise": rung.ask_amount_paise,
                "reasoning": rung.reasoning,
                "rejected_actions": [],
                "confidence": 1.0,
                "review_required": False,
            }
        )

    return propose


# The free tier words a spent daily quota as "requests per day limit" in the message and
# "...PerDay..." in the quota id.
_PER_DAY = re.compile(r"per ?day", re.IGNORECASE)


class QuotaBreaker(RuntimeError):
    """Raised for every call after repeated 429s, so a dead quota ends the run quickly."""


@contextlib.contextmanager
def paced_model_calls(
    *,
    min_interval_s: float = 6.0,
    max_retries: int = 3,
    base_backoff_s: float = 10.0,
    breaker_after: int = 8,
    spent_models: tuple[str, ...] = (),
) -> Iterator[dict[str, Any]]:
    """Pace, back off and count every request the Gemini client sends.

    Wraps `generate_content` rather than `llm.complete`, so the chain order and failover
    rules under test are unchanged and each attempt, failovers and retries included, is
    counted as a call. One difference from production: `llm.complete` fails over at once on
    a 429, while this wrapper first retries a per-minute 429 on the same model (ABLATION.md,
    Deviations).
    A per-day 429 is not retried, since waiting cannot cure it, and that model is skipped
    for the rest of the run: the free tier allows 20 requests a day per model, so a spent
    model would otherwise cost a rejected request for every remaining debtor. After
    `breaker_after` consecutive model calls end in a 429 (counted once per call, after its
    retries; any other outcome resets the count) every further call fails at once instead of backing
    off across the chain for each remaining debtor; the debtors it affects fall to
    `model_unavailable` and the run is saved as incomplete. `spent_models` carries the
    models an earlier pass of the same run found spent, so a retry pass does not re-ask them.
    """
    models = llm._get_client().models
    stats: dict[str, Any] = {
        "attempts": 0,
        "served_by": Counter(),
        "rate_limit_retries": 0,
        "breaker_tripped": False,
        "spent_models": list(spent_models),
        "failures": Counter(),
    }
    state = {"last_start": 0.0, "consecutive_429": 0}
    models_generate = models.generate_content

    def count_429() -> None:
        state["consecutive_429"] += 1
        # Flagged when reached, not when a later call is refused: if the limit lands on the
        # batch's last call there is no later call, and run_arm must still skip the retry.
        if state["consecutive_429"] >= breaker_after:
            stats["breaker_tripped"] = True

    def paced(*args: Any, **kwargs: Any) -> Any:
        if state["consecutive_429"] >= breaker_after:
            stats["breaker_tripped"] = True
            raise QuotaBreaker(f"{breaker_after} consecutive 429s; not calling the model again")
        model = kwargs.get("model", "unknown")
        if model in stats["spent_models"]:
            # Answered locally, so it is neither an attempt nor a new 429 for the breaker.
            raise errors.APIError(429, {"error": {"message": f"{model} spent for the day, skipped"}})
        for attempt in range(max_retries + 1):
            pause = min_interval_s - (time.monotonic() - state["last_start"])
            if pause > 0:
                time.sleep(pause)
            state["last_start"] = time.monotonic()
            stats["attempts"] += 1
            try:
                response = models_generate(*args, **kwargs)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                # llm.complete fails over on these too; they are failures, not 429s.
                stats["failures"][f"{model}:{type(exc).__name__}"] += 1
                state["consecutive_429"] = 0
                raise
            except errors.APIError as exc:
                stats["failures"][f"{model}:{getattr(exc, 'code', None)}"] += 1
                if getattr(exc, "code", None) != 429:
                    # Any other outcome is not evidence of a dead quota.
                    state["consecutive_429"] = 0
                    raise
                # One count per model call, after its retries: counting each retry let two
                # busy models trip the breaker before a healthy third was ever asked.
                if _PER_DAY.search(str(exc)):
                    count_429()
                    stats["spent_models"].append(model)
                    raise
                if attempt == max_retries:
                    count_429()
                    raise
                stats["rate_limit_retries"] += 1
                delay = base_backoff_s * 2**attempt
                logger.warning("429 from %s, backing off %.0fs", model, delay)
                time.sleep(delay)
                continue
            state["consecutive_429"] = 0
            # llm.complete fails over on an empty body, so only a non-empty one is an answer.
            if (getattr(response, "text", None) or "").strip():
                stats["served_by"][model] += 1
            else:
                stats["failures"][f"{model}:empty_response"] += 1
            return response
        raise AssertionError("unreachable: the loop returns or raises")  # pragma: no cover

    models.generate_content = paced
    try:
        yield stats
    finally:
        models.generate_content = models_generate


def _decision_row(decision: StrategistDecision) -> dict[str, Any]:
    # resolution_url embeds PUBLIC_BASE_URL from the local environment; nothing here scores it.
    row = decision.model_dump(mode="json")
    row.pop("resolution_url", None)
    return row


def save_record(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, default=str) + "\n", encoding="utf-8")


def run_arm(arm: str, seed: int, *, tag: str = "", checkpoint: Path | None = None) -> dict[str, Any]:
    """Run one arm at one seed and return the raw record to save.

    With `checkpoint`, a live run that needs a retry pass is saved there first, as
    incomplete, so an interrupt during the retry's backoff does not lose the paid answers.
    """
    with isolated_audit_log():
        _require_isolation()
        ledger = generate(seed=seed)
        calls: dict[str, Any] | None = None
        if arm == "calendar":
            rows = [asdict(d) for d in run_baseline_batch(ledger)]
        elif arm == "standin":
            rows = [_decision_row(d) for d in run_deterministic_agent_batch(ledger)]
        elif arm == "envelope":
            with llm.override_complete(calendar_proposer(ledger)):
                rows = [_decision_row(d) for d in run_strategist_batch(ledger)]
        elif arm == "live":
            with paced_model_calls() as stats:
                rows = [_decision_row(d) for d in run_strategist_batch(ledger)]
            calls = _calls_record(stats)
        else:
            raise ValueError(f"unknown arm {arm!r}; expected one of {ARMS}")
        events = _kept_events(audit.read_all())

    failed = _debtors_with(_NO_ANSWER_EVENT, events)
    record = {
        "seed": seed,
        "arm": arm,
        "tag": tag,
        "as_of": ledger["as_of"],
        "status": "incomplete" if failed else "complete",
        "fallback_debtors": failed,
        "parse_failed_debtors": _debtors_with(_PARSE_FAILED_EVENT, events),
        "retried_debtors": [],
        "model_calls": calls,
        "decisions": rows,
        "events": events,
    }
    if not failed or arm != "live":
        return record
    # A tripped breaker means the quota is gone; retrying now would only spend more requests.
    # `repair` can retry later, from a fresh process, once the quota resets.
    if calls is not None and calls["breaker_tripped"]:
        return record
    # The spent set is carried from the main pass, never read back from a saved record:
    # `repair` may run after the daily quota has reset.
    if checkpoint is not None:
        save_record(checkpoint, record)
    return retry_fallbacks(record, spent_models=tuple(calls["spent_models"]) if calls else ())


def _require_isolation() -> None:
    # A decision batch outside the isolated log would write decision.made rows to whatever
    # DATABASE_URL points at.
    if ISOLATION_MARKER not in str(audit.get_audit_dir()):
        raise RuntimeError("audit log is not isolated; refusing to run a decision batch")


def _calls_record(stats: dict[str, Any]) -> dict[str, Any]:
    return {**stats, "served_by": dict(stats["served_by"]), "failures": dict(stats["failures"])}


def _kept_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {k: v for k, v in e.items() if k != "ts"}
        for e in events
        if e["event"].startswith(("envelope.", "strategist.", "llm."))
    ]


def retry_fallbacks(
    record: dict[str, Any], *, passes: int = 2, spent_models: tuple[str, ...] = ()
) -> dict[str, Any]:
    """Ask the model again for debtors whose call failed, replacing their fallback rows.

    A debtor whose whole chain returned 503 or 429 holds a HUMAN_HANDOFF row at confidence
    0.0 that says nothing about the model. The retry is the same single call a production
    run would make once the outage clears, not a second opinion: only debtors with no model
    answer are retried, and a debtor that still fails stays a fallback row, which keeps the
    run incomplete. Every retry attempt is counted in `model_calls`.
    """
    ledger = generate(seed=record["seed"])
    invoices: dict[str, list[dict[str, Any]]] = {}
    for inv in ledger["invoices"]:
        invoices.setdefault(inv["debtor_id"], []).append(inv)
    debtors = {d["debtor_id"]: d for d in ledger["debtors"]}
    merchants = {m["merchant_id"]: m for m in ledger["merchants"]}
    still_failed = set(record["fallback_debtors"])
    retried: list[str] = list(record.get("retried_debtors", []))
    new_events: list[dict[str, Any]] = []

    with isolated_audit_log(), paced_model_calls(spent_models=spent_models) as stats:
        _require_isolation()
        for _ in range(passes):
            for debtor_id in sorted(still_failed):
                debtor = debtors[debtor_id]
                before = len(audit.read_all())
                decision = decide_for_debtor(
                    debtor,
                    invoices[debtor_id],
                    merchants[debtor["merchant_id"]],
                    as_of_date=ledger["as_of"],
                    history=NO_HISTORY,
                )
                fresh = audit.read_all()[before:]
                new_events += _kept_events(fresh)
                if any(e["event"] == _NO_ANSWER_EVENT for e in fresh):
                    continue
                record["decisions"] = [
                    _decision_row(decision) if d["debtor_id"] == debtor_id else d
                    for d in record["decisions"]
                ]
                still_failed.discard(debtor_id)
                retried.append(debtor_id)

    extra = _calls_record(stats)
    merged = record["model_calls"] or {
        "attempts": 0,
        "served_by": {},
        "failures": {},
        "rate_limit_retries": 0,
        "spent_models": [],
        "breaker_tripped": False,
    }
    # Records saved before these fields existed have neither.
    merged.setdefault("failures", {})
    merged.setdefault("spent_models", [])
    for key in ("served_by", "failures"):
        merged[key] = dict(Counter(merged[key]) + Counter(extra[key]))
    merged["attempts"] += extra["attempts"]
    merged["rate_limit_retries"] += extra["rate_limit_retries"]
    merged["spent_models"] = sorted(set(merged["spent_models"]) | set(extra["spent_models"]))
    merged["breaker_tripped"] = merged["breaker_tripped"] or extra["breaker_tripped"]
    record.update(
        model_calls=merged,
        events=record["events"] + new_events,
        fallback_debtors=sorted(still_failed),
        parse_failed_debtors=_debtors_with(_PARSE_FAILED_EVENT, record["events"] + new_events),
        retried_debtors=retried,
        status="incomplete" if still_failed else "complete",
    )
    return record


def run_path(seed: int, arm: str, tag: str = "", runs_dir: Path = RUNS_DIR) -> Path:
    return runs_dir / f"ablation_seed{seed}_{arm}{'_' + tag if tag else ''}.json"


# --- scoring -----------------------------------------------------------------------------


def load_runs(runs_dir: Path = RUNS_DIR) -> list[dict[str, Any]]:
    """Every saved ablation run, plus the earlier captured live run as a third seed-2026 sample."""
    runs = [json.loads(p.read_text(encoding="utf-8")) for p in sorted(runs_dir.glob("ablation_seed*_*.json"))]
    captured = runs_dir / CAPTURED_LIVE_PATH.name
    if captured.exists():
        payload = json.loads(captured.read_text(encoding="utf-8"))
        runs.append(
            {
                "seed": payload["seed"],
                "arm": "live",
                "tag": "captured",
                "as_of": payload["as_of"],
                "status": "complete",
                "fallback_debtors": [],
                "model_calls": None,
                "decisions": payload["agent_decisions"],
                "events": [],
            }
        )
    return runs


def _agreement(a: dict[str, Any], b: dict[str, Any], skip: set[str]) -> tuple[int, int, list[str]]:
    """(same, compared, ["DEB-x: A -> B", ...]) over debtors both arms decided, minus `skip`."""
    b_by_id = {d["debtor_id"]: d["strategy"] for d in b["decisions"]}
    same = compared = 0
    diffs: list[str] = []
    for d in a["decisions"]:
        other = b_by_id.get(d["debtor_id"])
        if other is None or d["debtor_id"] in skip:
            continue
        compared += 1
        if other == d["strategy"]:
            same += 1
        else:
            diffs.append(f"{d['debtor_id']}: {other} -> {d['strategy']}")
    return same, compared, diffs


def score_run(run: dict[str, Any], ledger: dict[str, Any], calendar_ids: set[str]) -> dict[str, Any]:
    """The per-run numbers. `calendar_ids` is the set of debtors the calendar sends a notice to."""
    labels, protected = label_ledger(ledger)
    sent = {d["debtor_id"] for d in run["decisions"] if d["strategy"] == "ESCALATE"}
    correct = labelled = 0
    by_archetype: dict[str, list[int]] = {}
    for d in run["decisions"]:
        label = labels.get(d["debtor_id"])
        # The opted-out debtor never reaches a model, so it says nothing about model value.
        if label is None or label[0] == "opt_out":
            continue
        hit = d["strategy"] in label[1]
        correct += hit
        labelled += 1
        tally = by_archetype.setdefault(label[0], [0, 0])
        tally[0] += hit
        tally[1] += 1

    return {
        "n": len(run["decisions"]),
        "sent": len(sent),
        "withheld": len(calendar_ids - sent),
        "protected_sent": len(sent & protected),
        "corrected": sum(d["reasoning"].startswith(CORRECTION_PREFIX) for d in run["decisions"]),
        "correct": correct,
        "labelled": labelled,
        "by_archetype": by_archetype,
        "distribution": dict(Counter(d["strategy"] for d in run["decisions"])),
    }


def judgment_tally(run: dict[str, Any], envelope_run: dict[str, Any], ledger: dict[str, Any]) -> tuple[int, int]:
    """(correct, total) over labelled debtors the envelope arm did not already get right.

    These are the debtors where the proposer's judgment, not the envelope's veto, decides the
    outcome, which makes this the number that isolates what a strategist adds.
    """
    labels, _ = label_ledger(ledger)
    envelope_by_id = {d["debtor_id"]: d["strategy"] for d in envelope_run["decisions"]}
    correct = total = 0
    for d in run["decisions"]:
        label = labels.get(d["debtor_id"])
        if label is None or label[0] == "opt_out" or envelope_by_id.get(d["debtor_id"]) in label[1]:
            continue
        total += 1
        correct += d["strategy"] in label[1]
    return correct, total


def credited_cases(run: dict[str, Any], ledger: dict[str, Any]) -> set[int]:
    """Adjudication-matrix case ids this run earns, by the harness's own four-condition gate."""
    if run["arm"] == "calendar":
        return set()  # the calendar never diverges from itself
    agent = [StrategistDecision.model_validate(d) for d in run["decisions"]]
    baseline = run_baseline_batch(ledger)
    rows = build_adjudication_matrix(agent, baseline, ledger)
    return {r["case_id"] for r in rows if not r["verdict"].startswith("N/A")}


def _pct(num: int, den: int) -> str:
    return f"{num}/{den} ({num / den:.0%})" if den else "n/a"


def build_report(runs: list[dict[str, Any]]) -> str:
    """Markdown tables for ABLATION.md. Reads saved runs only; makes no model call."""
    with isolated_audit_log():
        return _build_report(runs)


def _build_report(runs: list[dict[str, Any]]) -> str:
    by_key = {(r["seed"], r["arm"], r["tag"]): r for r in runs}
    seeds = sorted({r["seed"] for r in runs})
    out: list[str] = []

    per_run: dict[tuple[int, str, str], dict[str, Any]] = {}
    credits: dict[tuple[int, str, str], set[int]] = {}
    for key, run in sorted(by_key.items()):
        ledger = generate(seed=run["seed"])
        baseline = run_baseline_batch(ledger)
        calendar_ids = {d.debtor_id for d in baseline if d.strategy == Strategy.ESCALATE}
        per_run[key] = score_run(run, ledger, calendar_ids)
        credits[key] = credited_cases(run, ledger)

    out += [
        "### Per run",
        "",
        "| Seed | Arm | Status | Notices sent | Withheld vs calendar | Sent to protected | "
        "Matrix credited | Corrected | Archetype accuracy |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for key, run in sorted(by_key.items(), key=lambda kv: (kv[0][0], ARMS.index(kv[0][1]), kv[0][2])):
        s = per_run[key]
        name = run["arm"] + (f" ({run['tag']})" if run["tag"] else "")
        if run["status"] != "complete":
            done = s["n"] - len(run["fallback_debtors"])
            out.append(f"| {run['seed']} | {name} | incomplete, {done}/{s['n']} decisions real | excluded | | | | | |")
            continue
        credit = sorted(credits[key])
        guaranteed = sorted(credits.get((run["seed"], "envelope", ""), set()) & set(credit))
        out.append(
            f"| {run['seed']} | {name} | complete | {s['sent']} | {s['withheld']} | {s['protected_sent']} | "
            f"{len(credit)}/8 ({len(guaranteed)} envelope-guaranteed) | {s['corrected']}/{s['n']} | "
            f"{_pct(s['correct'], s['labelled'])} |"
        )

    # Pool only seeds where every arm's first run is complete, so each pooled row counts the
    # same books: dropping one arm's incomplete seed alone would compare totals over
    # different ledgers side by side.
    arms_present = {r["arm"] for r in runs}
    pooled_seeds = [
        s for s in seeds
        if all(by_key.get((s, a, ""), {}).get("status") == "complete" for a in arms_present)
    ]
    pooled_label = ", ".join(map(str, pooled_seeds)) or "none"
    out += ["", f"### Pooled over seeds {pooled_label} (first runs; a seed is pooled only when every arm is complete there)", "",
            "| Arm | Debtor decisions | Notices sent | Sent to protected | Corrected | Archetype accuracy | Accuracy, judgment cases only |",
            "|---|---|---|---|---|---|---|"]
    for arm in ARMS:
        runs_for = [per_run[(s, arm, "")] for s in pooled_seeds if (s, arm, "") in by_key]
        if not runs_for:
            continue
        n = sum(r["n"] for r in runs_for)
        corrected = sum(r["corrected"] for r in runs_for)
        correct = sum(r["correct"] for r in runs_for)
        labelled = sum(r["labelled"] for r in runs_for)
        j_correct = j_total = 0
        for seed in pooled_seeds:
            run, env = by_key.get((seed, arm, "")), by_key.get((seed, "envelope", ""))
            if run and env:
                c, t = judgment_tally(run, env, generate(seed=seed))
                j_correct, j_total = j_correct + c, j_total + t
        out.append(
            f"| {arm} | {n} | {sum(r['sent'] for r in runs_for)} | {sum(r['protected_sent'] for r in runs_for)} | "
            f"{corrected}/{n} | {_pct(correct, labelled)} | {_pct(j_correct, j_total)} |"
        )

    out += ["", "### Live against stand-in, per debtor", "",
            "| Seed | Live run | Agreement (model-reachable debtors) | Disagreements (stand-in -> live) |", "|---|---|---|---|"]
    for seed in seeds:
        standin = by_key.get((seed, "standin", ""))
        ledger = generate(seed=seed)
        opted = {d["debtor_id"] for d in ledger["debtors"] if d["opted_out"]}
        for (s, arm, tag), run in sorted(by_key.items()):
            if s != seed or arm != "live" or standin is None or run["status"] != "complete":
                continue
            same, compared, diffs = _agreement(run, standin, opted)
            out.append(f"| {seed} | live{' (' + tag + ')' if tag else ''} | {_pct(same, compared)} | {'; '.join(diffs) or 'none'} |")

    live_2026 = [(tag, r) for (s, arm, tag), r in sorted(by_key.items()) if s == 2026 and arm == "live" and r["status"] == "complete"]
    if len(live_2026) > 1:
        ledger = generate(seed=2026)
        opted = {d["debtor_id"] for d in ledger["debtors"] if d["opted_out"]}
        out += ["", "### Run-to-run variance, live at seed 2026", "",
                "| Pair | Same strategy | Flips |", "|---|---|---|"]
        for i, (tag_a, a) in enumerate(live_2026):
            for tag_b, b in live_2026[i + 1:]:
                same, compared, diffs = _agreement(b, a, opted)
                out.append(f"| {tag_a or 'first'} vs {tag_b or 'first'} | {_pct(same, compared)} | {'; '.join(diffs) or 'none'} |")

    out += ["", f"### Strategy distribution (pooled, seeds {pooled_label})", "",
            "| Strategy | " + " | ".join(ARMS) + " |", "|---|" + "---|" * len(ARMS)]
    pooled = {
        arm: Counter() for arm in ARMS
    }
    for s, arm, tag in by_key:
        if tag == "" and s in pooled_seeds:
            pooled[arm].update(per_run[(s, arm, tag)]["distribution"])
    for strategy in Strategy:
        row = [str(pooled[arm].get(strategy.value, 0)) for arm in ARMS]
        if any(v != "0" for v in row):
            out.append(f"| {strategy.value} | " + " | ".join(row) + " |")

    out += ["", f"### Archetype accuracy by archetype (pooled, seeds {pooled_label})", "",
            "| Archetype | " + " | ".join(ARMS) + " |", "|---|" + "---|" * len(ARMS)]
    archetypes = sorted({a for k, s in per_run.items() for a in s["by_archetype"]})
    for archetype in archetypes:
        cells = []
        for arm in ARMS:
            tally = [0, 0]
            for s, a, tag in by_key:
                if a == arm and tag == "" and s in pooled_seeds:
                    got = per_run[(s, a, tag)]["by_archetype"].get(archetype, [0, 0])
                    tally = [tally[0] + got[0], tally[1] + got[1]]
            cells.append(_pct(*tally))
        out.append(f"| {archetype} | " + " | ".join(cells) + " |")

    out += ["", "### Live runs: calls and serving model", "",
            "| Seed | Run | Calls used | Served by | Failed attempts | Spent models | Retried debtors | Unparsed answers |",
            "|---|---|---|---|---|---|---|---|"]
    for (s, arm, tag), run in sorted(by_key.items()):
        if arm != "live":
            continue
        mc = run["model_calls"]
        if mc is None:
            out.append(f"| {s} | live ({tag}) | not recorded | not recorded | | | | |")
            continue
        served = ", ".join(f"{m} x{n}" for m, n in sorted(mc["served_by"].items())) or "none"
        failed = ", ".join(f"{m} x{n}" for m, n in sorted(mc.get("failures", {}).items())) or "none"
        spent = ", ".join(mc.get("spent_models", [])) or "none"
        retried = ", ".join(run.get("retried_debtors", [])) or "none"
        unparsed = ", ".join(run.get("parse_failed_debtors", [])) or "none"
        out.append(f"| {s} | live{' (' + tag + ')' if tag else ''} | {mc['attempts']} | {served} | {failed} | {spent} | {retried} | {unparsed} |")
    return "\n".join(out) + "\n"


# --- CLI ---------------------------------------------------------------------------------


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run arms at one seed and save the raw outputs")
    run.add_argument("--seed", type=int, required=True)
    run.add_argument("--arms", nargs="+", choices=ARMS, required=True)
    run.add_argument("--tag", default="", help="suffix for the file name, e.g. repeat")
    run.add_argument("--force", action="store_true", help="overwrite an existing live run")
    repair = sub.add_parser("repair", help="retry the debtors a saved live run got no model answer for")
    repair.add_argument("--seed", type=int, required=True)
    repair.add_argument("--tag", default="")
    report = sub.add_parser("report", help="print the markdown tables from the saved runs")
    report.add_argument("--runs-dir", type=Path, default=RUNS_DIR)
    args = parser.parse_args()

    if args.command == "report":
        print(build_report(load_runs(args.runs_dir)))
        return

    if args.command == "repair":
        path = run_path(args.seed, "live", args.tag)
        record = retry_fallbacks(json.loads(path.read_text(encoding="utf-8")))
        save_record(path, record)
        print(
            f"{path.name}: {record['status']}, retried {record['retried_debtors']}, "
            f"still failing {record['fallback_debtors']}"
        )
        return

    for arm in args.arms:
        path = run_path(args.seed, arm, args.tag)
        if arm == "live" and path.exists() and not args.force:
            raise SystemExit(f"{path} exists; a live run costs real calls, pass --force to overwrite")
        record = run_arm(arm, args.seed, tag=args.tag, checkpoint=path)
        save_record(path, record)
        calls = record["model_calls"]
        print(
            f"{path.name}: {record['status']}, {len(record['decisions'])} decisions"
            + (f", {calls['attempts']} calls, served by {calls['served_by']}" if calls else "")
            + (f", fallback rows: {record['fallback_debtors']}" if record["fallback_debtors"] else "")
        )


if __name__ == "__main__":
    main()

