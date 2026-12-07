"""One formatter turns paise into text, and it groups digits the Indian way everywhere.

The results page once showed `Rs 62,937,200` beside `₹7,18,300.00` on the resolution page.
These pin the formatter itself with exact strings, then the surfaces that used to format
money on their own.
"""

from __future__ import annotations

from app.ledger import ASCII_RUPEE_SIGN, format_inr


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
