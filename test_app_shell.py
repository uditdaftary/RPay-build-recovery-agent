"""The shared page frame: enum wording, the nav's live-model status, the app home.

Rendered from the templates and through the test client, because the failures this guards
(a raw enum on screen, a literal "None" in a meta tag) leave every element in place and every
status code at 200.
"""

from __future__ import annotations

import re

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from app.server import DEMO_DONE_COOKIE, app, demo_tokens, plain_enums, templates

# A visitor who has finished the demo. The gated pages redirect everyone else.
DEMO_SEEN = {DEMO_DONE_COOKIE: "1"}

ENUM_TOKEN = re.compile(r"\b[A-Z]+_[A-Z_]+\b")

DECISION_ROW = {
    "ts": "2026-12-06T10:00:00+00:00",
    "debtor_id": "DEB-900",
    "debtor_name": "Sample Debtor",
    "strategy": "REQUEST_PAYMENT",
    "action_class": "AUTOMATABLE",
    "review_required": False,
    "confidence": 0.9,
    "channel": "email",
    "language": "hinglish",
    "tone": "collaborative",
    "reasoning": "Policy envelope defaulted to HUMAN_HANDOFF after TDS_UNDERPAID and REQUEST_PAYMENT checks.",
    "rejected_actions": [{"strategy": "ESCALATE", "reason": "ESCALATE is locked for a trader supplier"}],
}


def _render_operator(*, is_operator: bool) -> BeautifulSoup:
    html = templates.get_template("operator.html").render(
        request=None,
        queue=[],
        decisions=[DECISION_ROW],
        kill_switch_active=False,
        is_operator=is_operator,
        operator_key="op-key" if is_operator else None,
    )
    return BeautifulSoup(html, "html.parser")


def test_plain_enums_rewrites_names_and_not_substrings():
    assert plain_enums("defaulted to HUMAN_HANDOFF.") == "defaulted to human handoff."
    assert plain_enums("REQUEST_PAYMENT is locked") == "Request payment is locked"
    assert plain_enums("PARTIALLY_PAID then PAID") == "Part paid then paid"
    # An acronym that opens its label keeps its capitals mid-sentence.
    assert plain_enums("a TDS_UNDERPAID invoice") == "a TDS underpaid invoice"
    assert plain_enums("Rs 5,000 owed by Acme") == "Rs 5,000 owed by Acme"
    assert plain_enums(None) == ""


def test_the_decision_log_shows_sentence_case_labels_not_enum_names():
    text = _render_operator(is_operator=False).find(class_="decision-timeline").get_text(" ", strip=True)
    assert "Language: Hinglish" in text
    assert "Tone: Collaborative" in text
    assert "HINGLISH" not in text
    assert ENUM_TOKEN.findall(text) == []
    assert "human handoff" in text and "TDS underpaid" in text


# ------------------------------------------------------------------- the app home


def _app_page(client: TestClient, path: str = "/app") -> BeautifulSoup:
    response = client.get(path)
    assert response.status_code == 200, response.text[:200]
    return BeautifulSoup(response.text, "html.parser")


def test_the_app_home_labels_the_ledger_as_synthetic_and_lists_chaseable_invoices():
    soup = _app_page(TestClient(app, cookies=DEMO_SEEN))
    assert soup.find("h1").get_text(strip=True) == "App"
    text = soup.get_text(" ", strip=True)
    assert "Synthetic seeded ledger" in text
    # The same invoices the old index listed: each one still owes money.
    tokens = demo_tokens()
    assert tokens, "the ledger should have chaseable invoices"
    hrefs = {a["href"] for a in soup.find_all("a", href=True)}
    for token in tokens:
        assert f"/r/{token}" in hrefs
    for target in ("/operator", "/results"):
        assert target in hrefs


def test_every_internal_link_on_the_app_home_resolves():
    client = TestClient(app, cookies=DEMO_SEEN)
    soup = _app_page(client)
    for href in {a["href"] for a in soup.find_all("a", href=True) if a["href"].startswith("/")}:
        assert client.get(href.split("?")[0]).status_code != 404, href


def test_the_app_home_carries_a_verified_operator_key_and_never_an_unverified_one(monkeypatch):
    monkeypatch.setenv("OPERATOR_API_KEY", "app-shell-key")
    verified = _app_page(TestClient(app, cookies=DEMO_SEEN), "/app?key=app-shell-key")
    hrefs = {a["href"] for a in verified.find_all("a", href=True)}
    assert "/operator?key=app-shell-key" in hrefs and "/results?key=app-shell-key" in hrefs

    forged = TestClient(app, cookies=DEMO_SEEN).get("/app?key=not-the-key")
    assert "not-the-key" not in forged.text


# ------------------------------------------------------------------------------- the nav

NAV_ORDER = ["Home", "Demo", "App", "Operator", "Results"]


def _nav(client: TestClient, path: str) -> BeautifulSoup:
    response = client.get(path)
    assert response.status_code == 200, (path, response.status_code)
    return BeautifulSoup(response.text, "html.parser").find("nav", attrs={"aria-label": "Main"})


@pytest.mark.parametrize(
    ("path", "current"),
    [("/", "Home"), ("/demo", "Demo"), ("/app", "App"), ("/operator", "Operator"), ("/results", "Results")],
)
def test_every_page_has_the_same_five_links_and_marks_its_own(path, current):
    nav = _nav(TestClient(app, cookies=DEMO_SEEN), path)
    links = nav.select("ul.nav-links a")
    assert [a.get_text(strip=True) for a in links] == NAV_ORDER
    assert [a["href"] for a in links] == ["/", "/demo", "/app", "/operator", "/results"]
    assert [a.get_text(strip=True) for a in links if a.get("aria-current") == "page"] == [current]


def test_the_nav_carries_a_verified_operator_key_and_never_an_unverified_one(monkeypatch):
    monkeypatch.setenv("OPERATOR_API_KEY", "nav-key")
    nav = _nav(TestClient(app), "/operator?key=nav-key")
    hrefs = [a["href"] for a in nav.select("ul.nav-links a")]
    assert hrefs == ["/", "/demo", "/app?key=nav-key", "/operator?key=nav-key", "/results?key=nav-key"]

    forged = _nav(TestClient(app, cookies=DEMO_SEEN), "/operator?key=not-the-key")
    assert all("not-the-key" not in a["href"] for a in forged.select("ul.nav-links a"))


def _status(path: str = "/app", **client_kwargs) -> BeautifulSoup:
    client = TestClient(app, cookies=DEMO_SEEN, **client_kwargs)
    return _nav(client, path).find(id="live-status")


def test_the_nav_says_live_is_on_and_what_a_visitor_has_left(monkeypatch):
    monkeypatch.setattr(
        "app.server.llm.budget_status",
        lambda visitor_id: {"live_available": True, "remaining_usd": 0.1234},
    )
    status = _status()
    assert status["data-state"] == "on"
    assert "Live model on" in status.get_text(" ", strip=True)
    assert "USD 0.12 left" in status.get_text(" ", strip=True)


def test_the_nav_says_live_is_off_when_a_visitor_cannot_use_it(monkeypatch):
    monkeypatch.setattr(
        "app.server.llm.budget_status",
        lambda visitor_id: {"live_available": False, "remaining_usd": 0.0},
    )
    status = _status()
    assert status["data-state"] == "off"
    # Off because the budget is used up: the balance is the reason, so it is shown.
    assert "Live model off" in status.get_text(" ", strip=True)
    assert "USD 0.00 left" in status.get_text(" ", strip=True)


def test_the_nav_hides_a_balance_when_live_is_off_for_another_reason(monkeypatch):
    # No model configured: budget remains but cannot be spent, so "USD 0.15 left" would mislead.
    monkeypatch.setattr(
        "app.server.llm.budget_status",
        lambda visitor_id: {"live_available": False, "remaining_usd": 0.15},
    )
    status = _status()
    assert status["data-state"] == "off"
    assert "left" not in status.get_text(" ", strip=True)


def test_an_operator_is_uncapped_so_the_nav_shows_no_remaining_figure(monkeypatch):
    monkeypatch.setenv("OPERATOR_API_KEY", "nav-key")
    monkeypatch.setattr("app.server.config.GOOGLE_API_KEY", "a-key")
    monkeypatch.setattr("app.server.llm.model_chain", lambda: ["gemini-test"])
    status = _status(headers={"X-Operator-Key": "nav-key"})
    assert status["data-state"] == "on"
    assert "left" not in status.get_text(" ", strip=True)


def test_a_failure_reading_the_budget_leaves_the_page_up_with_live_off(monkeypatch, caplog):
    def broken(visitor_id):
        raise RuntimeError("ledger unreachable")

    monkeypatch.setattr("app.server.llm.budget_status", broken)
    status = _status()
    assert status["data-state"] == "off"
    assert "could not read the live-model status" in caplog.text


# ------------------------------------------------------------------ the operator console


def test_the_operator_key_meta_tag_is_omitted_for_a_visitor():
    visitor = _render_operator(is_operator=False)
    assert visitor.find("meta", attrs={"name": "operator-key"}) is None
    assert "None" not in {tag.get("content") for tag in visitor.find_all("meta")}

    operator = _render_operator(is_operator=True)
    assert operator.find("meta", attrs={"name": "operator-key"})["content"] == "op-key"
    # In the head, where a meta belongs, not the body.
    assert operator.find("head").find("meta", attrs={"name": "operator-key"}) is not None


@pytest.mark.parametrize("kill_switch_active", [False, True])
@pytest.mark.parametrize("is_operator", [False, True])
def test_the_kill_switch_button_is_never_signal_red_in_markup_or_script(
    kill_switch_active, is_operator
):
    # Signal red is for locked levers and ESCALATE. An idle switch is a control, not a lock.
    html = templates.get_template("operator.html").render(
        request=None,
        queue=[],
        decisions=[],
        kill_switch_active=kill_switch_active,
        is_operator=is_operator,
        operator_key="op-key" if is_operator else None,
    )
    button = BeautifulSoup(html, "html.parser").find(id="toggle-kill-switch")
    assert "btn-lock" not in button["class"] and "btn-secondary" in button["class"]
    assert "is-halted" in button["class"] if kill_switch_active else "is-running" in button["class"]
    # The script rewrites the class on a toggle; it must not bring the red back.
    assert 'btn.className = "btn btn-actuator btn-lock' not in html


def _operator_html(*, kill_switch_active: bool, decisions: list | None = None) -> str:
    return templates.get_template("operator.html").render(
        request=None,
        queue=[],
        decisions=[] if decisions is None else decisions,
        kill_switch_active=kill_switch_active,
        is_operator=True,
        operator_key="op-key",
    )


@pytest.mark.parametrize("kill_switch_active", [False, True])
def test_the_operator_console_claims_no_tier_pipeline_or_stakes_it_does_not_have(kill_switch_active):
    # Markup and script both: the toggle rewrites the description in the browser.
    html = _operator_html(kill_switch_active=kill_switch_active)
    for claim in (
        "Production tier",
        "tier 1",
        "Safety actuator",
        "Continuous",
        "continuously",
        "High-stakes",
        "strictly halted",
        "across all instances",
        "Immutable",
        "Execute the evaluation",
    ):
        assert claim not in html, claim
    assert "Review queue, kill switch and decision log." in html
    assert "Every decision, appended in order and never rewritten." in html


def test_the_kill_switch_says_what_its_real_state_does():
    off = BeautifulSoup(_operator_html(kill_switch_active=False), "html.parser")
    engaged = BeautifulSoup(_operator_html(kill_switch_active=True), "html.parser")
    assert "Kill switch is off. The agent may draft and queue messages." in off.find(id="kill-switch-desc").get_text()
    assert "Drafting is halted" in engaged.find(id="kill-switch-desc").get_text()
    # The script writes the same sentences after a toggle, from the one table the markup used.
    assert "KILL_COPY[isActive" in _operator_html(kill_switch_active=False)


def test_the_kill_switch_is_neutral_when_off_and_red_only_when_engaged():
    off = BeautifulSoup(_operator_html(kill_switch_active=False), "html.parser")
    engaged = BeautifulSoup(_operator_html(kill_switch_active=True), "html.parser")
    assert off.select_one("#kill-indicator-badge .lamp-idle") is not None
    assert off.select_one("#kill-indicator-badge .lamp-signal") is None
    assert engaged.select_one("#kill-indicator-badge .lamp-signal") is not None
    # Amber is the lit route, the decision taken. A switch that is merely off is not one.
    for soup in (off, engaged):
        assert soup.select_one("#kill-switch-section .lamp-route, #kill-switch-section .plate-route") is None
    assert off.select_one(".queue-head .plate") is None


def test_an_empty_decision_log_says_so_plainly():
    soup = BeautifulSoup(_operator_html(kill_switch_active=False), "html.parser")
    assert soup.find(class_="log-empty").get_text(" ", strip=True).startswith("No decisions logged yet.")


def test_a_scrolling_table_wrapper_is_a_containing_block_for_screen_reader_text():
    # The invoice links on the app home carry an absolutely positioned "(opens in a new tab)".
    # Unless the wrapper is positioned, that text sits outside its overflow clip and the page
    # scrolls sideways on a phone. The markup is identical either way, so only the stylesheet
    # can be checked here; the width itself was measured in a browser at 390px.
    from pathlib import Path

    css = (Path(__file__).parent / "app" / "static" / "css" / "app.css").read_text(encoding="utf-8")
    assert re.search(r"\.table-wrap\s*\{[^}]*position:\s*relative", css)


def test_surface_rows_share_fixed_columns_and_a_section_head_draws_no_second_rule():
    # Each row is its own grid, so an auto track is sized per row and the columns drift. The
    # alignment itself was measured in a browser (the description starts at one x in every
    # row at 1280, 1024 and 800px); the sheet is what the suite can hold.
    from pathlib import Path

    css = (Path(__file__).parent / "app" / "static" / "css" / "app.css").read_text(encoding="utf-8")
    row = re.search(r"\.surface-row\s*\{([^}]*)\}", css).group(1)
    assert re.search(r"grid-template-columns:\s*14rem 1fr 12rem", row)
    assert "auto" not in row
    assert re.search(r"@media \(max-width: 768px\)\s*\{\s*\.surface-row\s*\{[^}]*grid-template-columns:\s*1fr", css)
    # The head's rule gives way where the next block draws its own top edge.
    assert re.search(r"\.section-head:has\(\+ \.surface-list[^)]*\+ \.table-wrap[^)]*\)\s*\{[^}]*border-bottom:\s*0", css)


@pytest.mark.parametrize(
    "headers",
    [{"X-Operator-Key": "nav-key"}, {"Authorization": "Bearer nav-key"}],
)
def test_a_key_sent_in_a_header_is_never_written_into_a_link_or_form(monkeypatch, headers):
    # A link carries the key into browser history and server logs; a header never reaches either.
    monkeypatch.setenv("OPERATOR_API_KEY", "nav-key")
    client = TestClient(app, headers=headers)
    for path in ("/app", "/operator", "/results"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 200, path
        hrefs = [a["href"] for a in BeautifulSoup(response.text, "html.parser").find_all("a", href=True)]
        assert not [h for h in hrefs if "key=" in h and "/api/operator/export" not in h], (path, hrefs)
    results = BeautifulSoup(client.get("/results").text, "html.parser")
    assert results.find(id="eval-form").find("input", attrs={"name": "key"}) is None


def test_a_header_key_does_not_hide_a_wrong_key_in_the_query(monkeypatch):
    # The header verifies; the query value is not the key, so nothing is echoed.
    monkeypatch.setenv("OPERATOR_API_KEY", "nav-key")
    client = TestClient(app, headers={"X-Operator-Key": "nav-key"})
    nav = _nav(client, "/app?key=other")
    assert all("key=" not in a["href"] for a in nav.select("ul.nav-links a"))


def test_the_api_key_query_name_also_counts_as_a_url_key(monkeypatch):
    monkeypatch.setenv("OPERATOR_API_KEY", "nav-key")
    nav = _nav(TestClient(app), "/app?api_key=nav-key")
    assert "/operator?key=nav-key" in [a["href"] for a in nav.select("ul.nav-links a")]
