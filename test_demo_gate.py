"""The demo gate: three pages redirect a visitor who has not seen the demo, nothing else does.

Every request here sets follow_redirects=False. The test client follows redirects by default, and
a gate that bounced everything to /demo would then pass any "returns 200" assertion.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.server import DEMO_DONE_COOKIE, GATED_PAGES, app, demo_tokens

OPERATOR_KEY = "demo-gate-operator-key"

# Ones a signed-out visitor must always reach. The demo itself, the debtor's page, every API
# route (each carries its own access check), health, and the static files the pages load.
NEVER_GATED = [
    "/",
    "/demo",
    "/health",
    "/favicon.ico",
    "/static/css/app.css",
    "/static/js/demo.js",
    "/api/results",
    "/api/operator/queue",
]


@pytest.fixture(autouse=True)
def operator_key(monkeypatch):
    monkeypatch.setenv("OPERATOR_API_KEY", OPERATOR_KEY)


def _get(path: str, **kwargs):
    return TestClient(app).get(path, follow_redirects=False, **kwargs)


@pytest.mark.parametrize("path", NEVER_GATED)
def test_a_page_outside_the_gate_is_reachable_without_the_cookie(path):
    response = _get(path)
    assert response.status_code == 200, (path, response.status_code, response.headers)


@pytest.mark.parametrize("suffix", ["", "?x=1", "?next=/app", "?key=not-the-key"])
def test_a_resolution_page_is_reachable_without_the_cookie(suffix):
    token = demo_tokens()[0]
    response = _get(f"/r/{token}{suffix}")
    assert response.status_code == 200
    assert "location" not in response.headers


# The two POSTs the demo makes. Neither sits behind the gate: a visitor presses them before they
# have the cookie, and the gate only ever answers GETs for the three pages.
@pytest.mark.parametrize("path", ["/api/demo/decision", "/demo/enter"])
def test_a_demo_post_is_not_gated_without_the_cookie(path):
    response = TestClient(app).post(path, follow_redirects=False)
    assert response.status_code in (200, 303), (path, response.status_code)
    # /demo/enter redirects to its fixed default, never back to the gate.
    assert response.headers.get("location", "/app") == "/app"


@pytest.mark.parametrize("path", GATED_PAGES)
def test_a_gated_page_redirects_to_the_demo_naming_itself(path):
    response = _get(path)
    assert response.status_code == 303
    assert response.headers["location"] == f"/demo?next={path}"


@pytest.mark.parametrize("path", GATED_PAGES)
def test_the_demo_cookie_opens_every_gated_page(path):
    response = TestClient(app, cookies={DEMO_DONE_COOKIE: "1"}).get(path, follow_redirects=False)
    assert response.status_code == 200


@pytest.mark.parametrize("value", ["", "0", "true", "yes", "11"])
def test_only_the_exact_cookie_value_counts(value):
    response = TestClient(app, cookies={DEMO_DONE_COOKIE: value}).get(
        "/app", follow_redirects=False
    )
    assert response.status_code == 303


@pytest.mark.parametrize("path", GATED_PAGES)
def test_a_verified_operator_key_opens_the_gated_pages_without_the_cookie(path):
    by_header = _get(path, headers={"X-Operator-Key": OPERATOR_KEY})
    by_query = _get(f"{path}?key={OPERATOR_KEY}")
    assert by_header.status_code == 200
    assert by_query.status_code == 200


@pytest.mark.parametrize("path", GATED_PAGES)
def test_a_wrong_operator_key_does_not_open_the_gate(path):
    assert _get(f"{path}?key=not-the-key").status_code == 303
    assert _get(path, headers={"X-Operator-Key": "not-the-key"}).status_code == 303


def test_the_redirect_carries_the_page_only_never_the_requests_own_query():
    response = _get("/results?seed=7&as_of=https://evil.example&key=not-the-key")
    assert response.status_code == 303
    assert response.headers["location"] == "/demo?next=/results"


def test_the_gate_answers_before_the_results_page_validates_its_parameters():
    # An unseen visitor is sent to the demo, not told about a parameter they never chose to set.
    assert _get("/results?as_of=invalid-date").status_code == 303
    seen = TestClient(app, cookies={DEMO_DONE_COOKIE: "1"})
    assert seen.get("/results?as_of=invalid-date", follow_redirects=False).status_code == 400


@pytest.mark.parametrize(
    "next_value",
    [
        "https://evil.example",
        "//evil.example",
        "/\\evil.example",
        "javascript:alert(1)",
        "/app\r\nSet-Cookie: x=1",
        "/app%0d%0aSet-Cookie:x=1",
        "/app/../../evil",
        "/operator?x=1",
    ],
)
def test_a_next_that_is_not_a_gated_page_never_becomes_a_redirect_target(next_value):
    client = TestClient(app)
    entered = client.post("/demo/enter", params={"next": next_value}, follow_redirects=False)
    assert entered.status_code == 303
    assert entered.headers["location"] == "/app"
    # A CRLF in next must not become a header: the only cookie set is the gate's own.
    assert [c for c in entered.headers.get_list("set-cookie") if "x=1" in c] == []
    shown = client.get("/demo", params={"next": next_value})
    assert shown.status_code == 200
    assert "evil" not in shown.text


def test_the_demo_hands_a_visitor_to_the_page_they_were_sent_from():
    client = TestClient(app)
    redirect = client.get("/operator", follow_redirects=False)
    assert redirect.headers["location"] == "/demo?next=/operator"

    page = client.get(redirect.headers["location"])
    assert page.status_code == 200
    assert 'action="/demo/enter?next=/operator"' in page.text

    entered = client.post("/demo/enter", params={"next": "/operator"}, follow_redirects=False)
    assert entered.status_code == 303
    assert entered.headers["location"] == "/operator"
    # The cookie jar now holds the cookie the response set, so the page opens.
    assert client.get("/operator", follow_redirects=False).status_code == 200
