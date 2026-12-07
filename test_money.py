"""One formatter turns paise into text, and it groups digits the Indian way everywhere.

The results page once showed `Rs 62,937,200` beside `₹7,18,300.00` on the resolution page.
These pin the formatter itself with exact strings, then the surfaces that used to format
money on their own.
"""

from __future__ import annotations

import json
import re

from fastapi.testclient import TestClient

from app import audit, llm, replay
from app.ledger import ASCII_RUPEE_SIGN, LEDGER_PATH, format_inr
from app.server import DEMO_DONE_COOKIE, app
from app.strategist import decide_for_debtor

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


def test_model_prompt_carries_the_rupee_sign_unescaped() -> None:
    """json.dumps escapes non-ASCII by default, and the model copies what it is shown."""
    ledger = json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
    debtor = next(d for d in ledger["debtors"] if not d["opted_out"])
    invoices = [i for i in ledger["invoices"] if i["debtor_id"] == debtor["debtor_id"]]
    merchant = next(m for m in ledger["merchants"] if m["merchant_id"] == debtor["merchant_id"])
    answer = json.dumps({"strategy": "WAIT", "channel": "none", "reasoning": "stub"})

    prompts: list[str] = []

    def capture(prompt: str, **_kwargs: object) -> str:
        prompts.append(prompt)
        return answer

    with llm.override_complete(capture):
        decide_for_debtor(debtor, invoices, merchant)

    assert len(prompts) == 1, "the debtor never reached the model, so the prompt was not built"
    assert "₹" in prompts[0]
    assert "\\u20b9" not in prompts[0]


def test_replayed_run_rebuilds_its_action_strings_and_keeps_everything_else() -> None:
    """A captured run was saved with `Rs 6,262,660`; it is shown with today's formatter."""
    stored = json.loads(replay.replay_path(2026).read_text(encoding="utf-8"))
    run = replay.load(2026)
    assert run is not None
    shown = {row["debtor_id"]: row for row in run.adjudication_matrix}

    assert shown["DEB-004"]["agent_action"] == "REQUEST_PAYMENT (email, ₹1,32,800.00)"
    assert shown["DEB-005"]["baseline_action"] == "ESCALATE (email, ₹62,62,660.00)"
    assert shown["DEB-008"]["agent_action"] == "WAIT (none, ₹0.00)"

    money = re.compile(r"(Rs |₹)[\d,.]+")
    for saved in stored["adjudication_matrix"]:
        row = shown[saved["debtor_id"]]
        for key in ("baseline_action", "agent_action"):
            _assert_indian_money(row[key], f"{saved['debtor_id']} {key}")
            # Same strategy and channel as captured: only the money token was rewritten.
            assert money.sub("<amount>", row[key]) == money.sub("<amount>", saved[key])
        untouched = {k: v for k, v in saved.items() if not k.endswith("_action")}
        # The one other read-through: the capture says "Agent Win", the page says "Agent wins"
        # (see replay._current_wording). The reason after it is the capture's own.
        untouched["verdict"] = untouched["verdict"].replace("Agent Win", "Agent wins", 1)
        assert {k: v for k, v in row.items() if not k.endswith("_action")} == untouched

    # Model-written text is never rewritten.
    assert [d.reasoning for d in run.agent_decisions] == [
        d["reasoning"] for d in stored["agent_decisions"]
    ]


def test_csv_export_starts_with_a_utf8_bom_so_excel_reads_the_rupee_sign() -> None:
    audit.record("test.rupee_csv", ask_amount_display=format_inr(1_00_000_00))
    body = TestClient(app).get("/api/operator/export?format=csv").content

    assert body.startswith(b"\xef\xbb\xbf"), "CSV has no BOM"
    assert not body[3:].startswith(b"\xef\xbb\xbf"), "BOM written twice"
    assert "₹1,00,000.00" in body.decode("utf-8-sig")
