"""The captured live run must load back as the run that was captured.

`app/replay.py` exists so the demo shows one fixed live-LLM run rather than re-asking the
model, and a replay that silently returned different numbers than the file — or served a
capture computed for another date — would be worse than no replay at all.

Reads only. Nothing here writes to the audit log.
"""

from app import replay
from app.baseline import BaselineDecision
from app.envelope import Strategy
from app.strategist import StrategistDecision

CAPTURED_SEED = 2026
CAPTURED_AS_OF = "2026-08-26"


def test_captured_run_loads_with_the_distribution_in_the_file():
    run = replay.load(CAPTURED_SEED, CAPTURED_AS_OF)
    assert run is not None, f"no capture at {replay.replay_path(CAPTURED_SEED)}"
    assert run.is_live_llm is True
    assert run.seed == CAPTURED_SEED
    assert run.as_of == CAPTURED_AS_OF

    # The two numbers the demo says out loud: the agent escalates once, the calendar
    # baseline escalates nineteen times.
    assert run.comparative_metrics["agent_distribution"]["ESCALATE"] == 1
    assert run.comparative_metrics["baseline_distribution"]["ESCALATE"] == 19
    assert run.portfolio.total_book_value_paise == 7704660000

    # Reconstructed as real objects, not dicts: the results page reads `.strategy` as an
    # enum and formats `.portfolio` through its properties.
    assert all(isinstance(d, StrategistDecision) for d in run.agent_decisions)
    assert all(isinstance(d, BaselineDecision) for d in run.baseline_decisions)
    assert all(isinstance(d.strategy, Strategy) for d in run.baseline_decisions)

    escalated = [d for d in run.agent_decisions if d.strategy is Strategy.ESCALATE]
    assert len(escalated) == 1
    assert escalated[0].debtor_name == "Deccan Agro Processors"


def test_a_capture_for_another_date_is_refused():
    """Days overdue and statutory interest are computed against `as_of`.

    Serving this run under a different date would report ageing that belongs to another
    clock, so the loader declines and the caller runs the experiment for real.
    """
    assert replay.load(CAPTURED_SEED, "2026-01-01") is None


def test_a_seed_with_no_capture_falls_through():
    assert replay.load(999999) is None


def test_a_capture_made_before_sentence_case_verdicts_reads_in_sentence_case():
    run = replay.load(CAPTURED_SEED, CAPTURED_AS_OF)
    verdicts = [row["verdict"] for row in run.adjudication_matrix]
    assert verdicts and not any(v.startswith("Agent Win") for v in verdicts)
    assert any(v.startswith("Agent wins (") for v in verdicts)
    # Only the capitalisation is read through; the reason after it is the capture's own.
    assert replay._current_wording({"verdict": "Agent Win (because)"})["verdict"] == "Agent wins (because)"
    assert replay._current_wording({"verdict": "Agent defers to human review"})["verdict"] == "Agent defers to human review"
