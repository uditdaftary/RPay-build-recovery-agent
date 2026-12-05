"""The ablation's scoring and its failure handling must not be able to flatter a run.

Offline and hermetic: no model call is made. The live arm is exercised through a patched
`llm.complete` and a fake client, because the risks worth testing are the ones that read
like a result: a dead quota completing as a column of HUMAN_HANDOFF rows, and a rate limit
that is retried without being counted.
"""

from __future__ import annotations

import contextlib
import json
from collections import Counter
from types import SimpleNamespace

import httpx
import pytest
from google.genai import errors

import run_ablation as ra
from app import llm
from app.baseline import run_baseline_batch
from app.envelope import Strategy
from app.ledger import generate
from run_experiment import _deterministic_mock_llm, _extract_json_section


def _captured_run() -> dict:
    return next(r for r in ra.load_runs() if r["tag"] == "captured")


def test_correction_rule_reproduces_the_captured_run():
    """7 of 20 corrected and 18 of 19 notices withheld are the figures this experiment builds on."""
    run = _captured_run()
    ledger = generate(seed=run["seed"])
    calendar_ids = {d.debtor_id for d in run_baseline_batch(ledger) if d.strategy == Strategy.ESCALATE}
    scored = ra.score_run(run, ledger, calendar_ids)
    assert (scored["n"], scored["corrected"]) == (20, 7)
    assert (scored["sent"], scored["withheld"], len(calendar_ids)) == (1, 18, 19)


def test_labels_follow_the_precedence_and_skip_the_opted_out_debtor_in_scoring():
    ledger = generate(seed=42)
    labels, protected = ra.label_ledger(ledger)
    assert labels["DEB-008"][0] == "opt_out"
    assert "DEB-008" in protected
    disputed = {i["debtor_id"] for i in ledger["invoices"] if i["state"] == "DISPUTED"}
    opted_out = {d["debtor_id"] for d in ledger["debtors"] if d["opted_out"]}
    assert all(labels[d][0] == "dispute" for d in disputed - opted_out)

    run = ra.run_arm("standin", 42)
    scored = ra.score_run(run, ledger, set())
    model_reachable = [d for d, (name, _) in labels.items() if name != "opt_out"]
    assert scored["labelled"] == len(model_reachable)


def test_envelope_arm_needs_no_model_and_never_escalates_what_the_envelope_forbids(monkeypatch):
    # llm.complete answers from the override first; reaching the client means a real call.
    monkeypatch.setattr(llm, "_get_client", lambda: pytest.fail("envelope arm called a model"))
    run = ra.run_arm("envelope", 42)
    ledger = generate(seed=42)
    labels, _ = ra.label_ledger(ledger)

    assert run["status"] == "complete"
    assert all("ts" not in e for e in run["events"])
    by_id = {d["debtor_id"]: d["strategy"] for d in run["decisions"]}
    assert by_id["DEB-008"] == "WAIT"
    # A vetoed calendar notice falls to a human, never through.
    for debtor_id, (archetype, _) in labels.items():
        if archetype in ("dispute", "trader"):
            assert by_id[debtor_id] != "ESCALATE", debtor_id
    assert any(e["event"] == "envelope.violation_intercepted" for e in run["events"])


def test_a_dead_quota_is_marked_incomplete_and_excluded_from_the_report(monkeypatch, unpaced):
    def quota_gone(*_args, **_kwargs):
        raise RuntimeError("429 RESOURCE_EXHAUSTED PerDay")

    monkeypatch.setattr(llm, "complete", quota_gone)
    run = ra.run_arm("live", 42)

    assert run["status"] == "incomplete"
    # Every debtor but the opted-out one fell back to a human, at confidence 0.0.
    assert len(run["fallback_debtors"]) == 19
    assert "DEB-008" not in run["fallback_debtors"]
    assert all(d["confidence"] == 0.0 for d in run["decisions"] if d["debtor_id"] != "DEB-008")

    report = ra.build_report([run])
    assert "incomplete, 1/20 decisions real" in report
    assert "| 42 | live | complete" not in report


def test_agreement_counts_flips_and_skips_the_opted_out_debtor():
    def run_of(**strategies: str) -> dict:
        return {"decisions": [{"debtor_id": k.replace("_", "-"), "strategy": v} for k, v in strategies.items()]}

    live = run_of(DEB_001="WAIT", DEB_002="RECONCILE", DEB_008="WAIT")
    standin = run_of(DEB_001="WAIT", DEB_002="REQUEST_PAYMENT", DEB_008="WAIT")
    assert ra._agreement(live, standin, skip={"DEB-008"}) == (1, 2, ["DEB-002: REQUEST_PAYMENT -> RECONCILE"])


class _FakeModels:
    """Stands in for the SDK's `models`: raises each queued error, then answers."""

    def __init__(self, failures: list[Exception]) -> None:
        self.failures = failures
        self.calls = 0

    def generate_content(self, **_kwargs: object) -> SimpleNamespace:
        self.calls += 1
        if self.failures:
            raise self.failures.pop(0)
        return SimpleNamespace(text="ok")


def _api_429(message: str = "rate") -> errors.APIError:
    return errors.APIError(429, {"error": {"message": message, "status": "RESOURCE_EXHAUSTED"}})


def test_rate_limits_back_off_and_every_attempt_is_counted(monkeypatch):
    fake = _FakeModels([_api_429(), _api_429()])
    monkeypatch.setattr(llm, "_get_client", lambda: SimpleNamespace(models=fake))
    sleeps: list[float] = []
    monkeypatch.setattr(ra.time, "sleep", sleeps.append)

    with ra.paced_model_calls(min_interval_s=0, base_backoff_s=1) as stats:
        assert fake.generate_content(model="m1").text == "ok"

    assert (stats["attempts"], stats["rate_limit_retries"]) == (3, 2)
    assert stats["served_by"] == {"m1": 1}
    assert [s for s in sleeps if s >= 1] == [1.0, 2.0]  # exponential, per attempt


def test_a_per_day_quota_is_not_retried_and_repeated_429s_trip_the_breaker(monkeypatch):
    fake = _FakeModels([_api_429("GenerateRequestsPerDayPerProjectPerModel") for _ in range(10)])
    monkeypatch.setattr(llm, "_get_client", lambda: SimpleNamespace(models=fake))
    monkeypatch.setattr(ra.time, "sleep", lambda _s: None)

    with ra.paced_model_calls(min_interval_s=0, breaker_after=3) as stats:
        for model in ("m1", "m2", "m3"):
            with pytest.raises(errors.APIError):
                fake.generate_content(model=model)
        assert fake.calls == 3  # one attempt each: no backoff on a per-day limit
        with pytest.raises(ra.QuotaBreaker):
            fake.generate_content(model="m4")
        assert fake.calls == 3  # the breaker answers without calling the model
    assert stats["breaker_tripped"] is True


def test_a_model_with_its_daily_quota_spent_is_skipped_not_re_asked(monkeypatch):
    spent = errors.APIError(
        429, {"error": {"message": "Generate content requests per day limit exceeded on Free Tier"}}
    )
    fake = _FakeModels([spent])
    monkeypatch.setattr(llm, "_get_client", lambda: SimpleNamespace(models=fake))
    monkeypatch.setattr(ra.time, "sleep", lambda _s: None)

    with ra.paced_model_calls(min_interval_s=0) as stats:
        for _ in range(3):
            with pytest.raises(errors.APIError):
                fake.generate_content(model="m1")
        assert fake.generate_content(model="m2").text == "ok"

    assert fake.calls == 2  # m1 once, then m2; the two later m1 calls never left the machine
    assert stats["attempts"] == 2
    assert stats["spent_models"] == ["m1"]


def _flaky_model(failing_debtor: str, failures: int):
    """The strategist's `complete`: the offline stand-in, except one debtor's call fails."""
    left = {"n": failures}

    def complete(prompt: str, **kwargs: object) -> llm.Completion:
        debtor_id = _extract_json_section(prompt, "DEBTOR PROFILE:")["debtor_id"]
        if debtor_id == failing_debtor and left["n"] > 0:
            left["n"] -= 1
            raise RuntimeError("503 UNAVAILABLE")
        return llm.Completion(_deterministic_mock_llm(prompt, **kwargs), live=True)

    return complete


@pytest.fixture
def unpaced(monkeypatch):
    @contextlib.contextmanager
    def no_pacing(**_kwargs: object):
        yield {
            "attempts": 0,
            "served_by": Counter(),
            "rate_limit_retries": 0,
            "breaker_tripped": False,
            "spent_models": [],
            "failures": Counter(),
        }

    monkeypatch.setattr(ra, "paced_model_calls", no_pacing)


def test_a_failed_call_is_retried_and_only_that_debtors_row_changes(monkeypatch, unpaced):
    monkeypatch.setattr(llm, "complete", _flaky_model("DEB-003", failures=1))
    run = ra.run_arm("live", 42)

    assert run["status"] == "complete"
    assert (run["fallback_debtors"], run["retried_debtors"]) == ([], ["DEB-003"])
    row = next(d for d in run["decisions"] if d["debtor_id"] == "DEB-003")
    assert row["confidence"] > 0.0  # a real answer, not the HUMAN_HANDOFF fallback
    assert sum(1 for d in run["decisions"] if d["debtor_id"] == "DEB-003") == 1


class _ChainModels:
    """A two-model chain behind the real wrapper: `spent` has no daily quota left, `up` answers
    with the offline stand-in except for the `failing` debtor's first `failures` calls."""

    def __init__(self, failing: str, failures: int) -> None:
        self.failing, self.left = failing, failures
        self.calls: Counter[str] = Counter()

    def generate_content(self, *, model: str, contents: str, config: object) -> SimpleNamespace:
        self.calls[model] += 1
        if model == "spent":
            raise errors.APIError(429, {"error": {"message": "requests per day limit exceeded"}})
        if _extract_json_section(contents, "DEBTOR PROFILE:")["debtor_id"] == self.failing and self.left:
            self.left -= 1
            raise errors.APIError(503, {"error": {"message": "UNAVAILABLE"}})
        return SimpleNamespace(text=_deterministic_mock_llm(contents))


def test_the_retry_pass_keeps_skipping_a_model_the_main_pass_found_spent(monkeypatch):
    fake = _ChainModels("DEB-003", failures=1)
    monkeypatch.setattr(llm, "_get_client", lambda: SimpleNamespace(models=fake))
    monkeypatch.setattr(llm, "model_chain", lambda: ["spent", "up"])
    monkeypatch.setattr(ra.time, "sleep", lambda _s: None)

    run = ra.run_arm("live", 42)

    assert (run["status"], run["retried_debtors"]) == ("complete", ["DEB-003"])
    assert fake.calls["spent"] == 1  # once in the main pass, never again in the retry
    assert run["model_calls"]["attempts"] == sum(fake.calls.values())


def test_a_debtor_the_retry_cannot_answer_keeps_the_run_incomplete(monkeypatch, unpaced):
    monkeypatch.setattr(llm, "complete", _flaky_model("DEB-003", failures=99))
    run = ra.run_arm("live", 42)

    assert (run["status"], run["fallback_debtors"], run["retried_debtors"]) == ("incomplete", ["DEB-003"], [])
    row = next(d for d in run["decisions"] if d["debtor_id"] == "DEB-003")
    assert row["confidence"] == 0.0


def test_a_tripped_breaker_ends_the_run_without_a_retry_pass(monkeypatch):
    fake = _FakeModels([_api_429() for _ in range(100)])
    monkeypatch.setattr(llm, "_get_client", lambda: SimpleNamespace(models=fake))
    monkeypatch.setattr(llm, "model_chain", lambda: ["busy"])
    monkeypatch.setattr(ra.time, "sleep", lambda _s: None)

    run = ra.run_arm("live", 42)

    assert run["status"] == "incomplete" and run["model_calls"]["breaker_tripped"]
    # 8 debtors' calls each end in a 429 after 4 attempts; then nothing more, no retry pass.
    assert fake.calls == 8 * 4


class _BusyThenHealthy:
    """`busy1` and `busy2` always answer with a per-minute 429; `up` answers with the stand-in."""

    def __init__(self) -> None:
        self.calls: Counter[str] = Counter()

    def generate_content(self, *, model: str, contents: str, config: object) -> SimpleNamespace:
        self.calls[model] += 1
        if model != "up":
            raise _api_429()
        return SimpleNamespace(text=_deterministic_mock_llm(contents))


def test_busy_models_fail_over_to_a_healthy_one_without_tripping_the_breaker(monkeypatch):
    fake = _BusyThenHealthy()
    monkeypatch.setattr(llm, "_get_client", lambda: SimpleNamespace(models=fake))
    monkeypatch.setattr(llm, "model_chain", lambda: ["busy1", "busy2", "up"])
    monkeypatch.setattr(ra.time, "sleep", lambda _s: None)

    run = ra.run_arm("live", 42)

    assert run["status"] == "complete" and not run["model_calls"]["breaker_tripped"]
    assert run["model_calls"]["served_by"] == {"up": 19}


def test_the_report_from_the_saved_runs_reproduces_the_published_figures():
    """ABLATION.md quotes these rows. A scorer change or an edited run must fail here first."""
    report = ra.build_report(ra.load_runs())
    for row in (
        "| live | 79 | 10 | 1 | 29/79 | 45/56 (80%) | 33/43 (77%) |",
        "| standin | 79 | 0 | 0 | 0/79 | 56/56 (100%) | 43/43 (100%) |",
        "| envelope | 79 | 44 | 21 | 42/79 | 13/56 (23%) | 0/43 (0%) |",
        "| calendar | 79 | 78 | 53 | 0/79 | 0/56 (0%) | 0/43 (0%) |",
        # credited_cases and the envelope-guaranteed split, per seed
        "| 42 | live | complete | 4 | 16 | 0 | 6/8 (2 envelope-guaranteed) |",
        "| 42 | standin | complete | 0 | 20 | 0 | 8/8 (2 envelope-guaranteed) |",
        "| 2026 | live (captured) | complete | 1 | 18 | 0 | 3/8 (1 envelope-guaranteed) |",
    ):
        assert row in report, row


def test_an_unparseable_answer_is_scored_as_the_models_and_never_re_asked(monkeypatch, unpaced):
    asked: Counter[str] = Counter()

    def complete(prompt: str, **kwargs: object) -> llm.Completion:
        debtor_id = _extract_json_section(prompt, "DEBTOR PROFILE:")["debtor_id"]
        asked[debtor_id] += 1
        if debtor_id == "DEB-003":
            return llm.Completion('{"strategy": "NOT_A_STRATEGY"}', live=True)
        return llm.Completion(_deterministic_mock_llm(prompt, **kwargs), live=True)

    monkeypatch.setattr(llm, "complete", complete)
    run = ra.run_arm("live", 42)

    assert (run["status"], run["retried_debtors"], ra._debtors_with(ra._PARSE_FAILED_EVENT, run["events"])) == (
        "complete", [], ["DEB-003"]
    )
    assert asked["DEB-003"] == 1
    row = next(d for d in run["decisions"] if d["debtor_id"] == "DEB-003")
    assert row["strategy"] == "HUMAN_HANDOFF"


def test_an_incomplete_live_seed_drops_that_seed_from_every_pooled_row():
    runs = ra.load_runs()
    for run in runs:
        if (run["seed"], run["arm"], run["tag"]) == (1729, "live", ""):
            run["status"], run["fallback_debtors"] = "incomplete", ["DEB-001"]
    report = ra.build_report(runs)

    assert "### Pooled over seeds 7, 42, 2026 " in report
    # Seeds 2026, 7 and 42 only, for every arm: 60 decisions, 59 calendar notices.
    assert "| calendar | 60 | 59 |" in report
    assert "| live | 60 | 6 |" in report


def test_an_empty_body_is_a_failure_and_a_timeout_is_recorded_and_resets_the_streak(monkeypatch):
    class _Models:
        def __init__(self) -> None:
            self.queue: list[object] = [
                _api_429(), _api_429(), _api_429(), _api_429(),  # one call ending in 429
                httpx.ReadTimeout("slow"),
                _api_429(), _api_429(), _api_429(), _api_429(),  # another, after the reset
                SimpleNamespace(text=""),
            ]

        def generate_content(self, **_kwargs: object) -> object:
            item = self.queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

    fake = _Models()
    monkeypatch.setattr(llm, "_get_client", lambda: SimpleNamespace(models=fake))
    monkeypatch.setattr(ra.time, "sleep", lambda _s: None)

    with ra.paced_model_calls(min_interval_s=0, breaker_after=2) as stats:
        with pytest.raises(errors.APIError):
            fake.generate_content(model="m1")
        with pytest.raises(httpx.ReadTimeout):
            fake.generate_content(model="m1")
        with pytest.raises(errors.APIError):
            fake.generate_content(model="m1")
        fake.generate_content(model="m1")  # the timeout reset the streak, so no breaker here

    assert stats["served_by"] == {}
    assert stats["failures"] == {"m1:429": 8, "m1:ReadTimeout": 1, "m1:empty_response": 1}


def test_the_breaker_is_flagged_when_its_limit_is_reached_not_on_a_later_call(monkeypatch):
    fake = _FakeModels([_api_429("GenerateRequestsPerDayPerProjectPerModel")])
    monkeypatch.setattr(llm, "_get_client", lambda: SimpleNamespace(models=fake))

    with ra.paced_model_calls(min_interval_s=0, breaker_after=1) as stats, pytest.raises(errors.APIError):
        fake.generate_content(model="m1")

    assert stats["breaker_tripped"] is True  # so run_arm skips the retry pass


def test_a_live_run_is_saved_before_its_retry_pass(monkeypatch, unpaced, tmp_path):
    monkeypatch.setattr(llm, "complete", _flaky_model("DEB-003", failures=1))

    def interrupted(*_args: object, **_kwargs: object) -> dict:
        raise KeyboardInterrupt

    monkeypatch.setattr(ra, "retry_fallbacks", interrupted)
    checkpoint = tmp_path / "ablation_seed42_live.json"
    with pytest.raises(KeyboardInterrupt):
        ra.run_arm("live", 42, checkpoint=checkpoint)

    saved = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert (saved["status"], saved["fallback_debtors"], len(saved["decisions"])) == ("incomplete", ["DEB-003"], 20)


def test_offline_runs_alone_still_pool_when_the_captured_live_run_is_loaded():
    runs = [r for r in ra.load_runs() if r["arm"] != "live" or r["tag"] == "captured"]
    report = ra.build_report(runs)

    assert "### Pooled over seeds 7, 42, 1729, 2026 " in report
    assert "| calendar | 79 | 78 | 53 |" in report
