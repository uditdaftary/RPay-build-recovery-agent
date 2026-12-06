"""The shared page frame: enum wording, the nav's live-model status, the app home.

Rendered from the templates and through the test client, because the failures this guards
(a raw enum on screen, a literal "None" in a meta tag) leave every element in place and every
status code at 200.
"""

from __future__ import annotations

import re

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
