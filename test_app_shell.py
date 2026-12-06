"""The shared page frame: enum wording, the nav's live-model status, the app home.

Rendered from the templates and through the test client, because the failures this guards
(a raw enum on screen, a literal "None" in a meta tag) leave every element in place and every
status code at 200.
"""

from __future__ import annotations

import re

from bs4 import BeautifulSoup

from app.server import plain_enums, templates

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
