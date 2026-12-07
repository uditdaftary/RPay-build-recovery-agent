"""One formatter turns paise into text, and it groups digits the Indian way everywhere.

The results page once showed `Rs 62,937,200` beside `₹7,18,300.00` on the resolution page.
These pin the formatter itself with exact strings, then the surfaces that used to format
money on their own.
"""

from __future__ import annotations

import re

from fastapi.testclient import TestClient

from app.ledger import ASCII_RUPEE_SIGN, format_inr
from app.server import DEMO_DONE_COOKIE, app

# Three digits, comma, three digits: Western grouping of a figure of seven digits or more.
WESTERN_GROUPING = re.compile(r"\d{1,3},\d{3},\d{3}")
ASCII_RUPEE_FIGURE = re.compile(r"\bRs \d")


def test_format_inr_exact_strings() -> None:
    assert format_inr(0) == "₹0.00"
    assert format_inr(99) == "₹0.99"
    assert format_inr(100_000) == "₹1,000.00"
    assert format_inr(1_00_000_00) == "₹1,00,000.00"  # one lakh
    assert format_inr(1_00_00_000_00) == "₹1,00,00,000.00"  # one crore
    assert format_inr(6_293_720_000) == "₹6,29,37,200.00"
    assert format_inr(-1_23_45_678_90) == "-₹1,23,45,678.90"
    assert format_inr(-100) == "-₹1.00"


def test_format_inr_symbol_is_the_only_variable_part() -> None:
    assert format_inr(12_345_678_90, symbol="") == "1,23,45,678.90"
    assert format_inr(12_345_678_90, symbol=ASCII_RUPEE_SIGN) == "Rs 1,23,45,678.90"
    assert format_inr(-5_000_00, symbol=ASCII_RUPEE_SIGN) == "-Rs 5,000.00"


def _assert_indian_money(text: str, where: str) -> None:
    assert not ASCII_RUPEE_FIGURE.search(text), f"{where} still writes a figure as 'Rs N'"
    western = WESTERN_GROUPING.search(text)
    assert not western, f"{where} still groups digits the Western way: {western.group()}"


def test_results_page_and_api_use_indian_grouping() -> None:
    client = TestClient(app, cookies={DEMO_DONE_COOKIE: "1"})

    page = client.get("/results")
    assert page.status_code == 200
    assert "₹6,29,37,200.00" in page.text, "book value is not rendered through format_inr"
    _assert_indian_money(page.text, "/results")

    api = client.get("/api/results?seed=42").json()
    assert api["portfolio"]["total_book_value_inr"] == "₹6,29,37,200.00"
    assert api["portfolio"]["total_naive_outstanding_inr"] == "₹5,13,90,321.00"
    for case in api["adjudication_matrix"]:
        _assert_indian_money(case["baseline_action"], f"{case['debtor_id']} baseline action")
        _assert_indian_money(case["agent_action"], f"{case['debtor_id']} agent action")
        _assert_indian_money(case["rationale"], f"{case['debtor_id']} rationale")
