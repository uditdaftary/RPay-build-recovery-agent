"""The debtor's page offers the doors the endpoints will accept, and only those.

A page that shows an enabled door the endpoint answers with a 400 is a button that lies. These
render the page and then press the same door on the API, so the two cannot drift apart.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from app import server
from app.config import business_today
from app.server import app, demo_tokens

DISPUTED_TOKEN = "INV-4230"  # DEB-020, Pushpa Foods: seeded as DISPUTED; the home page links here.


@pytest.fixture
def client() -> TestClient:
    return TestClient(app)


def _page(client: TestClient, token: str) -> BeautifulSoup:
    response = client.get(f"/r/{token}")
    assert response.status_code == 200, response.text[:200]
    return BeautifulSoup(response.text, "html.parser")


def _door(soup: BeautifulSoup, name: str) -> dict:
    """What a person sees on one door: whether its button is live, and what it says."""
    section = soup.find(id=f"door-{name}")
    button = section.find("button", id=name)
    return {
        "disabled": button.has_attr("disabled"),
        "closed": "door--closed" in section.get("class", []),
        "reason": (section.select_one(".door-reason") or section).get_text(" ", strip=True),
        "text": section.get_text(" ", strip=True),
    }


def _serve_invoice(monkeypatch: pytest.MonkeyPatch, **changes: object) -> str:
    """Serve a copy of the first demo invoice with `changes`, to the page and the endpoints."""
    base = server._lookup_invoice(demo_tokens()[0])
    invoice = {**base, **changes}
    monkeypatch.setattr(server, "_lookup_invoice", lambda token: invoice if token == "T-1" else None)
    return "T-1"


def test_a_disputed_invoice_shuts_pay_and_promise_and_shows_the_objection(client):
    soup = _page(client, DISPUTED_TOKEN)
    pay, promise, dispute = (_door(soup, name) for name in ("pay", "promise", "dispute"))

    assert pay["disabled"] and pay["closed"] and "objection is open" in pay["reason"]
    assert promise["disabled"] and promise["closed"] and "objection is open" in promise["reason"]
    # Restating an objection is allowed on a disputed invoice, so that door stays usable.
    assert not dispute["disabled"] and not dispute["closed"]
    assert "already on record" in dispute["text"]
    note = soup.find(id="objection-note")
    assert note is not None and "Objection on record" in note.get_text()
    assert "Disputed" in soup.find(class_="timeline").get_text()


def test_the_endpoints_refuse_exactly_what_the_page_shut(client):
    # The page's two shut doors are the two endpoints that answer 400 for an open dispute.
    order = client.post("/api/create-order", json={"token": DISPUTED_TOKEN})
    in_a_week = (business_today() + timedelta(days=7)).isoformat()
    promise = client.post(
        "/api/promise", json={"token": DISPUTED_TOKEN, "promised_date": in_a_week}
    )
    assert order.status_code == 400 and "open dispute" in order.json()["error"]
    assert promise.status_code == 400 and "open dispute" in promise.json()["error"]


def test_an_open_invoice_offers_all_three_doors(client):
    soup = _page(client, demo_tokens()[0])
    for name in ("pay", "promise", "dispute"):
        door = _door(soup, name)
        assert not door["disabled"] and not door["closed"], name
    assert soup.find(id="objection-note") is None


def test_a_settled_invoice_shuts_every_door(client, monkeypatch):
    token = _serve_invoice(monkeypatch, status="PAID")
    soup = _page(client, token)
    for name in ("pay", "promise", "dispute"):
        door = _door(soup, name)
        assert door["disabled"] and "already settled" in door["reason"], name
    order = client.post("/api/create-order", json={"token": token})
    assert order.status_code == 400 and "already settled" in order.json()["error"]


def test_an_invoice_with_nothing_owed_shuts_only_payment(client, monkeypatch):
    invoice = server._lookup_invoice(demo_tokens()[0])
    token = _serve_invoice(monkeypatch, amount_received_paise=invoice["amount_paise"])
    soup = _page(client, token)
    pay = _door(soup, "pay")
    assert pay["disabled"] and "nothing left to collect" in pay["reason"]
    assert not _door(soup, "promise")["disabled"]
    order = client.post("/api/create-order", json={"token": token})
    assert order.status_code == 400 and "nothing left to collect" in order.json()["error"]


def test_with_write_actions_off_every_door_says_so(client, monkeypatch):
    monkeypatch.setattr(server, "_doors_refuse_visitor", lambda request: True)
    soup = _page(client, demo_tokens()[0])
    for name in ("pay", "promise", "dispute"):
        door = _door(soup, name)
        assert door["disabled"] and "Write actions are off in this demo" in door["reason"], name


def test_a_state_that_stops_the_write_is_named_before_the_demo_switch(client, monkeypatch):
    monkeypatch.setattr(server, "_doors_refuse_visitor", lambda request: True)
    soup = _page(client, DISPUTED_TOKEN)
    assert "objection is open" in _door(soup, "pay")["reason"]
    assert "Write actions are off" in _door(soup, "dispute")["reason"]


def test_the_page_makes_no_claim_it_cannot_back(client):
    # The markup and the script both: a status line built in JS is shown to the debtor too.
    text = client.get(f"/r/{demo_tokens()[0]}").text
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


def test_the_page_treats_a_writes_off_refusal_as_a_note_not_an_error(client):
    script = client.get(f"/r/{demo_tokens()[0]}").text
    # The 409 the server sends when write actions are off, and the neutral status it maps to.
    assert "demo_writes_off" in script and "writesOff" in script
    assert 'err.writesOff ? null : false' in script


def test_the_page_keeps_a_strip_that_names_the_invoice_as_synthetic_and_leads_back(client):
    strip = _page(client, demo_tokens()[0]).find("header", attrs={"role": "banner"})
    assert strip.select_one("img.brand__mark") is not None
    assert strip.find("a", href="/app") is not None
    assert "Synthetic invoice, seed 42. Razorpay test mode." in strip.get_text(" ", strip=True)


def test_the_strip_does_not_claim_test_mode_for_a_live_key(client, monkeypatch):
    monkeypatch.setattr(server.config, "RAZORPAY_KEY_ID", "rzp_live_placeholder")
    strip = _page(client, demo_tokens()[0]).find("header", attrs={"role": "banner"})
    text = strip.get_text(" ", strip=True)
    assert "Razorpay live mode." in text and "test mode" not in text


def test_the_footer_says_nothing_is_recorded_only_when_writes_are_off(client, monkeypatch):
    def footer(soup: BeautifulSoup) -> str:
        return soup.find(class_="compliance-note").get_text(" ", strip=True)

    assert "are each recorded against this invoice" in footer(_page(client, demo_tokens()[0]))
    monkeypatch.setattr(server, "_doors_refuse_visitor", lambda request: True)
    off = footer(_page(client, demo_tokens()[0]))
    assert off == "Write actions are off in this demo. Nothing you press here is recorded."


@pytest.mark.parametrize(
    ("days", "tier"),
    [(5, "plate-quiet"), (15, "plate-quiet"), (16, ""), (45, ""), (46, "plate-emphatic"), (200, "plate-emphatic")],
)
def test_overdue_age_is_never_amber_or_red(days, tier):
    # Amber is the lit route and red is Escalate; a number of days is neither.
    html = server.templates.get_template("_macros.html").module.aging_plate(days)
    classes = BeautifulSoup(str(html), "html.parser").span["class"]
    assert set(classes) - {"plate"} == ({tier} if tier else set())
    assert not {c for c in classes if "route" in c or "signal" in c}
    assert f"{days} days overdue" in str(html)
