"""The guided demo: the scenario module, the /demo page and the decision endpoint.

The demo is a showcase of the real engine, so these tests check that what it shows is the
engine's own output (not text in a template), that it labels live and offline decisions
without blending them, and that a visitor's run touches no shared state.
"""

from __future__ import annotations

import json
import re
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
from google.genai import errors

from app import audit, config, demo, llm, store
from app.envelope import ActionClass, Channel, Language, Strategy, Tone
from app.ledger import BehaviourParams
from app.operator import _REVIEW_QUEUE
from app.server import DEMO_DONE_COOKIE, app, plain_enums, sentence_case
from app.strategist import (
    MODEL_OUTPUT_UNPARSEABLE,
    MODEL_UNAVAILABLE,
    StrategistDecision,
)
from run_experiment import _deterministic_mock_llm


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


# ----------------------------------------------------------------------- the page

OPERATOR_KEY = "demo-test-operator-key"
ENUM_TOKEN = re.compile(r"\b[A-Z]+_[A-Z_]+\b")


@pytest.fixture(autouse=True)
def _live_budget_state(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPERATOR_API_KEY", OPERATOR_KEY)
    monkeypatch.setenv("LIVE_LLM_ALLOW_EPHEMERAL_BUDGET", "1")
    monkeypatch.setattr(config, "LLM_MODEL", "gemini-3.6-flash")
    monkeypatch.setattr(config, "LLM_FALLBACK_MODELS", [])
    store.reset_live_spend_for_tests()
    yield
    store.reset_live_spend_for_tests()


class FakeModels:
    """Answers with the stand-in's JSON plus billable usage, or fails every call."""

    def __init__(self, fail_with: Exception | None = None) -> None:
        self.calls = 0
        self.fail_with = fail_with

    def generate_content(self, *, model: str, contents: str, config: object) -> SimpleNamespace:
        self.calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        return SimpleNamespace(
            text=_deterministic_mock_llm(contents),
            usage_metadata=SimpleNamespace(prompt_token_count=2000, total_token_count=2500),
        )


def _install(monkeypatch: pytest.MonkeyPatch, fake: FakeModels) -> FakeModels:
    monkeypatch.setattr(config, "GOOGLE_API_KEY", "fake-key-for-tests")
    monkeypatch.setattr(llm, "_get_client", lambda: SimpleNamespace(models=fake))
    return fake


def _page_text(html: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    return soup.get_text(" ", strip=True)


def test_the_demo_page_shows_six_steps_of_real_engine_output():
    response = TestClient(app).get("/demo")
    assert response.status_code == 200
    soup = BeautifulSoup(response.text, "html.parser")
    assert soup.find("h1").get_text(strip=True) == "Guided demo"
    assert [s["data-step"] for s in soup.find_all(class_="demo-step")] == list("123456")

    case = demo.load_case()
    text = _page_text(response.text)
    # Step 1: the debtor, the supplier and every open invoice.
    assert case.debtor["name"] in text and case.merchant["name"] in text
    for invoice in case.invoices:
        assert invoice["invoice_id"] in text
    # Step 2: each lock is the envelope's own reason, not a sentence written in the template.
    for lever in demo.envelope_view(case)["levers"]:
        if lever.locked:
            assert sentence_case(plain_enums(lever.reason)) in text
    # Steps 3 and 5: the message and the log row the offline run produced.
    run = demo.run(case, demo.standin_scope)
    assert run.message.subject in text
    assert plain_enums(run.decision.reasoning) in text
    # Step 6: all twenty debtors, with the calendar's single track.
    assert len(soup.find(id="step-6").find("tbody").find_all("tr")) == 20


def test_the_first_paint_is_labelled_offline_and_costs_nothing(monkeypatch):
    fake = _install(monkeypatch, FakeModels())
    soup = BeautifulSoup(TestClient(app).get("/demo").text, "html.parser")
    for slot in ("decision", "message", "log"):
        panel = soup.find(id=f"slot-{slot}")
        assert panel.find(attrs={"data-kind": "offline"}), slot
        assert "Live Gemini" not in panel.get_text()
    # Rendering the page never asks the model, even when live is available: a crawler or a
    # page load must not spend the day's budget.
    assert fake.calls == 0
    assert soup.find(id="demo")["data-live-available"] == "true"


def test_step_six_names_its_own_offline_label_even_when_live_is_available(monkeypatch):
    # The calendar table is always the stand-in at the published seed, so its plate is fixed and
    # a live answer in step 2 can never relabel it.
    _install(monkeypatch, FakeModels())
    soup = BeautifulSoup(TestClient(app).get("/demo").text, "html.parser")
    label = soup.find(id="step-6").find(class_="provenance")
    assert label["data-kind"] == "offline"
    assert "Offline stand-in, seed 42" in label.get_text(" ", strip=True)
    assert "Live Gemini" not in soup.find(id="step-6").get_text()


def test_the_page_says_live_is_off_when_it_is_off():
    soup = BeautifulSoup(TestClient(app).get("/demo").text, "html.parser")
    assert soup.find(id="demo")["data-live-available"] == "false"
    assert "Live Gemini is off for this visit" in soup.find(id="decision-intro").get_text()


def test_the_page_never_shows_hidden_behaviour_or_raw_enums_or_dashes():
    html = TestClient(app).get("/demo").text
    # The ledger's hidden payment parameters, by field name. The debtor-identity fields of the
    # same dataclass are legitimately visible, so they are skipped.
    visible = {"debtor_id", "name", "merchant_id", "relationship_since"}
    for field in fields(BehaviourParams):
        if field.name not in visible:
            assert field.name not in html, field.name
    text = _page_text(html)
    assert ENUM_TOKEN.findall(text) == []
    for dash in ("\u2014", "\u2013"):
        assert dash not in text


def test_the_next_parameter_is_only_echoed_when_it_is_a_gated_page():
    client = TestClient(app)
    good = client.get("/demo?next=/results").text
    assert "/demo/enter?next=/results" in good
    for bad in ("https://evil.example", "//evil.example", "/r/INV-4111", "javascript:alert(1)"):
        page = client.get("/demo", params={"next": bad}).text
        assert "evil.example" not in page and "javascript:" not in page
        assert 'action="/demo/enter"' in page


def test_a_demo_run_enqueues_nothing_sends_nothing_and_logs_nothing_shared(monkeypatch):
    _install(monkeypatch, FakeModels())
    client = TestClient(app)
    client.get("/demo")
    assert client.post("/api/demo/decision").status_code == 200
    assert _REVIEW_QUEUE == {}
    assert audit.read_all() == []


# ================================================================ the decision endpoint


def test_a_live_decision_is_labelled_live_and_charged_to_the_visitor(monkeypatch):
    fake = _install(monkeypatch, FakeModels())
    client = TestClient(app)
    before = client.get("/api/results").json()["remaining_usd"]
    body = client.post("/api/demo/decision").json()

    assert fake.calls == 1
    assert body["kind"] == "live"
    for panel in ("decision_html", "message_html", "log_html"):
        assert "Live Gemini" in body[panel] and "Offline stand-in" not in body[panel], panel
    assert body["remaining_usd"] < before
    assert body["resolution_path"].startswith("/r/INV-")


def test_an_exhausted_budget_falls_back_to_the_stand_in_and_says_why(monkeypatch):
    fake = _install(monkeypatch, FakeModels())
    monkeypatch.setattr(config, "LIVE_LLM_VISITOR_BUDGET_MICRO_USD", 1)
    body = TestClient(app).post("/api/demo/decision").json()

    assert fake.calls == 0
    assert body["kind"] == "offline"
    assert "Your live budget is used up" in body["decision_html"]
    for panel in ("decision_html", "message_html", "log_html"):
        assert "Live Gemini" not in body[panel], panel


def test_a_failed_live_call_is_not_passed_off_as_the_stand_in(monkeypatch):
    broken = errors.APIError(503, {"error": {"message": "overloaded", "status": "UNAVAILABLE"}})
    _install(monkeypatch, FakeModels(fail_with=broken))
    body = TestClient(app).post("/api/demo/decision").json()

    assert body["kind"] == "failed"
    assert "Live model failed" in body["decision_html"]
    assert "went to a person" in body["decision_html"]
    # A human handoff contacts nobody, so there is no message to show.
    assert "No message for this decision" in body["message_html"]


def test_an_operator_run_is_metered_but_never_capped(monkeypatch):
    fake = _install(monkeypatch, FakeModels())
    monkeypatch.setattr(config, "LIVE_LLM_VISITOR_BUDGET_MICRO_USD", 1)
    body = TestClient(app).post("/api/demo/decision", headers={"X-Operator-Key": OPERATOR_KEY}).json()
    assert fake.calls == 1 and body["kind"] == "live"


def test_the_decision_endpoint_returns_json_even_when_the_run_fails(monkeypatch):
    monkeypatch.setattr(demo, "run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    response = TestClient(app, raise_server_exceptions=False).post("/api/demo/decision")
    assert response.status_code == 500
    assert json.loads(response.text)["error"]


# ======================================================================== the way out


def test_entering_the_app_sets_a_thirty_day_lax_cookie_and_goes_to_the_app_home():
    response = TestClient(app).post("/demo/enter", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/app"
    cookie = response.headers["set-cookie"].split(DEMO_DONE_COOKIE + "=", 1)[1]
    assert cookie.startswith("1;")
    assert "Max-Age=2592000" in cookie and "Path=/" in cookie and "SameSite=lax" in cookie


@pytest.mark.parametrize("target", ["/app", "/operator", "/results"])
def test_entering_goes_to_the_page_the_visitor_was_headed_for(target):
    response = TestClient(app).post("/demo/enter", params={"next": target}, follow_redirects=False)
    assert response.headers["location"] == target


@pytest.mark.parametrize(
    "target",
    [
        "https://evil.example",
        "//evil.example/app",
        "/\\evil.example",
        "http:evil.example",
        "/app/../results",
        "/app?x=1",
        "/r/INV-4111",
        "/api/operator/queue",
        "app",
        "",
    ],
)
def test_entering_never_redirects_anywhere_but_a_gated_page(target):
    response = TestClient(app).post("/demo/enter", params={"next": target}, follow_redirects=False)
    assert response.headers["location"] == "/app"


def test_the_stylesheet_lets_the_hidden_attribute_hide_the_controls_the_script_hides():
    # demo.js sets hidden on the Next button at the last step. .btn sets display, which beats
    # the attribute unless a rule says otherwise, so Next stayed on screen at step 6. No DOM
    # assertion sees it: the attribute is present either way.
    css = (Path(__file__).parent / "app" / "static" / "css" / "app.css").read_text(encoding="utf-8")
    assert re.search(r"\.demo-controls \[hidden\][^{]*\{[^}]*display:\s*none", css)
