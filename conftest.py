"""Test-session defaults.

The unit suite is hermetic on purpose: it must not reach a network service, and it must
never touch whatever database the application happens to be configured with. Both became
live hazards once `app/store.py` started loading `.env` so that scripts could see
`DATABASE_URL` - from that point a populated `.env` silently routed every `audit.record`
in every test through a remote Postgres, which made the suite slow and, worse, pointed
destructive fixtures at production data.

`DATABASE_URL` is therefore cleared for the whole session. `test_store.py` opts back in
explicitly, against a throwaway database named by `STORE_TEST_DATABASE_URL`.
"""

import os

import pytest

# Without a cookie-signing secret `app.server` switches visitor live mode off. Set before
# any test module imports it; a test-only value, never a deployment's.
os.environ.setdefault("VISITOR_COOKIE_SECRET", "test-only-visitor-cookie-secret-not-for-deploys")


@pytest.fixture(autouse=True, scope="session")
def _force_file_backend() -> None:
    os.environ.pop("DATABASE_URL", None)


@pytest.fixture(autouse=True)
def _no_real_model_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may reach Gemini, even on a machine whose .env holds a real GOOGLE_API_KEY.

    Tests that exercise the model path install a fake client over this one. Raised as a
    RuntimeError, the same failure a missing key produces, so the strategist's fallback
    path behaves exactly as it does without a key.
    """
    from app import llm

    def _refuse() -> None:
        raise RuntimeError("the test suite must not reach a real model; install a fake client")

    monkeypatch.setattr(llm, "_get_client", _refuse)
