import os
import unittest
from copy import deepcopy
from unittest.mock import patch

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from app import server
from app.envelope import Strategy
from app.server import DEMO_DONE_COOKIE, app


class TestResultsUIAndAPI(unittest.TestCase):
    def setUp(self):
        # The gated pages send a visitor who has not seen the demo to /demo.
        self.client = TestClient(app, cookies={DEMO_DONE_COOKIE: "1"})

    def test_get_api_results_structure_and_metrics(self):
        response = self.client.get("/api/results?seed=42")
        self.assertEqual(response.status_code, 200)
        data = response.json()

        # Verify top-level structure
        self.assertIn("seed", data)
        self.assertIn("as_of", data)
        self.assertIn("portfolio", data)
        self.assertIn("comparative_metrics", data)
        self.assertIn("strategy_distribution", data)
        self.assertIn("adjudication_matrix", data)

        # Verify portfolio metrics
        portfolio = data["portfolio"]
        self.assertEqual(portfolio["total_debtors"], 20)
        self.assertEqual(portfolio["total_invoices"], 70)
        self.assertIn("total_book_value_inr", portfolio)
        self.assertIn("total_collectible_inr", portfolio)

        # Verify strategy distribution deltas
        strat_dist = data["strategy_distribution"]
        self.assertIn("agent", strat_dist)
        self.assertIn("baseline", strat_dist)
        self.assertEqual(strat_dist["agent"].get("WAIT", 0), 2)
        self.assertEqual(strat_dist["baseline"].get("ESCALATE", 0), 20)

        # Verify 8-case adjudication matrix
        matrix = data["adjudication_matrix"]
        self.assertEqual(len(matrix), 8)
        first_case = matrix[0]
        self.assertIn("debtor_id", first_case)
        self.assertIn("debtor_name", first_case)
        self.assertIn("case_name", first_case)
        self.assertIn("baseline_action", first_case)
        self.assertIn("agent_action", first_case)
        self.assertIn("verdict", first_case)
        self.assertIn("drafted_copy_preview", first_case)

    def test_get_api_results_custom_seed_and_as_of(self):
        """A non-default benchmark parameter is a full experiment run, so it needs a key."""
        unauthenticated = self.client.get("/api/results?seed=42&as_of=2026-08-30")
        self.assertEqual(unauthenticated.status_code, 401)

        with patch.dict(os.environ, {"OPERATOR_API_KEY": "test-operator-key"}):
            response = self.client.get(
                "/api/results?seed=42&as_of=2026-08-30",
                headers={"X-Operator-Key": "test-operator-key"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["as_of"], "2026-08-30")

    def test_results_cache_is_bounded(self):
        """The cache key is caller-supplied, so it must not grow without limit."""
        from app.server import _RESULTS_CACHE, _RESULTS_CACHE_MAX

        with patch.dict(os.environ, {"OPERATOR_API_KEY": "test-operator-key"}):
            for seed in range(_RESULTS_CACHE_MAX + 3):
                res = self.client.get(
                    f"/api/results?seed={seed}",
                    headers={"X-Operator-Key": "test-operator-key"},
                )
                self.assertEqual(res.status_code, 200)
        self.assertLessEqual(len(_RESULTS_CACHE), _RESULTS_CACHE_MAX)

    def test_results_html_page_renders_cleanly(self):
        response = self.client.get("/results")
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/html", response.headers["content-type"])
        body = response.text
        self.assertIn("<h1>Agent against the calendar, seed 42</h1>", body)
        self.assertIn("<title>Agent against the calendar, seed 42 | PayUpPal</title>", body)
        self.assertIn("Portfolio and results", body)
        self.assertIn("Which move each side chose", body)
        self.assertIn("Eight hard cases", body)
        self.assertIn("Kaveri Textiles", body)
        self.assertIn("Silverline Interiors", body)
        self.assertIn('href="/operator"', body)

    def test_get_api_results_invalid_as_of_returns_400(self):
        response = self.client.get("/api/results?as_of=invalid-date")
        self.assertEqual(response.status_code, 400)
        self.assertIn("Invalid as_of date", response.json()["detail"])

    def test_results_page_invalid_as_of_returns_400(self):
        response = self.client.get("/results?as_of=invalid-date")
        self.assertEqual(response.status_code, 400)

    def test_results_page_forwards_operator_key(self):
        with patch.dict(os.environ, {"OPERATOR_API_KEY": "secret-op-123"}):
            response = self.client.get("/results?key=secret-op-123")
        self.assertEqual(response.status_code, 200)
        self.assertIn('href="/operator?key=secret-op-123"', response.text)
        self.assertIn('rel="noopener noreferrer"', response.text)

    def test_results_page_does_not_echo_an_unverified_key(self):
        """A supplied key that does not match is attacker-controlled text, not a credential."""
        with patch.dict(os.environ, {"OPERATOR_API_KEY": "secret-op-123"}):
            response = self.client.get("/results?key=not-the-key")
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("not-the-key", response.text)

    def test_results_api_does_not_pollute_production_audit_log(self):
        from app import audit
        initial_events_count = len(audit.read_all())
        response = self.client.get("/api/results?seed=42")
        self.assertEqual(response.status_code, 200)
        self.client.get("/results?seed=42")
        final_events_count = len(audit.read_all())
        self.assertEqual(initial_events_count, final_events_count)

    def test_mandate_webhook_invalid_failure_code_returns_422(self):
        with patch.dict(os.environ, {"OPERATOR_API_KEY": "test-operator-key"}):
            response = self.client.post(
                "/api/mandate/simulate-webhook",
                json={"mandate_id": "man_101", "failure_code": "NOT_A_CODE"},
                headers={"X-Operator-Key": "test-operator-key"},
            )
        self.assertEqual(response.status_code, 422)

    def test_live_llm_is_open_to_visitors_but_other_parameters_are_not(self):
        # live_llm is budgeted per visitor, so it no longer needs a key. With no model key
        # configured every decision is the stand-in, labelled offline.
        with patch.dict(os.environ, {"OPERATOR_API_KEY": "test-operator-key"}):
            res_api = self.client.get("/api/results?live_llm=true")
            self.assertEqual(res_api.status_code, 200)
            self.assertFalse(res_api.json()["is_live_llm"])
            page = self.client.get("/results?live_llm=true")
            self.assertEqual(page.status_code, 200)
            # Every decision was the stand-in, so the page must not wear the live badge.
            self.assertNotIn("Live LLM (Gemini)", page.text)
            # A non-default seed is still a full experiment on demand, so it still needs a key.
            self.assertEqual(self.client.get("/api/results?live_llm=true&seed=7").status_code, 401)


class TestResultsPageHonesty(unittest.TestCase):
    """What the page calls the agent, and what it lists, comes from the run, not from the template."""

    def setUp(self):
        self.client = TestClient(app, cookies={DEMO_DONE_COOKIE: "1"})

    def test_the_offline_page_never_calls_the_stand_in_an_ai(self):
        text = BeautifulSoup(self.client.get("/results").text, "html.parser").get_text(" ", strip=True)
        self.assertIn("Offline stand-in, not a model", text)
        self.assertIn("Agent (offline stand-in)", text)
        self.assertNotIn("AI agent", text)
        self.assertNotIn("AI recovery strategist", text)

    def test_every_agent_series_carries_the_same_label_as_the_run_plate(self):
        soup = BeautifulSoup(self.client.get("/results").text, "html.parser")
        legend = soup.select_one(".legend").get_text(" ", strip=True)
        self.assertIn("Agent (offline stand-in)", legend)
        head = soup.select_one(".matrix-table thead").get_text(" ", strip=True)
        self.assertIn("Agent (offline stand-in)", head)
        for meter in soup.select("meter.bar--agent"):
            self.assertTrue(meter["aria-label"].startswith("Agent (offline stand-in) "), meter["aria-label"])

    def test_a_live_run_is_labelled_live_and_a_mixed_one_says_so(self):
        for mode, expected in (("live", "Agent (live)"), ("mixed", "Agent (live and offline)")):
            data = deepcopy(server.get_results_data(seed=42))
            data["live_mode"] = mode
            data["provenance_summary"] = {"live": 5, "offline": 3, "offline_reasons": {}}
            with patch.object(server, "get_results_data", return_value=data):
                text = BeautifulSoup(self.client.get("/results").text, "html.parser").get_text(" ", strip=True)
            self.assertIn(expected, text)
            self.assertNotIn("Agent (offline stand-in)", text)

    def test_the_stat_cards_carry_a_title_and_a_figure_and_no_tag_plate(self):
        soup = BeautifulSoup(self.client.get("/results").text, "html.parser")
        cards = soup.select(".stat-card")
        self.assertEqual(len(cards), 6)
        for card in cards:
            self.assertIsNone(card.select_one(".plate"), card.get_text(" ", strip=True))
        self.assertNotIn("Empirically grounded", soup.get_text())
        # The one remaining plate in the section head is gone too.
        self.assertIsNone(soup.select_one("#portfolio-heading").parent.select_one(".plate"))

    def test_the_copy_is_plain_and_claims_nothing_the_run_does_not_back(self):
        soup = BeautifulSoup(self.client.get("/results").text, "html.parser")
        # A drafted subject is the product's own output, not this page's copy.
        for subject in soup.select(".draft-subject"):
            subject.decompose()
        text = soup.get_text(" ", strip=True)
        for phrase in (
            "headline benchmark",
            "deep causal",
            "True collectible",
            "naive",
            "indiscriminate",
            "Empirical",
            "counterfactual",
            "archetype",
            "adjudication",
            "aggressive",
            "humiliating",
            "abrasive",
            "intelligent",
            "seamless",
            "Strictly",
            "1.46L",  # a figure the template wrote by hand, not one the run computed
        ):
            self.assertNotIn(phrase, text, phrase)
        # "and", not an ampersand, anywhere a visitor reads it.
        self.assertNotIn(" & ", text)
        self.assertIn("The ledger is synthetic", text)

    def test_verdicts_and_archetypes_are_sentence_case(self):
        soup = BeautifulSoup(self.client.get("/results").text, "html.parser")
        verdicts = [plate.get_text(" ", strip=True) for plate in soup.select(".matrix-row-main td:nth-of-type(4) .plate")]
        self.assertIn("Agent wins", verdicts)
        self.assertNotIn("Agent Win", soup.get_text())
        text = soup.get_text(" ", strip=True)
        for title_case in ("TDS Deducted", "Off-Rail NEFT Payment", "Opt-Out Debtor", "Reliable Late Payer", "Mixed-State Account"):
            self.assertNotIn(title_case, text)
        for sentence_case in ("TDS deducted (Form 26AS reconciliation)", "Off-rail NEFT payment (UTR verification)"):
            self.assertIn(sentence_case, text)

    def test_a_case_that_does_not_reproduce_shows_its_reason_once(self):
        data = deepcopy(server.get_results_data(seed=42))
        data["adjudication_matrix"][0]["verdict"] = "N/A (case does not reproduce at this seed)"
        data["adjudication_matrix"][1]["verdict"] = None
        with patch.object(server, "get_results_data", return_value=data):
            soup = BeautifulSoup(self.client.get("/results").text, "html.parser")
        cells = [row.select("td")[3] for row in soup.select(".matrix-row-main")[:2]]
        self.assertEqual(cells[0].select_one(".plate").get_text(strip=True), "N/A")
        self.assertEqual(cells[0].get_text(" ", strip=True).count("does not reproduce"), 1)
        self.assertEqual(cells[1].select_one(".plate").get_text(strip=True), "Evaluated")

    def test_the_human_review_verdict_is_a_neutral_plate_not_lock_blue(self):
        soup = BeautifulSoup(self.client.get("/results").text, "html.parser")
        deferred = [
            plate
            for plate in soup.select(".matrix-row-main td:nth-of-type(4) .plate")
            if plate.get_text(strip=True).startswith("Agent defers")
        ]
        self.assertTrue(deferred)
        for plate in deferred:
            self.assertEqual(plate["class"], ["plate"])

    def test_the_strategy_bars_list_every_strategy_the_enum_defines(self):
        soup = BeautifulSoup(self.client.get("/results").text, "html.parser")
        listed = [plate["data-strategy"] for plate in soup.select(".strat-list [data-strategy]")]
        self.assertEqual(listed, [strategy.value for strategy in Strategy])
        self.assertIn(Strategy.NEGOTIATE_PARTIAL.value, listed)


if __name__ == "__main__":
    unittest.main()


