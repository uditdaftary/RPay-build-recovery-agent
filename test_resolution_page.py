"""The debtor's page makes no claim it cannot back."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.server import app, demo_tokens


def test_the_page_makes_no_claim_it_cannot_back():
    response = TestClient(app).get(f"/r/{demo_tokens()[0]}")
    assert response.status_code == 200
    # The markup and the script both: a status line built in JS is shown to the debtor too.
    text = response.text
    for claim in (
        "Verified Enterprise",
        "256-bit",
        "TLS",
        "Instant settlement",
        "MSMED protected",
        "Regulated under",
        "Immediate reconciliation",
        "Paid & settled",
        "now settled",
    ):
        assert claim not in text, claim
