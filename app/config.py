"""Environment configuration.

Razorpay credentials are required at import because nothing in this service works
without them. The webhook secret and the model key are checked at their point of use
instead, so the checkout path stays runnable before those are provisioned.
"""

import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent

load_dotenv(PROJECT_ROOT / ".env")


def _required(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is not set. Copy .env.example to .env and fill it in.")
    return value


RAZORPAY_KEY_ID = _required("RAZORPAY_KEY_ID")
RAZORPAY_KEY_SECRET = _required("RAZORPAY_KEY_SECRET")

# Deferred: set in the Razorpay dashboard, not derivable from the key pair.
RAZORPAY_WEBHOOK_SECRET = os.getenv("RAZORPAY_WEBHOOK_SECRET", "").strip()

GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY", "").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "gemini-3.6-flash").strip()

# Measured Aug 26, structured-output calls against this key:
#   gemini-3.7-flash  0/8 succeeded, every call 504 DEADLINE_EXCEEDED. A 120s timeout
#                     also 504'd at 122s, so it is unavailable rather than slow.
#   gemini-3.6-flash  3/3 succeeded, median 7.4s   <- primary
#   gemini-3.5-flash  3/3 succeeded, median 6.5s
#   gemini-flash-latest  answered, then 503'd once under load
#
# Observed Aug 27 during the Day 2 decision batch (audit/events.jsonl, 17 failovers and
# one exhaustion): the primary gemini-3.6-flash served ZERO calls, returning 429 or 504
# on every attempt, and gemini-3.5-flash-lite served roughly half the decisions. So the
# Aug 26 medians above describe a quieter key than the one in use.
#
# NOT YET MEASURED: gemini-3.5-flash-lite and gemini-3.1-flash-lite. They were added for
# 503 capacity headroom, but the "all models that answered returned the same verdict"
# parity check was only ever run across the 3.7/3.6/3.5 tier, never against the lite tier.
# A lite model is materially weaker, so until that parity is re-measured, treat any number
# produced while a lite model was serving as provisional. Re-measure before the demo.
#
# gemini-flash-latest stays last on purpose: it is the only floating alias in the chain,
# so it is the one entry that survives a pinned version being retired.
LLM_FALLBACK_MODELS = [
    name.strip()
    for name in os.getenv(
        "LLM_FALLBACK_MODELS",
        "gemini-3.5-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-flash-latest",
    ).split(",")
    if name.strip()
]

# Milliseconds, per attempt. Measured: the SDK default can hang for minutes on a 503.
# The model chain is the redundancy, so a single attempt that fails fast beats a slow
# in-place retry.
LLM_TIMEOUT_MS = int(os.getenv("LLM_TIMEOUT_MS", "20000"))

PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/")


# ------------------------------------------------------------------ live-model spend
#
# A visitor without an operator key may ask for live decisions, and each one is a billed
# model call. Money is kept in integer micro-USD throughout: one USD per million tokens is
# exactly one micro-USD per token, so the price table below reads as micro-USD per token.

MICRO_USD_PER_USD = 1_000_000


def _usd_micro(name: str, default: str) -> int:
    """A non-negative USD amount from the environment, as integer micro-USD.

    Fails at import on garbage: a budget that silently parsed to zero would turn live
    calls off, and one that parsed to infinity would turn the cap off.
    """
    raw = os.getenv(name, default).strip()
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise RuntimeError(f"{name}={raw!r} is not a USD amount") from exc
    if not value.is_finite() or value < 0:
        raise RuntimeError(f"{name}={raw!r} must be a finite, non-negative USD amount")
    return int(value * MICRO_USD_PER_USD)


# Per-visitor lifetime cap, keyed on the signed visitor cookie.
LIVE_LLM_VISITOR_BUDGET_MICRO_USD = _usd_micro("LIVE_LLM_VISITOR_BUDGET_USD", "0.15")
# Across every visitor, per UTC day. Clearing cookies mints a fresh visitor budget, so this
# is the cap that actually bounds the bill.
LIVE_LLM_DAILY_BUDGET_MICRO_USD = _usd_micro("LIVE_LLM_DAILY_BUDGET_USD", "1.00")
# Bounds a budgeted call's output. Thinking tokens count against max_output_tokens and are
# billed at the output rate (https://ai.google.dev/gemini-api/docs/thinking, read
# 2026-12-05), so without this ceiling no reservation would be a worst case.
LIVE_LLM_MAX_OUTPUT_TOKENS = int(os.getenv("LIVE_LLM_MAX_OUTPUT_TOKENS", "8192"))


# How many audit events a reader without the operator key may export: the newest ones.
# The log only grows, and the key holder keeps the full export; an anonymous request must
# not be able to make the server read and redact all of it.
VISITOR_EXPORT_MAX_EVENTS = 500

# Wall-clock budget for one live run, in seconds. vercel.json gives the function
# maxDuration 60; a visitor run is ~20 sequential calls at ~7 s each, so without this the
# platform kills the request, the paid answers are thrown away and the visitor sees a 504.
# No model attempt starts unless its own timeout (LLM_TIMEOUT_MS) would expire before this
# deadline, so the run ends with headroom under maxDuration for the rest of the request.
LIVE_LLM_RUN_DEADLINE_SECONDS = float(os.getenv("LIVE_LLM_RUN_DEADLINE_SECONDS", "45"))
if LIVE_LLM_RUN_DEADLINE_SECONDS <= 0:
    raise RuntimeError("LIVE_LLM_RUN_DEADLINE_SECONDS must be positive")


def ephemeral_budget_allowed() -> bool:
    """Whether visitor live calls may be charged to an in-process spend ledger.

    Off by default. Without `DATABASE_URL` the ledger lives in process memory, so on
    serverless every instance and every cold start would get its own fresh daily cap: the
    backstop would scale with instance count instead of bounding the bill. Local
    development and the test suite opt in with LIVE_LLM_ALLOW_EPHEMERAL_BUDGET=1. Read at
    call time, like DATABASE_URL.
    """
    return os.getenv("LIVE_LLM_ALLOW_EPHEMERAL_BUDGET", "").strip() == "1"
if LIVE_LLM_MAX_OUTPUT_TOKENS <= 0:
    raise RuntimeError("LIVE_LLM_MAX_OUTPUT_TOKENS must be positive")

# (input, output) USD per 1M tokens, paid tier, standard (non-batch) requests.
# Source: https://ai.google.dev/gemini-api/docs/pricing (served from
# aistudio.google.com/docs/pricing), read 2026-12-05.
#   gemini-3.6-flash       $0.75 / $3.75 through 2026-12-31, $1.50 / $7.50 from 2027-01-01.
#                          The 2027 price is used now: under-counting for 26 days is the
#                          failure a cap cannot have, over-counting only ends live calls early.
#   gemini-3.5-flash-lite  $0.30 / $2.50
#   gemini-3.1-flash-lite  $0.25 / $1.50
# NOT on the page on that date, so priced at the highest verified rate:
#   gemini-3.5-flash       no pricing section exists for it any more.
#   gemini-flash-latest    a floating alias with no price of its own.
# Any model named through LLM_MODEL / LLM_FALLBACK_MODELS that is not listed here also falls
# back to the highest verified rate.
MODEL_PRICES_USD_PER_MTOK: dict[str, tuple[Decimal, Decimal]] = {
    "gemini-3.6-flash": (Decimal("1.50"), Decimal("7.50")),
    "gemini-3.5-flash-lite": (Decimal("0.30"), Decimal("2.50")),
    "gemini-3.1-flash-lite": (Decimal("0.25"), Decimal("1.50")),
}
UNVERIFIED_MODEL_PRICE_USD_PER_MTOK: tuple[Decimal, Decimal] = (
    max(price[0] for price in MODEL_PRICES_USD_PER_MTOK.values()),
    max(price[1] for price in MODEL_PRICES_USD_PER_MTOK.values()),
)


def model_price(model: str) -> tuple[Decimal, Decimal]:
    """(input, output) micro-USD per token for `model`, the highest verified rate if unknown."""
    return MODEL_PRICES_USD_PER_MTOK.get(model, UNVERIFIED_MODEL_PRICE_USD_PER_MTOK)


# The whole book is Indian receivables, so a business day here is an IST day. Pinned rather
# than taken from the host clock: a server in UTC would call everything between 00:00 and
# 05:30 IST yesterday, which is exactly the drift that once made a contact look a day older
# than it was and lifted a cooldown early. Both the audit fold and the promise endpoint read
# their "today" from here so the two cannot disagree.
BUSINESS_TZ = timezone(timedelta(hours=5, minutes=30))


def business_today() -> date:
    """Today, as the business reckons it."""
    return datetime.now(BUSINESS_TZ).date()
