"""The debtor's page offers the doors the endpoints will accept, and only those.

A page that shows an enabled door the endpoint answers with a 400 is a button that lies. These
render the page and then press the same door on the API, so the two cannot drift apart.
"""

from __future__ import annotations

import shutil
import subprocess
from datetime import timedelta

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from app import razorpay_gateway, sandbox, server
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


@pytest.mark.parametrize(
    ("key_id", "sentence"),
    [
        ("rzp_test_abc123", "Razorpay test mode."),
        ("rzp_live_abc123", "Razorpay live mode."),
        ("some_other_key", None),
        ("", None),
    ],
)
def test_the_strip_names_the_razorpay_mode_only_for_a_key_that_says_it(client, monkeypatch, key_id, sentence):
    monkeypatch.setattr(server.config, "RAZORPAY_KEY_ID", key_id)
    text = _page(client, demo_tokens()[0]).find("header", attrs={"role": "banner"}).get_text(" ", strip=True)
    assert "Synthetic invoice, seed 42." in text
    if sentence:
        assert sentence in text
    else:
        assert "Razorpay" not in text and "mode" not in text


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


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
@pytest.mark.parametrize("path", ["/r/{token}", "/results", "/demo", "/operator"])
def test_every_inline_script_parses(client, tmp_path, path):
    """One raw newline inside a string literal kills the whole script, and the page still
    renders and every markup assertion still passes. The suite runs no JavaScript, so parse it."""
    client.cookies.set(server.DEMO_DONE_COOKIE, "1")
    html = client.get(path.format(token=demo_tokens()[0])).text
    scripts = [
        script.string
        for script in BeautifulSoup(html, "html.parser").find_all("script")
        if not script.get("src") and script.string
    ]
    assert scripts, f"{path} has no inline script"
    for number, source in enumerate(scripts):
        target = tmp_path / f"inline_{number}.js"
        target.write_text(source, encoding="utf-8")
        check = subprocess.run(["node", "--check", str(target)], capture_output=True, text=True)
        assert check.returncode == 0, f"{path} script {number}: {check.stderr}"


# --------------------------------------------------- doors after a write, in place and on reload

SCRIPT_ONLY = {"disabled", "min", "max", "value"}


def _chaseable_tokens() -> list[str]:
    return [t for t, inv in server._SHARED_INVOICES.items() if inv["status"] == "OVERDUE"]


def _redrawn_away(soup: BeautifulSoup) -> str:
    """The page with everything the in-place redraw replaces taken out.

    The redraw copies every [data-sync] region, each door's class and each control's
    disabled, min, max and date value. Whatever is left is what a promise or an objection
    must leave unchanged, so two renders that differ here would differ after a redraw too.
    """
    soup = BeautifulSoup(str(soup), "html.parser")
    for region in soup.select("[data-sync]"):
        region.clear()
        region.attrs = {"data-sync": region["data-sync"]}
    for door in soup.select("[data-door]"):
        door["class"] = ["panel", "door"]
    for control in soup.select("[data-door] button, [data-door] input, [data-door] textarea"):
        for name in SCRIPT_ONLY:
            control.attrs.pop(name, None)
    return str(soup)


def _write(client: TestClient, token: str, kind: str) -> None:
    if kind == "promise":
        due = (business_today() + timedelta(days=10)).isoformat()
        response = client.post("/api/promise", json={"token": token, "promised_date": due})
    else:
        reason = "Short delivered against the PO, 40 units billed and 32 received."
        response = client.post("/api/dispute", json={"token": token, "reason": reason})
    assert response.status_code == 200, response.text


@pytest.mark.parametrize("kind", ["promise", "dispute"])
def test_a_write_changes_only_what_the_page_redraws_in_place(client, kind):
    token = _chaseable_tokens()[0]
    before = _page(client, token)
    _write(client, token, kind)
    after = _page(client, token)
    assert str(before) != str(after), "the write changed nothing on the page"
    assert _redrawn_away(before) == _redrawn_away(after)


def test_a_promise_shows_the_saved_date_in_the_promise_panel_on_reload(client):
    token = _chaseable_tokens()[0]
    _write(client, token, "promise")
    due = business_today() + timedelta(days=10)
    soup = _page(client, token)
    promise = _door(soup, "promise")
    assert not promise["disabled"] and not promise["closed"]
    assert f"Your date is on record: {due.day} {due:%b %Y}" in promise["text"]
    field = soup.find(id="promised-date")
    assert field["value"] == due.isoformat()
    # A running date can only be brought forward, so the form stops at it.
    assert field["max"] == due.isoformat()
    current = soup.select_one(".timeline [aria-current=step]")
    assert "Date agreed" in current.get_text()


def test_a_date_that_has_passed_is_not_shown_as_running(client, monkeypatch):
    yesterday = (business_today() - timedelta(days=1)).isoformat()
    token = _serve_invoice(monkeypatch, status="PROMISED", promised_date=yesterday)
    soup = _page(client, token)
    promise = _door(soup, "promise")
    assert "has passed" in promise["text"] and "on record" not in promise["text"]
    field = soup.find(id="promised-date")
    assert not field.has_attr("value")
    assert field["max"] > business_today().isoformat()


def test_an_objection_shuts_pay_and_promise_on_reload_and_empties_the_form(client):
    token = _chaseable_tokens()[0]
    _write(client, token, "dispute")
    soup = _page(client, token)
    pay, promise, dispute = (_door(soup, name) for name in ("pay", "promise", "dispute"))
    assert pay["disabled"] and pay["closed"] and "objection is open" in pay["reason"]
    assert promise["disabled"] and promise["closed"] and "objection is open" in promise["reason"]
    assert not dispute["disabled"] and "already on record" in dispute["text"]
    assert soup.find(id="promised-date").has_attr("disabled")
    assert soup.find(id="dispute-reason").get_text() == ""
    assert "Disputed" in soup.select_one(".timeline [aria-current=step]").get_text()


def test_the_page_redraws_itself_by_asking_the_server_and_that_is_not_a_view(client):
    token = _chaseable_tokens()[0]
    client.get(f"/r/{token}")  # issues the visitor's cookie, and is the one view counted below
    scope = sandbox.Visitor(server.verified_visitor_id(client.cookies.get(server.VISITOR_COOKIE)))

    def views() -> int:
        return sum(1 for e in sandbox.read_events(scope) if e.get("event") == "resolution_page.viewed")

    assert views() == 1
    refresh = client.get(f"/r/{token}", headers={"X-Page-Refresh": "1"})
    assert refresh.status_code == 200 and "door-pay" in refresh.text
    assert views() == 1
    client.get(f"/r/{token}")
    assert views() == 2
    # The script sends exactly that header and redraws from what comes back.
    script = client.get(f"/r/{token}").text
    assert '"X-Page-Refresh": "1"' in script and "syncFromServer" in script


# ----------------------------------------------------------------- the pay door's failure line


@pytest.mark.parametrize(
    ("failure", "status"),
    [
        (razorpay_gateway.razorpay.errors.BadRequestError("Authentication failed"), 400),
        (ValueError("amount_paise must be >= 100"), 400),
        (ConnectionError("gateway down"), 502),
    ],
)
def test_a_gateway_failure_is_flagged_so_the_page_can_say_one_plain_line(client, monkeypatch, failure, status):
    def fail(**_: object) -> dict:
        raise failure

    monkeypatch.setattr(razorpay_gateway, "create_order", fail)
    response = client.post("/api/create-order", json={"token": _chaseable_tokens()[0]})
    assert response.status_code == status
    body = response.json()
    assert body["payment_unavailable"] is True
    # Kept for the browser console; the page never prints it.
    assert body["error"]


def test_a_refusal_that_is_the_debtors_state_is_not_called_a_payment_fault(client):
    response = client.post("/api/create-order", json={"token": DISPUTED_TOKEN})
    assert response.status_code == 400 and "payment_unavailable" not in response.json()


def test_the_pay_door_shows_one_plain_line_and_frees_the_button_after_it(client):
    script = client.get(f"/r/{demo_tokens()[0]}").text
    line = 'show("pay-status", "Payment could not start. Try again in a minute.", false);'
    # Only a refusal the debtor can act on keeps the server's own words; every other failure
    # (gateway, network, a checkout script that did not load) is the plain line and the console.
    assert "if (err.writesOff || err.refusal)" in script
    failure_branch = script.split("if (err.writesOff || err.refusal)")[1].split("button.disabled = false")[0]
    assert "console.error(" in failure_branch and line in failure_branch
    assert failure_branch.index("console.error(") < failure_branch.index(line)
    # The button is freed after the line, in the same catch, never before.
    assert "button.disabled = false" in script.split(line)[1].split("});")[0]
    assert "razorpay rejected" not in script


# ----------------------------------------------- the redraw never reopens Pay behind a payment


def test_a_redraw_may_only_disable_pay_while_an_order_is_in_flight_or_a_payment_is_confirmed(client):
    """The server renders Pay open until the webhook settles, so copying that state across
    after a promise would reopen Pay under "Payment received" and allow a second order. The
    suite runs no JavaScript, so the script's logic is pinned here and exercised in a browser."""
    script = client.get(f"/r/{demo_tokens()[0]}").text
    assert "const payGuard = { inFlight: false, confirmed: false };" in script
    # The redraw leaves an enabled twin alone while the guard is up, and still lets it disable.
    assert 'if (control.id === "pay" && !payMayOpen() && !twin.disabled) return;' in script
    assert script.index('control.id === "pay" && !payMayOpen()') < script.index("control.disabled = twin.disabled;")
    # Raised on the click, before anything is awaited.
    click = script.split('getElementById("pay").addEventListener("click"')[1]
    assert click.index("payGuard.inFlight = true;") < click.index('postJSON("/api/create-order"')
    # Made permanent when the checkout hands over a payment, before verify is asked.
    handler = click.split("handler: async (response) => {")[1]
    assert handler.index("payGuard.confirmed = true;") < handler.index('postJSON("/api/verify-payment"')
    # Released only on a dismiss, a failed payment or a failure to start; never `confirmed`.
    assert script.count("payGuard.inFlight = false;") == 3
    assert "payGuard.confirmed = false" not in script
    assert "if (payGuard.confirmed) return;" in script.split("ondismiss: () => {")[1].split("},")[0]


def test_a_confirmed_payment_shuts_pay_for_the_life_of_the_page(client):
    """Every callback that touched Pay after a payment (a verify failure, a payment.failed that
    comes before a successful retry, a scripted click on the disabled button) is pinned here;
    the same paths are driven in a browser with a stubbed Razorpay."""
    script = client.get(f"/r/{demo_tokens()[0]}").text
    click = script.split('getElementById("pay").addEventListener("click"')[1]
    # The listener itself refuses a second order, so a dispatched click on a disabled button is inert.
    listener = click.split("const button = ")[0]
    assert "if (payGuard.inFlight || payGuard.confirmed) return;" in listener
    handler = click.split("handler: async (response) => {")[1].split('checkout.on("payment.failed"')[0]
    # The handler shuts the button and relabels it as soon as the payment is confirmed, before verify.
    for needle in ("payGuard.confirmed = true;", "button.disabled = true;", '"Payment received"'):
        assert handler.index(needle) < handler.index('postJSON("/api/verify-payment"'), needle
    assert handler.index("payGuard.confirmed = true;") < handler.index("button.disabled = true;")
    # Nothing after the confirmation puts the button or its Pay label back, verify failure included.
    assert "button.disabled = false" not in handler
    assert "originalText" not in handler
    # payment.failed returns first once confirmed, and is the only callback allowed to reopen Pay.
    failed = click.split('checkout.on("payment.failed"')[1].split("checkout.open()")[0]
    assert failed.index("if (payGuard.confirmed) return;") < failed.index("button.disabled = false;")
    assert failed.index("if (payGuard.confirmed) return;") < failed.index("payGuard.inFlight = false;")


def test_a_part_the_redraw_cannot_find_logs_and_reloads_instead_of_being_skipped(client):
    script = client.get(f"/r/{demo_tokens()[0]}").text
    # Each of the three lookups throws when its twin is missing; none returns quietly.
    assert """lacks('[data-sync="' + region.dataset.sync""" in script
    assert 'lacks("#" + door.id + " door")' in script
    assert 'lacks("#" + control.id + " control")' in script
    assert "if (!next) return;" not in script and "if (!twin) return;" not in script
    succeeded = script.split("async function succeeded(statusId, message) {")[1].split("return true;")[0]
    assert "console.error(" in succeeded and "location.reload();" in succeeded
    assert succeeded.index("console.error(") < succeeded.index("location.reload();")
    assert "Reload the page to see its current state" not in script


# ------------------------------------------------------- copy the script and the engine write


def test_the_evidence_checklist_is_shown_in_sentence_case_with_acronyms_kept():
    expected = {
        "GOODS_SERVICES": "Inspection report / Lorry receipt (LR) copy / Damage photos",
        "INVOICE_MISMATCH": "Purchase order (PO) rate copy / Pricing agreement sheet",
        "DUPLICATE": "Original settled invoice reference / Bank payment voucher",
        "TAX_GST": "GSTR-2B mismatch certificate / Form 26AS TDS credit entry",
        "ALREADY_PAID": "Bank statement copy / NEFT-RTGS UTR transaction voucher",
        "WRONG_RECIPIENT": "GSTIN certificate / Company entity verification document",
        "CONTRACTUAL": "Service level agreement (SLA) clause / Milestone sign-off certificate",
        "UNKNOWN": "Detailed written explanation and supporting invoices",
    }
    assert {c.value for c in server.DISPUTE_EVIDENCE_MAP} == set(expected), "a category has no expectation"
    for category, text in server.DISPUTE_EVIDENCE_MAP.items():
        assert server.evidence_label(text) == expected[category.value]
    assert server.evidence_label(None) == ""


def test_an_objection_shows_the_checklist_in_sentence_case_on_the_page_and_in_the_reply(client):
    token = _chaseable_tokens()[0]
    reason = "Short delivered against the PO, 40 units billed and 32 received."
    reply = client.post("/api/dispute", json={"token": token, "reason": reason}).json()
    # The API keeps the stored string; the page maps it where it is shown.
    assert reply["evidence_required"].startswith("Inspection Report / Lorry Receipt")
    assert reply["evidence_display"] == "Inspection report / Lorry receipt (LR) copy / Damage photos"
    note = _page(client, token).find(id="objection-note").get_text(" ", strip=True)
    assert "Documents asked for: Inspection report / Lorry receipt (LR) copy / Damage photos" in note
    assert "Lorry Receipt" not in note


def test_script_written_copy_follows_the_same_rules_as_the_server_copy(client):
    script = client.get(f"/r/{demo_tokens()[0]}").text
    assert "res.evidence_display" in script and "res.evidence_required" not in script
    for banned in ("•", "Initiating", "secure checkout", "...", '"[" +', '+ "]"', "Required documentation"):
        assert banned not in script, banned
    assert "Opening checkout" in script
    assert "Objection recorded. Category: " in script
    operator = client.get("/operator").text
    for banned in ("Updating status...", "Rejecting...", "approved & dispatched", "Copied!"):
        assert banned not in operator, banned
