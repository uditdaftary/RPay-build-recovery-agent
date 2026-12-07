"""The home page: every figure is computed, and the markup carries what the script reads.

Two kinds of failure are guarded here that a rendered page hides. The first is a page that
says something the code no longer does (a lock, a lever, a benchmark figure), so the data is
recomputed independently and compared. The second is a script and a template that stopped
agreeing on a name, which renders fine and then does nothing, so the names `home.js` reads
are checked against the markup the server sends.
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from app import audit, home
from app.baseline import run_baseline_batch
from app.envelope import NO_HISTORY, Strategy, evaluate_envelope
from app.ledger import InvoiceState, agent_view, generate
from app.server import DEFAULT_RESULTS_AS_OF, DEFAULT_RESULTS_SEED, INVOICES, app, get_results_data
from run_ablation import load_runs, score_run
from run_experiment import isolated_audit_log

ROOT = Path(__file__).parent
STATIC = ROOT / "app" / "static"
HOME_JS = STATIC / "js" / "home.js"


@pytest.fixture(scope="module")
def context() -> dict:
    return home.home_context()


@pytest.fixture(scope="module")
def page() -> BeautifulSoup:
    response = TestClient(app).get("/")
    assert response.status_code == 200
    return BeautifulSoup(response.text, "html.parser")


def featured_envelope():
    ledger = generate(seed=home.SEED)
    debtor = next(d for d in ledger["debtors"] if d["debtor_id"] == home.FEATURED_DEBTOR_ID)
    merchant = next(m for m in ledger["merchants"] if m["merchant_id"] == debtor["merchant_id"])
    invoices = [i for i in ledger["invoices"] if i["debtor_id"] == debtor["debtor_id"]]
    return evaluate_envelope(agent_view(debtor), invoices, merchant, history=NO_HISTORY)


# ---- The data is the code's, not the page's -----------------------------------------


def test_the_published_run_is_the_one_results_serves():
    assert (home.SEED, home.AS_OF) == (DEFAULT_RESULTS_SEED, DEFAULT_RESULTS_AS_OF)


def test_the_eight_levers_are_every_strategy_exactly_once():
    assert sorted(home.LEVER_ORDER) == sorted(Strategy)


def test_locked_levers_are_exactly_what_the_envelope_excludes(context):
    envelope = featured_envelope()
    locked = {lever["strategy"] for lever in context["levers"] if lever["locked"]}
    assert locked == {strategy.value for strategy in envelope.excluded_reasons}
    assert context["locked_count"] == len(envelope.excluded_reasons) == 5
    for lever in context["levers"]:
        if lever["locked"]:
            reason = envelope.excluded_reasons[Strategy(lever["strategy"])]
            assert len(lever["grounds"]) == len(reason.split("; also "))


def test_the_thrown_lever_is_the_decision_and_is_a_free_one(context):
    chosen = [lever for lever in context["levers"] if lever["chosen"]]
    assert len(chosen) == 1
    assert not chosen[0]["locked"]
    assert chosen[0]["strategy"] == context["decision"]["strategy"]

    # The same decision `/results` serves for this debtor, not a second opinion.
    served = get_results_data(DEFAULT_RESULTS_SEED, DEFAULT_RESULTS_AS_OF)
    row = next(r for r in served["decision_provenance"] if r["debtor_id"] == home.FEATURED_DEBTOR_ID)
    assert row["strategy"] == chosen[0]["strategy"]
    assert row["live"] is False


def test_the_route_ends_at_the_decisions_invoice(context):
    invoice_id = context["debtor"]["invoice_id"]
    assert context["decision"]["resolution_path"] == f"/r/{invoice_id}"
    assert invoice_id in INVOICES


def test_every_lock_on_the_book_has_a_short_plate_label(caplog):
    """A new envelope rule must not reach the page as a clipped sentence."""
    ledger = generate(seed=home.SEED)
    merchants = {m["merchant_id"]: m for m in ledger["merchants"]}
    with caplog.at_level(logging.WARNING, logger="app.home"):
        for debtor in ledger["debtors"]:
            invoices = [i for i in ledger["invoices"] if i["debtor_id"] == debtor["debtor_id"]]
            if not invoices:
                continue
            envelope = evaluate_envelope(
                agent_view(debtor), invoices, merchants[debtor["merchant_id"]], history=NO_HISTORY
            )
            for reason in envelope.excluded_reasons.values():
                home.split_grounds(reason)
    assert "no short guardrail label" not in caplog.text


def test_offline_figures_equal_what_results_serves(context):
    served = get_results_data(DEFAULT_RESULTS_SEED, DEFAULT_RESULTS_AS_OF)
    metrics = served["comparative_metrics"]
    offline = context["offline"]
    assert offline["agent_distribution"] == metrics["agent_distribution"]
    assert offline["calendar_distribution"] == metrics["baseline_distribution"]
    assert offline["agent_touches"] == metrics["agent_touches"]
    assert offline["calendar_touches"] == metrics["baseline_touches"]
    assert offline["debtors"] == served["portfolio"]["total_debtors"]
    verdicts = [row["verdict"] for row in served["adjudication_matrix"]]
    assert offline["matrix_total"] == len(verdicts)
    assert offline["matrix_agent_wins"] == sum(v.startswith("Agent wins") for v in verdicts)


def test_the_tally_bars_are_meters_carrying_the_counts(page, context):
    """The bars are native meters, not inline widths, and each names its count for a screen reader."""
    offline = context["offline"]
    meters = page.select(".tally__bar")
    assert len(meters) == 2 * len(context["levers"])
    assert all(meter.name == "meter" and meter.get("style") is None for meter in meters)
    served = [int(meter["value"]) for meter in meters]
    expected = [
        offline[f"{who}_distribution"].get(lever["strategy"], 0)
        for lever in context["levers"]
        for who in ("calendar", "agent")
    ]
    assert served == expected
    assert all(int(meter["max"]) == offline["debtors"] for meter in meters)
    assert all(f"{meter['value']} of {offline['debtors']} debtors" in meter["aria-label"] for meter in meters)


def test_the_calendar_claims_hold_on_the_seeded_book(context):
    """The problem copy names four kinds of buyer and says every oldest invoice is past day 30."""
    ledger = generate(seed=home.SEED)
    states = {str(i["state"]) for i in ledger["invoices"]}
    assert {InvoiceState.TDS_UNDERPAID, InvoiceState.PAID_OFF_RAIL, InvoiceState.DISPUTED} <= states
    assert any(d["opted_out"] for d in ledger["debtors"])
    calendar = run_baseline_batch(ledger)
    assert all(d.days_overdue > 30 for d in calendar)
    assert context["offline"]["oldest_invoice_past_day_30"] == len(calendar)


def test_the_board_pairs_every_debtor_with_both_policies(context):
    board = context["board"]
    assert len(board) == context["offline"]["debtors"] == 20
    assert {row["calendar"] for row in board} == {"ESCALATE"}
    assert sum(row["agent"] == "ESCALATE" for row in board) == context["offline"]["agent_distribution"].get("ESCALATE", 0)


def test_the_live_figures_are_the_saved_runs():
    """`LIVE_EVIDENCE` is typed in, because `runs/` is not in the deployment bundle. It is
    held here to the saved runs with the ablation's own scorer."""
    evidence = home.LIVE_EVIDENCE
    runs = load_runs()

    captured = next(r for r in runs if r["tag"] == "captured")
    calendar_ids = {d["debtor_id"] for d in _captured_baseline() if d["strategy"] == "ESCALATE"}
    sent = {d["debtor_id"] for d in captured["decisions"] if d["strategy"] == "ESCALATE"}
    assert evidence["captured"]["calendar_notices"] == len(calendar_ids)
    assert evidence["captured"]["withheld"] == len(calendar_ids - sent)

    first = [r for r in runs if r["tag"] == ""]
    totals: dict[str, dict[str, int]] = {}
    with isolated_audit_log():
        for seed in evidence["ablation"]["seeds"]:
            ledger = generate(seed=seed)
            calendar_ids = {d.debtor_id for d in run_baseline_batch(ledger) if d.strategy == Strategy.ESCALATE}
            for run in (r for r in first if r["seed"] == seed):
                score = score_run(run, ledger, calendar_ids)
                total = totals.setdefault(run["arm"], dict.fromkeys(
                    ("notices", "sent", "withheld", "protected", "correct", "labelled", "decisions", "handoffs", "late_payers", "late_payers_waited"), 0))
                total["notices"] += len(calendar_ids)
                total["sent"] += score["sent"]
                total["withheld"] += score["withheld"]
                total["protected"] += score["protected_sent"]
                total["correct"] += score["correct"]
                total["labelled"] += score["labelled"]
                total["decisions"] += score["n"]
                total["handoffs"] += score["distribution"].get("HUMAN_HANDOFF", 0)
                late = score["by_archetype"].get("reliable_late_payer", [0, 0])
                total["late_payers_waited"] += late[0]
                total["late_payers"] += late[1]

    ablation = evidence["ablation"]
    live, envelope, calendar = totals["live"], totals["envelope"], totals["calendar"]
    assert ablation["calendar_notices"] == live["notices"] == calendar["sent"]
    assert ablation["live_withheld"] == live["withheld"]
    assert ablation["live_sent"] == live["sent"]
    assert ablation["envelope_withheld"] == envelope["withheld"]
    assert ablation["envelope_sent"] == envelope["sent"]
    assert ablation["live_protected_sent"] == live["protected"]
    assert ablation["envelope_protected_sent"] == envelope["protected"]
    assert ablation["calendar_protected_sent"] == calendar["protected"]
    assert ablation["labelled"] == live["labelled"]
    assert ablation["live_labelled_correct"] == live["correct"]
    assert ablation["debtors"] == live["decisions"] == ablation["model_decisions"]
    assert ablation["handoffs_chosen"] == live["handoffs"]
    assert ablation["reliable_late_payers"] == live["late_payers"]
    assert ablation["reliable_late_payers_waited"] == live["late_payers_waited"]

    ledger = generate(seed=2026)
    with isolated_audit_log():
        calendar_ids = {d.debtor_id for d in run_baseline_batch(ledger) if d.strategy == Strategy.ESCALATE}
        by_tag = {
            r["tag"]: score_run(r, ledger, calendar_ids)["sent"]
            for r in runs
            if r["seed"] == 2026 and r["arm"] == "live"
        }
    assert (by_tag["captured"], by_tag[""], by_tag["repeat"]) == ablation["notices_by_run"]


def _captured_baseline() -> list[dict]:
    import json

    payload = json.loads((ROOT / "runs" / "seed2026_live.json").read_text(encoding="utf-8"))
    return payload["baseline_decisions"]


# ---- The page ------------------------------------------------------------------------


def test_the_page_draws_eight_levers_and_states_each_one(page, context):
    levers = page.select("button.lever")
    assert len(levers) == 8
    for button, expected in zip(levers, context["levers"], strict=True):
        assert button["data-lever"] == expected["strategy"]
        if expected["locked"]:
            # aria-disabled, never disabled: a locked lever stays pullable to explain itself.
            assert button["aria-disabled"] == "true"
            assert not button.has_attr("disabled")
            assert "aria-pressed" not in button.attrs
        else:
            # The agent's lever is rendered pulled; every other free lever rests.
            assert button["aria-pressed"] == ("true" if expected["chosen"] else "false")
        described = page.find(id=button["aria-describedby"])
        assert described is not None and described.get_text(strip=True)
    assert len(page.select("button.lever[data-chosen]")) == 1


def test_the_page_opens_on_the_decision(page, context):
    """The strategist's lever is thrown on load and the route is lit, with no script needed."""
    chosen = context["decision"]["strategy"]
    thrown = [li for li in page.select("li.levers__item") if li["data-pull"] == "thrown"]
    assert [li["data-lever-item"] for li in thrown] == [chosen]
    assert all(li["data-pull"] == "rest" for li in page.select("li.levers__item") if li not in thrown)
    assert "is-current" in thrown[0]["class"]

    button = thrown[0].select_one("button.lever")
    assert button.has_attr("data-chosen") and button["aria-pressed"] == "true"
    assert "threw" in page.find(id=button["aria-describedby"]).get_text(strip=True)
    assert "is-routed" in page.select_one("#frame")["class"]

    # The caption, computed: which lever, and how many were locked.
    verdict = page.select_one(".frame__verdict").get_text(" ", strip=True)
    label = page.select_one(f'li[data-lever-item="{chosen}"] .lever__name').get_text(strip=True)
    assert f"The agent threw {label}." in verdict
    assert f"{context['locked_count']} of 8 levers are locked" in verdict

    # The readout opens on the thrown detail, with the strategist's own reasoning.
    readout = page.select_one("#readout").get_text(" ", strip=True)
    assert "Thrown" in readout and context["decision"]["reasoning"] in readout


def test_a_locked_levers_state_lists_each_guardrail_once(page, context):
    """A comma inside a label made three guardrails read as four to a screen reader."""
    escalate = next(lever for lever in context["levers"] if lever["strategy"] == "ESCALATE")
    text = page.find(id="lever-7-state").get_text(strip=True)
    listing = text.split(": ", 1)[1].rsplit(". Press", 1)[0]
    assert listing.split("; ") == [g["label"] for g in escalate["grounds"]]
    assert not any("," in ground["label"] for ground in escalate["grounds"])


def test_the_story_stage_is_inert_and_its_text_stays_available(page):
    stage = page.select_one(".story__stage")
    assert stage.has_attr("inert")
    assert not stage.select("a, button, input, [tabindex]"), "an inert stage must hold nothing focusable"
    # The inline panels carry the same case file for assistive technology, so CSS must clip
    # them on wide screens rather than remove them.
    css = (STATIC / "css" / "home.css").read_text(encoding="utf-8")
    hidden_rule = re.search(r"\.step\s*>\s*\.step__panel\s*\{[^}]*\}", css).group(0)
    assert "display: none" not in hidden_rule and "clip:" in hidden_rule
    panels = page.select(".step__panel")
    assert len(panels) == 4 and all(panel.get_text(strip=True) for panel in panels)


def test_both_calls_to_action_go_where_the_brief_says(page):
    hero = page.select_one("section.hero")
    assert hero.find("a", href="/demo", string="Run the demo")
    assert hero.find("a", href="/app", string="Open the app")


def test_the_offline_label_and_the_synthetic_ledger_are_stated(page):
    text = page.get_text(" ", strip=True)
    assert "Offline, seed 42, synthetic ledger" in text
    assert "Curated demo invoices" not in text
    assert not page.select("table.table th[scope=col]:-soup-contains('Invoice ID')")


def test_live_and_offline_figures_never_share_a_block(page, context):
    offline = page.find(id="offline-title").find_parent("article").get_text(" ", strip=True)
    live = page.find(id="live-title").find_parent("article").get_text(" ", strip=True)
    ablation = context["live"]["ablation"]
    assert f"{ablation['live_withheld']} of {ablation['calendar_notices']}" in live
    assert f"{ablation['live_withheld']} of {ablation['calendar_notices']}" not in offline
    assert "Offline" in offline and "Live" in live
    # The agent's losses are stated on both sides.
    assert offline.count("falls short") == 1 and live.count("falls short") == 1


def test_the_route_link_resolves(page):
    href = page.select_one("#track-out")["href"]
    assert href.startswith("/r/")
    assert TestClient(app).get(href).status_code == 200


def test_serving_the_page_does_not_write_the_real_audit_log():
    """A visitor to `/` must not append `decision.made` rows to the shared log."""
    home._compute.cache_clear()
    before = len(audit.read_all())
    assert TestClient(app).get("/").status_code == 200
    assert len(audit.read_all()) == before


# ---- Script and markup agree -----------------------------------------------------------


def test_every_name_home_js_reads_is_in_the_markup(page):
    script = HOME_JS.read_text(encoding="utf-8")
    html = str(page)
    for attribute in sorted(set(re.findall(r"data-[a-z][a-z-]*", script))):
        assert attribute in html, f"home.js reads {attribute} but the page never sends it"
    for element_id in sorted(set(re.findall(r'getElementById\("([^"]+)"\)', script))):
        assert page.find(id=element_id) is not None, f"home.js reads #{element_id}"
    for selector in sorted(set(re.findall(r'querySelector(?:All)?\("(\.[a-z_-]+)"\)', script))):
        assert page.select(selector), f"home.js reads {selector} but no element matches"


def test_home_js_is_valid_javascript():
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    result = subprocess.run([node, "--check", str(HOME_JS)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr


def test_no_video_is_fetched_before_the_first_scroll():
    """The poster is the first frame; the hero clip is 2.7 MB and waits for a scroll."""
    script = HOME_JS.read_text(encoding="utf-8")
    body = script.split("function syncVideos()", 1)[1].split("}", 1)[0]
    assert "addVideo" not in body
    assert "scrolled > 0" in script


def test_nothing_on_the_page_plays_or_loops_a_video(page):
    assert not page.find("video"), "videos are added by script, never served in the markup"
    script = HOME_JS.read_text(encoding="utf-8")
    assert ".play(" not in script and ".loop" not in script and "autoplay" not in script.lower()


# ---- Video assets ------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["cabin", "interlock", "route"])
def test_each_backdrop_has_a_poster_and_a_video_served_with_ranges(name, page):
    client = TestClient(app)
    poster = f"/static/video/{name}-poster.jpg"
    assert client.get(poster).status_code == 200
    assert page.select_one(f'[data-backdrop="{name}"] img.backdrop__poster')["src"] == poster
    ranged = client.get(f"/static/video/{name}.mp4", headers={"Range": "bytes=0-1"})
    assert ranged.status_code == 206
    assert ranged.headers["content-type"] == "video/mp4"


def test_the_posters_are_decorative(page):
    for backdrop in page.select("[data-backdrop]"):
        assert backdrop["aria-hidden"] == "true"
        assert backdrop.find("img")["alt"] == ""


def test_provenance_states_how_the_video_was_made_and_names_nothing_else():
    """Exact text, so a later edit cannot add a path or a file name to a public repository."""
    text = (STATIC / "video" / "PROVENANCE.md").read_text(encoding="utf-8")
    assert text.strip().splitlines() == [
        "# Video provenance",
        "",
        "Generated with Google Veo by the owner, 2026-12-05; cropped to remove the visible "
        "watermark, scaled back to 1280x720, audio stripped, H.264 re-encoded for scrubbing.",
    ]
