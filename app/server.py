"""HTTP surface for the recovery agent.

Three things live here:

  1. The debtor resolution page. Every outbound message links here rather than to a bare
     payment link, because the debtor needs three doors, not one: pay, promise a date, or
     raise a dispute. Structured outcomes beat parsing free text out of replies.
  2. The Razorpay checkout endpoints (create order, verify callback signature).
  3. The webhook, which is the system of record for settlement.

On (3): the /api/verify-payment response tells the *browser* the payment worked. The
webhook is what tells the *system*, and it is the only one that arrives when the debtor
closes the tab mid-redirect. Suppression therefore hangs off the webhook alone.
"""

import contextvars
import functools
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import threading
from collections import Counter, OrderedDict
from collections.abc import Callable, Iterator, MutableMapping
from contextlib import AbstractContextManager
from copy import deepcopy
from datetime import date, timedelta
from typing import Any
from urllib.parse import quote

import razorpay
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, field_validator

from app import audit, config, contacts, demo, home, llm, razorpay_gateway, replay, sandbox, store
from app.config import PROJECT_ROOT, business_today
from app.contact_history import MAX_PROMISE_WINDOWS_WITHOUT_SETTLEMENT
from app.disputes import (
    DisputeCategory,
    classify_dispute_reason,
    recompute_statutory_dates_on_dispute,
)
from app.envelope import Strategy
from app.ledger import InvoiceState, format_inr, generate
from app.ledger import balance_paise as _balance_paise
from app.mandate import (
    MandateFailureCode,
    plan_mandate_retries,
)
from app.messages import draft_message_for_decision
from app.operator import (
    approve_review_item,
    export_audit_events,
    get_review_queue,
    is_kill_switch_active,
    reject_review_item,
    review_queue_count,
    review_queue_window,
    set_kill_switch,
)
from app.strategist import POLICY_RULE
from run_experiment import _deterministic_mock_llm, isolated_audit_log, run_experiment

DISPUTE_EVIDENCE_MAP: dict[DisputeCategory, str] = {
    DisputeCategory.GOODS_SERVICES: "Inspection Report / Lorry Receipt (LR) Copy / Damage Photos",
    DisputeCategory.INVOICE_MISMATCH: "Purchase Order (PO) Rate Copy / Pricing Agreement Sheet",
    DisputeCategory.DUPLICATE: "Original Settled Invoice Reference / Bank Payment Voucher",
    DisputeCategory.TAX_GST: "GSTR-2B Mismatch Certificate / Form 26AS TDS Credit Entry",
    DisputeCategory.ALREADY_PAID: "Bank Statement Copy / NEFT-RTGS UTR Transaction Voucher",
    DisputeCategory.WRONG_RECIPIENT: "GSTIN Certificate / Company Entity Verification Document",
    DisputeCategory.CONTRACTUAL: "Service Level Agreement (SLA) Clause / Milestone Sign-off Certificate",
    DisputeCategory.UNKNOWN: "Detailed Written Explanation & Supporting Invoices",
}


logger = logging.getLogger(__name__)

app = FastAPI(title="PayUpPal")


# ---------------------------------------------------------------------------
# Visitor identity
# ---------------------------------------------------------------------------
#
# Anyone with the link may ask for live model decisions, capped per visitor. The cap is
# charged to a random id in an HMAC-signed cookie. Its own secret, not the operator key or
# a Razorpay secret: one secret, one purpose, and rotating the operator key must not reset
# every visitor's budget. A cookie that fails verification is treated as no cookie, so a
# forged or edited id buys nothing but a fresh visitor - which the daily cap still bounds.

VISITOR_COOKIE = "payuppal_visitor"
VISITOR_COOKIE_MAX_AGE = 60 * 60 * 24 * 365
_VISITOR_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{22,64}")
_SIGNATURE_PATTERN = re.compile(r"[0-9a-f]{64}")


def _visitor_cookie_secret() -> bytes | None:
    """The cookie-signing secret, or None with visitor live mode switched off.

    Not fatal. This module is also checkout, the resolution page and the Razorpay webhook,
    which is the system of record for settlement, and a missing visitor-mode secret must
    not take those down. Without it no visitor can be identified, so no visitor budget can
    be charged and every visitor live run is served by the stand-in.
    """
    secret = os.getenv("VISITOR_COOKIE_SECRET", "").strip()
    if len(secret) < 32:
        logger.error(
            "VISITOR_COOKIE_SECRET is unset or shorter than 32 characters, so visitor live "
            "mode is OFF: visitors get the deterministic stand-in. Everything else keeps "
            "working. Generate one with "
            "`python -c \"import secrets; print(secrets.token_urlsafe(48))\"`."
        )
        return None
    return secret.encode("utf-8")


_VISITOR_SECRET = _visitor_cookie_secret()

if not llm.durable_ledger_available():
    # Once, at startup: every visitor live call would otherwise log its own refusal.
    logger.warning(
        "visitor live mode is OFF: DATABASE_URL is unset, so the spend ledger would be "
        "per-process and the daily cap would not be global. Set DATABASE_URL, or set "
        "LIVE_LLM_ALLOW_EPHEMERAL_BUDGET=1 for local development."
    )


def _visitor_signature(visitor_id: str) -> str:
    assert _VISITOR_SECRET is not None, "callers check the secret first"
    return hmac.new(_VISITOR_SECRET, visitor_id.encode("utf-8"), hashlib.sha256).hexdigest()


def verified_visitor_id(cookie: str | None) -> str | None:
    """The visitor id inside a cookie this server signed, or None."""
    if _VISITOR_SECRET is None or not cookie or len(cookie) > 160:
        return None
    visitor_id, _, signature = cookie.rpartition(".")
    if not _VISITOR_ID_PATTERN.fullmatch(visitor_id) or not _SIGNATURE_PATTERN.fullmatch(signature):
        return None
    if not hmac.compare_digest(signature, _visitor_signature(visitor_id)):
        return None
    return visitor_id


def _is_https(request: Request) -> bool:
    forwarded = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


@app.middleware("http")
async def visitor_identity(request: Request, call_next):  # type: ignore[no-untyped-def]
    """Identify the visitor and put the request in their sandbox scope.

    An operator (verified key) runs in shared scope and reads and writes the real state. Any
    other request is a visitor and runs in `sandbox.Visitor(visitor_id)`, which the invoice
    helpers read for themselves; see `app.sandbox`. With no cookie secret the visitor has no
    id, so their door writes are refused rather than falling through to shared state.
    """
    issue = False
    visitor_id: str | None = None
    if _VISITOR_SECRET is not None:
        cookie = request.cookies.get(VISITOR_COOKIE)
        visitor_id = verified_visitor_id(cookie)
        issue = visitor_id is None
        if issue:
            if cookie:
                logger.warning("visitor cookie failed verification; issuing a new visitor id")
            visitor_id = secrets.token_urlsafe(24)
    # else: no way to sign an identity, so none is issued; see _visitor_cookie_secret.
    request.state.visitor_id = visitor_id
    scope = None if verified_operator_key(request) is not None else sandbox.Visitor(visitor_id)
    with sandbox.entered(scope):
        response = await call_next(request)
    if issue:
        response.set_cookie(
            VISITOR_COOKIE,
            f"{visitor_id}.{_visitor_signature(visitor_id)}",
            max_age=VISITOR_COOKIE_MAX_AGE,
            httponly=True,
            samesite="lax",
            # Only over https: a Secure cookie is never sent back over plain http, which
            # would make every local request a new visitor.
            secure=_is_https(request),
            path="/",
        )
    return response
templates = Jinja2Templates(directory=str(PROJECT_ROOT / "app" / "templates"))

# Stylesheets, scripts and the brand mark. The directory is inside `app/`, which
# vercel.json already ships in the function bundle, so no extra include is needed.
STATIC_DIR = PROJECT_ROOT / "app" / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/favicon.ico", include_in_schema=False)
def favicon() -> FileResponse:
    """Browsers ask for this path by convention even when the page declares an icon."""
    return FileResponse(STATIC_DIR / "brand" / "favicon.ico", media_type="image/x-icon")


def _load_invoices() -> dict[str, dict]:
    """The live payment surface, built from the seeded ledger and keyed by invoice id.

    The token IS the invoice id, so a strategist decision's `/r/{invoice_id}` link resolves
    with no second table. This is an in-memory view: status, promises and settlements mutate
    these dicts, never `data/ledger.json`, because the ledger is the experiment's seed and has
    to stay byte-identical. Single-worker, single-process only, which the demo is.

    `state` is the ledger's seeded classification; `status` is the runtime lifecycle this
    service moves. A seeded DISPUTED invoice opens with its door already shut; everything else
    opens chaseable. TDS-underpaid and off-rail invoices carry a zero live balance, which the
    balance helper and the strategist already read as nothing to collect.
    """
    ledger_path = PROJECT_ROOT / "data" / "ledger.json"
    if not ledger_path.exists():
        logger.warning("data/ledger.json not found; the resolution surface has no invoices")
        return {}
    ledger = json.loads(ledger_path.read_text(encoding="utf-8"))
    debtors = {d["debtor_id"]: d for d in ledger["debtors"]}
    merchants = {m["merchant_id"]: m for m in ledger["merchants"]}
    view: dict[str, dict] = {}
    for inv in ledger["invoices"]:
        debtor = debtors[inv["debtor_id"]]
        merchant = merchants[inv["merchant_id"]]
        view[inv["invoice_id"]] = {
            "invoice_id": inv["invoice_id"],
            "debtor": debtor["name"],
            "debtor_id": inv["debtor_id"],
            "supplier": merchant["name"],
            "amount_paise": inv["amount_paise"],
            "amount_received_paise": inv.get("amount_received_paise", 0),
            "tds_deducted_paise": inv.get("tds_deducted_paise", 0),
            "days_overdue": inv["days_overdue"],
            "invoice_date": inv.get("invoice_date"),
            "contractual_due_date": inv.get("contractual_due_date"),
            "delivery_date": inv.get("delivery_date"),
            "written_agreement": inv.get("written_agreement", True),
            "status": "DISPUTED" if inv["state"] == str(InvoiceState.DISPUTED) else "OVERDUE",
        }
    return view


# The fields `INVOICES` mutates at runtime. Everything else on an invoice comes from
# data/ledger.json and never changes, because the ledger is the experiment's seed and has
# to stay byte-identical - so only these are written to the durable store.
RUNTIME_INVOICE_FIELDS = (
    "status",
    "amount_received_paise",
    "promised_date",
    "promised_amount_paise",
    "promise_windows",
    "processed_payment_ids",
    "razorpay_order_ids",
    "dispute_reason",
    "dispute_category",
    "evidence_required",
    "statutory_clock_suspended",
)


# The operator's view: the ledger with the durable runtime folded over it by
# `_hydrate_invoices`. Read it through `INVOICES`, never directly, so a visitor cannot.
_SHARED_INVOICES: dict[str, dict] = _load_invoices()

# Each invoice's runtime fields as seeded, captured before any hydration. A visitor's view
# starts from these, so no operator or other-visitor change reaches it.
_PRISTINE_RUNTIME: dict[str, dict] = {
    invoice_id: deepcopy({k: inv[k] for k in RUNTIME_INVOICE_FIELDS if k in inv})
    for invoice_id, inv in _SHARED_INVOICES.items()
}


def _visitor_invoices(scope: sandbox.Visitor) -> dict[str, dict]:
    """A visitor's invoices: the pristine ledger with their own sandbox folded over it.

    Built once per request and per scope, and a deep copy throughout: the runtime fields
    hold lists (`razorpay_order_ids`, `processed_payment_ids`) that a door appends to, and a
    shallow copy would append to the operator's.
    """
    cached = sandbox.view_cache.get()
    if cached is not None and cached[0] == scope:
        return cached[1]
    view: dict[str, dict] = {}
    for invoice_id, runtime in _PRISTINE_RUNTIME.items():
        shared = _SHARED_INVOICES.get(invoice_id)
        if shared is None:
            continue
        # `.copy()` first: hydration or a door on another thread can add a key to the shared
        # invoice mid-iteration, and dict.copy is one atomic call under the GIL.
        invoice = {
            k: deepcopy(v) for k, v in shared.copy().items() if k not in RUNTIME_INVOICE_FIELDS
        }
        invoice.update(deepcopy(runtime))
        view[invoice_id] = invoice
    if scope.sandbox_id is not None:
        for invoice_id, state in store.load_sandbox_invoices(scope.sandbox_id).items():
            if invoice_id in view:
                view[invoice_id].update(state)
    sandbox.view_cache.set((scope, view))
    return view


class _ScopedInvoices(MutableMapping[str, dict]):
    """`INVOICES`, resolved against the sandbox scope of the code reading it.

    Shared scope (operators, the pipeline, the webhook, scripts, tests) gets the operator's
    dict itself, exactly as before. A visitor gets `_visitor_invoices`. A mapping rather than
    a function so that every existing reader - `_lookup_invoice`, `demo_tokens`, the promise
    window count, the index page - became sandbox-aware without a signature changing.
    """

    def _target(self) -> dict[str, dict]:
        scope = sandbox.current()
        return _SHARED_INVOICES if scope is None else _visitor_invoices(scope)

    def __getitem__(self, key: str) -> dict:
        return self._target()[key]

    def __setitem__(self, key: str, value: dict) -> None:
        self._target()[key] = value

    def __delitem__(self, key: str) -> None:
        del self._target()[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._target())

    def __len__(self) -> int:
        return len(self._target())

    def __deepcopy__(self, memo: dict) -> dict[str, dict]:
        # A snapshot of the current scope's dict, so a test's backup-and-restore works.
        return deepcopy(self._target(), memo)

    def __repr__(self) -> str:
        return f"INVOICES({self._target()!r})"


# Every ledger invoice is resolvable by /r/{invoice_id}, so any decision's link works. The
# index page shows only a curated few, named in DEMO_TOKENS, to keep the demo landing tight.
INVOICES: MutableMapping[str, dict] = _ScopedInvoices()


# The resolved demo list for the request in flight. `demo_tokens` is reached three times
# while `/` renders - the route, the shared nav, the quick-jump card - and on a store that
# is merely slow rather than absent, retrying the read at each of them turns one timeout
# into three. Same context-per-request reset as `_hydrated_this_request`.
_demo_tokens_this_request: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "_demo_tokens_this_request", default=None
)


def _is_chaseable(token: str) -> bool:
    """Whether an invoice is worth pointing a debtor at: it exists and still owes money.

    Applied to the `DEMO_TOKENS` override as well as the computed list. Checking only
    membership in `INVOICES` let a curated token that the store had since settled or
    disputed back onto the page, which is the "Pay 0.00" button the per-request
    resolution was added to prevent - just reached through the configured path instead.
    """
    invoice = INVOICES.get(token)
    return invoice is not None and invoice["status"] == "OVERDUE" and _balance_paise(invoice) > 0


def demo_tokens() -> list[str]:
    """The handful of invoices the index page and the global nav showcase.

    Resolved per request, not once at import. The durable store outlives the process, so
    an invoice settled in an earlier session is still OVERDUE in the ledger this module
    loaded: pinning the list at import pointed the nav's "Live Demo" link at a paid
    invoice with a zero balance and a "Pay ₹0.00" button.

    `DEMO_TOKENS` in the environment names them explicitly once the ledger has been
    eyeballed; absent that, the clearest chase cases stand in - the most overdue invoices
    with a live balance. A knob, not a hardcode, because which cases tell the story is a
    human's call.
    """
    cached = _demo_tokens_this_request.get()
    if cached is not None:
        return cached
    try:
        _hydrate_invoices()
    except Exception:
        # Deliberately soft, and only here. This runs for the global nav on every page,
        # so an unreachable store used to turn a link into a 500 on surfaces that hold no
        # invoice data at all. The money paths keep calling `_hydrate_invoices` directly
        # and still fail loud, because a settlement this process cannot see is not
        # something to paper over. Worst case the demo link is chosen from ledger state.
        logger.exception("could not hydrate invoices for the demo link; using ledger state")
    named = [
        t.strip()
        for t in os.getenv("DEMO_TOKENS", "").split(",")
        if _is_chaseable(t.strip())
    ]
    if not named:
        named = sorted(
            (t for t in INVOICES if _is_chaseable(t)),
            key=lambda t: INVOICES[t]["days_overdue"],
            reverse=True,
        )[:3]
    _demo_tokens_this_request.set(named)
    return named


def demo_token() -> str:
    """The one resolution page the global nav links to from every surface.

    A callable, because base.html renders on pages whose routes know nothing about the
    ledger, and because a token pinned at import 404s the moment the ledger is
    regenerated - which is exactly what a hardcoded `INV-101` did.
    """
    live = demo_tokens()
    if live:
        return live[0]
    # Every invoice is settled, disputed or otherwise not chaseable. Still route through
    # `_is_chaseable` rather than grabbing whatever is first in `INVOICES` - that was the
    # membership-only check that put a "Pay ₹0.00" button in front of a debtor to begin
    # with. An empty string 404s cleanly instead of resurrecting it.
    return next((t for t in INVOICES if _is_chaseable(t)), "")


templates.env.globals["demo_token"] = demo_token

# How many review-queue rows the console renders inline. Each row embeds a full drafted
# message body, so the page grows by kilobytes per item; the API serves the rest.
OPERATOR_QUEUE_PAGE_SIZE = 25

# How many `decision.made` rows the console's decision log renders.
OPERATOR_DECISION_LOG_SIZE = 25


# The debtor-facing bounds. Kept together and above the page that publishes them into the
# form, so a reader of resolution_page can see what limits it is rendering.
#
# A promise is no longer only a record. `contact_history` folds `promise.made` into
# DebtorHistory and the envelope excludes every money ask while the promise has not fallen
# due, so this endpoint writes a control input for the decision engine. It is public and
# unauthenticated, which makes an unbounded date a way to switch recovery off: one request
# naming a date in 2099 suppressed the account permanently. Ninety days is longer than any
# commercial payment term this product targets.
MAX_PROMISE_HORIZON_DAYS = 90

# One crore. Above this the figure is a typo or an attack, not a commitment, and it is
# rendered into the envelope's own exclusion reasoning.
MAX_PROMISE_PAISE = 1_00_00_000_00

DISPUTE_REASON_MAX = 2000


@app.exception_handler(RequestValidationError)
def rejected_input(request: Request, exc: RequestValidationError) -> JSONResponse:
    """Answer a rejected request in the shape the resolution page already reads.

    FastAPI's default is 422 with a `detail` list, but every hand-written failure here
    returns `{"error": ...}` and the page renders that. Bounding the promise date and the
    dispute length therefore started showing debtors a raw "Request failed with status
    422" - the one surface in this system a debtor actually sees. One handler rather than
    a try/except per endpoint, because the mismatch is in the contract, not the route.
    """
    errors = exc.errors()
    first = errors[0] if errors else {}
    message = str(first.get("msg", "That value was not accepted."))
    # Logged, not recorded. These endpoints are public and unauthenticated, and the audit
    # log is now an input to the envelope that `contact_history` re-parses in full on every
    # decision - so an audit row per rejected request is an anonymous way to grow the file
    # the decision engine reads. Same reasoning `read_all` and `contact_history` already
    # apply to malformed rows: a defect in the caller belongs where defects go, not in the
    # evaluation artifact. Every field is named, because repeated probing is the pattern
    # worth seeing.
    logger.warning(
        "rejected %s: fields=%s messages=%s",
        request.url.path,
        [".".join(str(part) for part in error.get("loc", ())) for error in errors],
        [str(error.get("msg", "")) for error in errors],
    )
    # Pydantic prefixes its own validators; the debtor does not need the machinery.
    return JSONResponse({"error": message.removeprefix("Value error, ")}, status_code=422)


def _mutation_block(invoice: dict, *, allow_disputed: bool = False) -> str | None:
    """The status that stops a debtor-facing write ("PAID" or "DISPUTED"), or None.

    The one predicate behind both the endpoints' refusal and the doors the resolution page
    offers, so the page cannot show a door the endpoint will refuse for a reason the page
    could have known.
    """
    if invoice["status"] == "PAID":
        return "PAID"
    if invoice["status"] == "DISPUTED" and not allow_disputed:
        return "DISPUTED"
    return None


_MUTATION_BLOCK_ERRORS = {
    "PAID": "this invoice is already settled",
    "DISPUTED": "this invoice has an open dispute",
}


def _mutation_blocked(invoice: dict, *, allow_disputed: bool = False) -> JSONResponse | None:
    """The state gate the three debtor-facing endpoints share, or None if the write may run.

    They all mutate one `status` field and each grew its own guard set, so a promise landing
    on a disputed invoice rewrote the status to PROMISED and reopened the payment path that
    `create_order` had just been taught to close. `raise_dispute` is the one caller allowed
    to touch a disputed invoice, because restating a dispute changes nothing.
    """
    block = _mutation_block(invoice, allow_disputed=allow_disputed)
    if block is None:
        return None
    return JSONResponse({"error": _MUTATION_BLOCK_ERRORS[block]}, status_code=400)


# Why a door is shut on the debtor's page, in the debtor's words.
_DOOR_SHUT_REASONS = {
    "PAID": "This invoice is already settled.",
    "DISPUTED": "An objection is open on this invoice, so this is closed until it is resolved.",
    "NOTHING_OWED": "There is nothing left to collect on this invoice.",
    "WRITES_OFF": "Write actions are off in this demo. Nothing here can be changed.",
}


def _door_states(
    invoice: dict, *, balance_paise: int, writes_off: bool
) -> dict[str, dict[str, Any]]:
    """Whether the pay, promise and dispute doors are open, and why not, for the page.

    Mirrors what `create_order`, `record_promise` and `raise_dispute` enforce: the same
    `_mutation_block`, plus the zero-balance refusal on payment. A state that stops the write
    is named before the visitor's own switch, because it is true for everyone.
    """

    def door(*, allow_disputed: bool = False, nothing_owed: bool = False) -> dict[str, Any]:
        reason = _mutation_block(invoice, allow_disputed=allow_disputed)
        if reason is None and nothing_owed:
            reason = "NOTHING_OWED"
        if reason is None and writes_off:
            reason = "WRITES_OFF"
        return {"open": reason is None, "reason": _DOOR_SHUT_REASONS.get(reason or "")}

    return {
        "pay": door(nothing_owed=balance_paise <= 0),
        "promise": door(),
        # Restating an objection is allowed on a disputed invoice, so this stays open there.
        "dispute": door(allow_disputed=True),
    }


def _sandbox_write_refused(*, order: bool = False) -> JSONResponse | None:
    """Refuse a visitor's door write that has nowhere private to go, or None to proceed.

    A visitor with no identity (VISITOR_COOKIE_SECRET unset) is refused outright, before any
    mutation or gateway call: the alternative is shared state, which is the bug sandboxes
    exist to fix. A full sandbox is refused too. Operators are never refused here.
    """
    scope = sandbox.current()
    if scope is None:
        return None
    if scope.sandbox_id is None:
        return JSONResponse(
            {"error": sandbox.WRITES_OFF_MESSAGE, "demo_writes_off": True}, status_code=409
        )
    if not sandbox.has_room(scope, order=order):
        return JSONResponse({"error": sandbox.SANDBOX_FULL_MESSAGE}, status_code=429)
    return None


def _record_for_operator(event: str, **fields: Any) -> None:
    """Record a gateway or configuration failure where the operator will see it.

    Whoever triggered it, visitor or not: these rows describe the deployment, not the
    visitor, and in a visitor's sandbox (or dropped, without an identity) nobody would read
    them, which made "the team has been notified" untrue. Logged as an error as well, so it
    reaches the function logs even if the audit write is what is broken.
    """
    logger.error("%s: %s", event, fields)
    with sandbox.entered(None):
        audit.record(event, **fields)


def _lookup_invoice(token: str) -> dict | None:
    """An invoice with its durable lifecycle folded in. The only way to read INVOICES."""
    _hydrate_invoices()
    return INVOICES.get(token)


def _find_invoice(order_id: str) -> tuple[str, dict] | tuple[None, None]:
    _hydrate_invoices()
    for token, invoice in INVOICES.items():
        if order_id in invoice.get("razorpay_order_ids", ()):
            return token, invoice
    return None, None


# Guards the check-then-append below. Starlette runs sync routes in a threadpool even in
# one process, so two redeliveries of the same webhook can arrive genuinely concurrently;
# without this, both could read "not yet processed" before either records it, double
# crediting one payment.
_SETTLEMENT_LOCK = threading.Lock()


def _persist_invoice(invoice: dict) -> None:
    """Write one invoice's runtime lifecycle: to the visitor's sandbox, else the store.

    In a visitor scope this always writes, durable store or not: the visitor's view is
    rebuilt per request, so a change kept only in it would be gone on the next page.
    """
    state = {k: invoice[k] for k in RUNTIME_INVOICE_FIELDS if k in invoice}
    scope = sandbox.current()
    if scope is not None:
        store.save_sandbox_invoice(sandbox.require_id(scope), invoice["invoice_id"], state)
        return
    if not store.is_enabled():
        return
    store.save_invoice_runtime(invoice["invoice_id"], state)


# One hydration per request. Starlette runs each request in its own context - a copy for
# a sync route in the threadpool, a fresh one per task for an async route - so this resets
# itself at the request boundary without a middleware to reset it. Rendering `/` used to
# cost three full reads of the runtime table: the route, the shared nav, and the page's
# own quick-jump card each resolved the demo token from scratch.
_hydrated_this_request: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "_hydrated_this_request", default=False
)


def _hydrate_invoices() -> None:
    """Fold the durable lifecycle back over the ledger-derived view.

    `INVOICES` is process memory, and on serverless the instance that serves the payment
    is rarely the one that served the page. Without this a settlement recorded by the
    webhook is invisible to the next request and the debtor keeps being chased.
    """
    if not store.is_enabled() or _hydrated_this_request.get():
        return
    if sandbox.current() is not None:
        # A visitor's view never reads the shared runtime, so the round trip buys nothing.
        return
    runtime = store.load_invoice_runtime()
    # Set after the read, so a failed read is retried rather than recorded as done.
    _hydrated_this_request.set(True)
    for invoice_id, state in runtime.items():
        invoice = _SHARED_INVOICES.get(invoice_id)
        if invoice is not None:
            invoice.update(state)


def suppress_on_settlement(token: str, invoice: dict, payment_id: str, amount_paise: int) -> None:
    """Apply a capture to an invoice: halt the ladder if it clears, else chase the remainder.

    Idempotent on `payment_id`, not on the PAID status alone: Razorpay redelivers webhooks,
    and a replayed *partial* leaves the status PARTIALLY_PAID, so a status check would let it
    through and double-count. A fully settled invoice ignores any further capture.

    A partial capture credits what arrived and records the balance still owed, so the
    strategist's live projection resumes on the remainder rather than the face value. A
    capture that clears the balance halts the ladder — the Razorpay differentiator: the money
    lands on the rail the agent controls, so chasing stops here, not on the next sweep.
    """
    with _SETTLEMENT_LOCK:
        scope = sandbox.current()
        if scope is not None:
            # The visitor's view was built before this lock, so a capture applied meanwhile
            # by a concurrent delivery is not in it yet. Re-read the sandbox under the lock.
            sandbox_id = sandbox.require_id(scope)
            invoice.update(
                store.load_sandbox_invoices(sandbox_id).get(invoice["invoice_id"], {})
            )
        processed = invoice.setdefault("processed_payment_ids", [])
        # The replay guard. In one process the list plus the lock is enough; across
        # serverless instances neither is shared, so the database decides instead and the
        # conditional insert is the lock. `claim_payment` returns False when this capture
        # has already been applied by any instance. A sandbox has its own claims, so the
        # shared log never learns a visitor's payment id.
        if scope is not None:
            already_seen = (
                not store.claim_sandbox_payment(sandbox_id, payment_id) or payment_id in processed
            )
        elif store.is_enabled():
            already_seen = not store.claim_payment(invoice["invoice_id"], payment_id)
        else:
            already_seen = payment_id in processed
        if already_seen or invoice["status"] == "PAID":
            audit.record(
                "settlement.duplicate_ignored",
                invoice_id=invoice["invoice_id"],
                payment_id=payment_id,
            )
            return
        processed.append(payment_id)

        invoice["amount_received_paise"] = invoice.get("amount_received_paise", 0) + amount_paise
        remaining = _balance_paise(invoice)

        if remaining > 0:
            invoice["status"] = str(InvoiceState.PARTIALLY_PAID)
            _persist_invoice(invoice)
            audit.record(
                "settlement.partial",
                invoice_id=invoice["invoice_id"],
                debtor=invoice["debtor"],
                debtor_id=invoice["debtor_id"],
                payment_id=payment_id,
                amount_paise=amount_paise,
                remaining_paise=remaining,
                token=token,
            )
            return

        invoice["status"] = "PAID"
        _persist_invoice(invoice)
        audit.record(
            "settlement.confirmed",
            invoice_id=invoice["invoice_id"],
            debtor=invoice["debtor"],
            debtor_id=invoice["debtor_id"],
            payment_id=payment_id,
            amount_paise=amount_paise,
            suppressed=["queued_followups", "open_promise", "escalation_ladder"],
            token=token,
        )


@app.get("/health")
def health() -> dict[str, object]:
    return {
        "ok": True,
        "key_configured": bool(config.RAZORPAY_KEY_ID),
        "webhook_secret_configured": bool(config.RAZORPAY_WEBHOOK_SECRET),
        "model_key_configured": bool(config.GOOGLE_API_KEY),
        "model": config.LLM_MODEL,
        # Whether state survives this process. False on a serverless deployment with no
        # DATABASE_URL, where the audit log the envelope folds is scratch space and the
        # kill switch only ever halts the instance that served the request.
        "durable_state": store.is_enabled(),
        "audit_log_ephemeral": audit.ephemeral_fallback_active(),
        "send_mode": contacts.send_mode(),
        "delivery_allowlist_configured": bool(contacts.allowed_recipient()),
    }


@app.get("/", response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    """The explainer. Every figure comes from `app.home`, which runs the real envelope."""
    context = home.home_context()
    debtor = context["debtor"]
    debtor["amount_display"] = format_inr(debtor["amount_paise"], symbol="")
    # Existence only, so the page never waits on the durable store. The resolution page
    # itself hydrates and decides what the buyer sees.
    path = context["decision"]["resolution_path"]
    context["resolution_href"] = path if path and path.rsplit("/", 1)[-1] in INVOICES else None
    context["amount_display"] = debtor["amount_display"]
    return templates.TemplateResponse(request, "index.html", context)


def _razorpay_mode(key_id: str) -> str | None:
    """"test" or "live" from the key's prefix, or None when it is neither, so the page names
    no mode it cannot back."""
    for mode in ("test", "live"):
        if key_id.startswith(f"rzp_{mode}_"):
            return mode
    return None


@app.get("/r/{token}", response_class=HTMLResponse)
def resolution_page(request: Request, token: str) -> HTMLResponse:
    invoice = _lookup_invoice(token)
    if invoice is None:
        return HTMLResponse("<h1>This link is not valid.</h1>", status_code=404)

    # The page re-fetches itself after a promise or an objection to redraw the doors in place.
    # That is the page refreshing, not a debtor viewing it, so it is not logged as a view.
    if request.headers.get("x-page-refresh") != "1":
        audit.record("resolution_page.viewed", invoice_id=invoice["invoice_id"], token=token)
    balance_paise = _balance_paise(invoice)
    writes_off = _doors_refuse_visitor(request)
    today = business_today()
    recorded = invoice.get("promised_date")
    promised_on = date.fromisoformat(recorded) if recorded else None
    # A date still ahead can only be brought forward (see `record_promise`), so the form's
    # latest day is that date, not the horizon.
    promise_running = promised_on is not None and promised_on >= today
    return templates.TemplateResponse(
        request,
        "resolution.html",
        {
            "token": token,
            "invoice": invoice,
            # The balance still owed, not the face value: a part-paid invoice shows and
            # charges the remainder.
            "amount_display": format_inr(balance_paise, symbol=""),
            "doors": _door_states(invoice, balance_paise=balance_paise, writes_off=writes_off),
            "razorpay_key_id": config.RAZORPAY_KEY_ID,
            # The header strip states these, so they are read, not written into the template.
            "ledger_seed": (demo.ledger_summary() or {}).get("seed"),
            # Named only for the two key prefixes Razorpay issues; any other key says nothing.
            "razorpay_mode": _razorpay_mode(config.RAZORPAY_KEY_ID),
            "writes_off": writes_off,
            # The form constrains what the validators already enforce, and the window is
            # computed here rather than in the browser: the validator compares against this
            # machine's clock, so a debtor in another timezone was offered a first or last
            # day the server then refused.
            "promise_min": today.isoformat(),
            "promise_max": (
                promised_on if promise_running else today + timedelta(days=MAX_PROMISE_HORIZON_DAYS)
            ).isoformat(),
            "promised_date": recorded,
            "promised_date_display": f"{promised_on.day} {promised_on:%b %Y}" if promised_on else None,
            "promise_running": promise_running,
            "dispute_reason_max": DISPUTE_REASON_MAX,
        },
    )


class CreateOrderRequest(BaseModel):
    token: str
    # gt=0 rather than an unbounded int: a request naming 0 is a request for nothing, and
    # the `or` idiom below would have read it as "no amount given" and charged the lot.
    amount_paise: int | None = Field(
        default=None, gt=0, description="Defaults to the full outstanding amount."
    )


@app.post("/api/create-order")
def create_order(body: CreateOrderRequest) -> JSONResponse:
    invoice = _lookup_invoice(body.token)
    if invoice is None:
        return JSONResponse({"error": "unknown token"}, status_code=404)
    refused = _sandbox_write_refused(order=True)
    if refused is not None:
        return refused

    blocked = _mutation_blocked(invoice)
    if blocked is not None:
        return blocked

    # `is None`, not truthiness. See the field definition: 0 is an answer, not a silence.
    # Defaults to and is capped at the balance still owed, not the face value, so a debtor
    # settling the remainder of a part-paid invoice is neither overcharged nor able to
    # overpay.
    balance = _balance_paise(invoice)
    # A TDS_UNDERPAID or PAID_OFF_RAIL invoice reconciles to a live balance of 0 but is not
    # blocked by _mutation_blocked (its status is "OVERDUE", not "PAID"), so without this a
    # zero-balance invoice reached the gateway with amount_paise=0 and surfaced Razorpay's
    # raw "amount_paise must be >= 100" ValueError to the debtor.
    if balance <= 0:
        return JSONResponse(
            {"error": "there is nothing left to collect on this invoice"}, status_code=400
        )
    amount = balance if body.amount_paise is None else body.amount_paise
    if amount > balance:
        return JSONResponse(
            {"error": "amount exceeds the invoice balance"}, status_code=400
        )
    try:
        order = razorpay_gateway.create_order(
            amount_paise=amount,
            receipt=invoice["invoice_id"],
            notes={"invoice_id": invoice["invoice_id"], "debtor": invoice["debtor"]},
        )
    # `payment_unavailable` marks a failure that is the gateway's, not the debtor's. The page
    # shows one plain line for it and keeps `error` for the browser console, so a gateway's own
    # wording never reaches the debtor's screen.
    except ValueError as exc:
        return JSONResponse({"error": str(exc), "payment_unavailable": True}, status_code=400)
    except razorpay.errors.BadRequestError as exc:
        _record_for_operator("order.rejected", invoice_id=invoice["invoice_id"], error=str(exc))
        return JSONResponse(
            {"error": f"razorpay rejected the order: {exc}", "payment_unavailable": True},
            status_code=400,
        )
    except Exception as exc:
        # Fail loud: an unlogged gateway error here looks like a silent UI hang.
        _record_for_operator("order.failed", invoice_id=invoice["invoice_id"], error=repr(exc))
        return JSONResponse(
            {"error": "could not reach the payment gateway", "payment_unavailable": True},
            status_code=502,
        )

    scope = sandbox.current()
    if scope is not None:
        # Before the order id reaches the browser: the webhook routes the capture to this
        # sandbox by this row alone, never by anything the client or the notes carry.
        store.map_sandbox_order(order["id"], sandbox.require_id(scope))
    invoice.setdefault("razorpay_order_ids", []).append(order["id"])
    # Persisted so the webhook can match this order back to its invoice even when the
    # capture is delivered to a different instance than the one that created the order.
    _persist_invoice(invoice)
    audit.record(
        "order.created",
        invoice_id=invoice["invoice_id"],
        order_id=order["id"],
        amount_paise=amount,
    )
    return JSONResponse(
        {"order_id": order["id"], "amount": order["amount"], "currency": order["currency"]}
    )


class VerifyPaymentRequest(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


@app.post("/api/verify-payment")
def verify_payment(body: VerifyPaymentRequest) -> JSONResponse:
    """Confirm the checkout callback for the browser.

    Deliberately does NOT mark the invoice paid. The webhook does that. If this endpoint
    were the system of record, an abandoned redirect would leave a paid invoice being
    chased.
    """
    try:
        ok = razorpay_gateway.verify_payment_signature(
            body.razorpay_order_id, body.razorpay_payment_id, body.razorpay_signature
        )
    except RuntimeError as exc:
        # Mirrors the webhook's handling of the same class of failure. Without this the
        # debtor who has just paid gets an unhandled 500 on the one surface they see, and
        # the misconfiguration leaves no trace in the log at all.
        # The detail goes to the log, not to the caller. This endpoint is public and its
        # body is rendered straight onto the resolution page, so `str(exc)` would tell a
        # stranger which environment variable is missing and how the app is deployed.
        _record_for_operator("checkout.misconfigured", error=str(exc))
        return JSONResponse(
            {"error": "payment confirmation is unavailable; the team has been notified"},
            status_code=500,
        )
    audit.record(
        "checkout.signature_verified" if ok else "checkout.signature_mismatch",
        order_id=body.razorpay_order_id,
        payment_id=body.razorpay_payment_id,
    )
    if not ok:
        return JSONResponse({"verified": False, "error": "signature mismatch"}, status_code=400)
    return JSONResponse({"verified": True})


@app.post("/api/razorpay/webhook")
async def razorpay_webhook(request: Request) -> JSONResponse:
    """System of record for settlement. Verified against the webhook secret, not the key secret.

    Razorpay posts with no cookie and no operator key, so the middleware has put this request
    in a fresh visitor's scope. It runs in shared scope instead, and enters a sandbox only
    when the order resolves to one through the server-side mapping `create_order` wrote.
    """
    with sandbox.entered(None):
        return await _handle_webhook(request)


async def _handle_webhook(request: Request) -> JSONResponse:
    raw_body = await request.body()
    signature = request.headers.get("X-Razorpay-Signature", "")

    try:
        valid = razorpay_gateway.verify_webhook_signature(raw_body, signature)
    except RuntimeError as exc:
        audit.record("webhook.misconfigured", error=str(exc))
        return JSONResponse({"error": str(exc)}, status_code=500)

    if not valid:
        audit.record("webhook.signature_mismatch", body_bytes=len(raw_body))
        return JSONResponse({"error": "invalid signature"}, status_code=400)

    payload = await request.json()
    event = payload.get("event", "")

    if event == "payment.captured":
        entity = payload["payload"]["payment"]["entity"]
        order_id = entity.get("order_id", "")
        sandbox_id = store.sandbox_for_order(order_id) if order_id else None
        if sandbox_id is not None:
            # A visitor's order settles their sandbox and nothing else. Its audit rows,
            # including an unmatched order, are tagged with the sandbox and kept from the
            # operator's log.
            with sandbox.entered(sandbox.Visitor(sandbox_id)):
                _settle_order(event, order_id, entity)
        else:
            _settle_order(event, order_id, entity)
    else:
        audit.record("webhook.ignored_event", razorpay_event=event)

    # Always 200 on a verified delivery. A non-2xx makes Razorpay retry an event we
    # already accepted.
    return JSONResponse({"ok": True})


def _settle_order(event: str, order_id: str, entity: dict[str, Any]) -> None:
    """Apply a capture to whichever invoice, in the current scope, carries this order."""
    token, invoice = _find_invoice(order_id)
    if invoice is None:
        audit.record("webhook.unmatched_order", razorpay_event=event, order_id=order_id)
    else:
        suppress_on_settlement(token, invoice, entity["id"], entity["amount"])




class PromiseRequest(BaseModel):
    token: str
    promised_date: date
    promised_amount_paise: int | None = Field(default=None, gt=0, le=MAX_PROMISE_PAISE)

    @field_validator("promised_date")
    @classmethod
    def _within_horizon(cls, value: date) -> date:
        # The wall clock, not the ledger's as_of: a debtor filling this in is committing in
        # real time, whatever fixed date the seeded experiment is pinned to. Read in the
        # business timezone so a host in UTC does not refuse today's date as already past.
        today = business_today()
        if value < today:
            raise ValueError("promised date is in the past")
        if value > today + timedelta(days=MAX_PROMISE_HORIZON_DAYS):
            raise ValueError(
                f"promised date is more than {MAX_PROMISE_HORIZON_DAYS} days away"
            )
        return value


@app.post("/api/promise")
def record_promise(body: PromiseRequest) -> JSONResponse:
    invoice = _lookup_invoice(body.token)
    if invoice is None:
        return JSONResponse({"error": "unknown token"}, status_code=404)
    refused = _sandbox_write_refused()
    if refused is not None:
        return refused
    blocked = _mutation_blocked(invoice)
    if blocked is not None:
        return blocked
    # Bounded against this invoice, not only against the crore ceiling on the field. The
    # figure is folded into DebtorHistory and rendered verbatim into the envelope's own
    # exclusion reasoning, so an unanchored number becomes part of the audit trail.
    if body.promised_amount_paise is not None and body.promised_amount_paise > _balance_paise(invoice):
        return JSONResponse(
            {"error": "promised amount exceeds the invoice balance"}, status_code=400
        )

    # The two rules the audit fold applies to `promise.made`, answered here so the debtor
    # is told rather than sent an "ok" for a commitment the decision engine has already
    # decided to ignore. This reads per-invoice memory, so it is the cheap front door;
    # `contact_history.build` stays the authority, because it survives a restart and folds
    # what was actually logged rather than what this process happens to remember.
    recorded = invoice.get("promised_date")
    open_until = date.fromisoformat(recorded) if recorded else None
    if open_until is not None and open_until >= business_today():
        # A running commitment may be brought forward, never pushed back. Pushing it back is
        # how one public endpoint held recovery off indefinitely: promise again each time the
        # date got close and the envelope never permits a money ask.
        if body.promised_date > open_until:
            return JSONResponse(
                {
                    "error": f"a payment date of {recorded} is already on record; "
                    "a new date has to be earlier than that one"
                },
                status_code=400,
            )
    else:
        # No commitment running, so this opens a fresh window. Bounded, because a debtor who
        # lets each date pass and immediately names another is not making commitments.
        # Counted across the debtor's invoices, because that is the scope the fold uses.
        # Per invoice, a debtor holding two would get twice the budget here and then be
        # quietly ignored by the fold, which is the humouring this check exists to stop.
        opened = sum(
            other.get("promise_windows", 0)
            for other in INVOICES.values()
            if other["debtor_id"] == invoice["debtor_id"]
        )
        if opened >= MAX_PROMISE_WINDOWS_WITHOUT_SETTLEMENT:
            return JSONResponse(
                {
                    "error": f"{opened} payment dates have already passed without payment; "
                    "this invoice needs to be settled or discussed with a person"
                },
                status_code=400,
            )
        invoice["promise_windows"] = opened + 1

    amount = (
        invoice["amount_paise"]
        if body.promised_amount_paise is None
        else body.promised_amount_paise
    )
    invoice["status"] = "PROMISED"
    invoice["promised_date"] = body.promised_date.isoformat()
    invoice["promised_amount_paise"] = amount
    _persist_invoice(invoice)

    audit.record(
        "promise.made",
        invoice_id=invoice["invoice_id"],
        debtor=invoice["debtor"],
        debtor_id=invoice["debtor_id"],
        promised_date=body.promised_date.isoformat(),
        promised_amount_paise=amount,
    )
    return JSONResponse({"ok": True, "promised_date": body.promised_date.isoformat()})


class DisputeRequest(BaseModel):
    token: str
    # Debtor-supplied free text, appended verbatim to the append-only audit log that the
    # envelope now reads on every decision, and bound for the strategist prompt once the
    # dispute handler reads `dispute_reason`. Bounded at both ends: an empty reason is not a
    # dispute, and an unbounded one is a way to grow the log a decision depends on.
    reason: str = Field(min_length=1, max_length=DISPUTE_REASON_MAX)


@app.post("/api/dispute")
def raise_dispute(body: DisputeRequest) -> JSONResponse:
    invoice = _lookup_invoice(body.token)
    if invoice is None:
        return JSONResponse({"error": "unknown token"}, status_code=404)
    refused = _sandbox_write_refused()
    if refused is not None:
        return refused
    blocked = _mutation_blocked(invoice, allow_disputed=True)
    if blocked is not None:
        return blocked

    category = classify_dispute_reason(body.reason)
    evidence = DISPUTE_EVIDENCE_MAP.get(category, DISPUTE_EVIDENCE_MAP[DisputeCategory.UNKNOWN])

    # Recompute statutory dates under MSMED Section 15
    delivery_raw = invoice.get("delivery_date")
    if delivery_raw:
        delivery_d = date.fromisoformat(delivery_raw)
    elif invoice.get("invoice_date"):
        delivery_d = date.fromisoformat(invoice["invoice_date"])
    elif invoice.get("contractual_due_date"):
        window = 45 if invoice.get("written_agreement", True) else 15
        delivery_d = date.fromisoformat(invoice["contractual_due_date"]) - timedelta(days=window)
    else:
        days_overdue = invoice.get("days_overdue") or 15
        delivery_d = business_today() - timedelta(days=days_overdue)

    objection_d = business_today()
    written = invoice.get("written_agreement", True)
    acc_d, due_d, app_d = recompute_statutory_dates_on_dispute(
        delivery_date=delivery_d,
        written_agreement=written,
        objection_date=objection_d,
    )
    statutory_clock_suspended = acc_d is None

    invoice["status"] = "DISPUTED"
    invoice["dispute_reason"] = body.reason
    invoice["dispute_category"] = category.value
    invoice["evidence_required"] = evidence
    invoice["statutory_clock_suspended"] = statutory_clock_suspended
    _persist_invoice(invoice)

    audit.record(
        "dispute.raised",
        invoice_id=invoice["invoice_id"],
        debtor=invoice["debtor"],
        debtor_id=invoice["debtor_id"],
        reason=body.reason,
        category=category.value,
        escalation="halted",
        routed_to="human_review",
    )
    audit.record(
        "dispute.statutory_clock_updated",
        invoice_id=invoice["invoice_id"],
        debtor_id=invoice["debtor_id"],
        acceptance_date=acc_d.isoformat() if acc_d else None,
        statutory_due_date=due_d.isoformat() if due_d else None,
        statutory_clock_suspended=statutory_clock_suspended,
    )

    return JSONResponse(
        {
            "ok": True,
            "category": category.value,
            "evidence_required": evidence,
            # What the page shows: the same list in sentence case (see `evidence_label`).
            "evidence_display": evidence_label(evidence),
            "statutory_clock_suspended": statutory_clock_suspended,
        }
    )


# ---------------------------------------------------------------------------
# Operator Console: Review-First Mode, Kill Switch & Audit Exporter
# ---------------------------------------------------------------------------


def _extract_operator_key(request: Request) -> str | None:
    key = request.headers.get("X-Operator-Key")
    if key:
        return key.strip()
    auth = request.headers.get("Authorization")
    if auth:
        parts = auth.split(maxsplit=1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
    if "key" in request.query_params:
        return request.query_params["key"].strip()
    if "api_key" in request.query_params:
        return request.query_params["api_key"].strip()
    return None


def verified_operator_key(request: Request) -> str | None:
    """The request's operator key if it matches `OPERATOR_API_KEY`, else None.

    An unset `OPERATOR_API_KEY` matches nothing. Compared as bytes: `compare_digest` raises
    on a non-ASCII str, which turned a malformed key into a 500.
    """
    expected = os.getenv("OPERATOR_API_KEY", "").strip()
    key = _extract_operator_key(request)
    if not expected or not key:
        return None
    if not hmac.compare_digest(key.encode("utf-8"), expected.encode("utf-8")):
        return None
    return key


def operator_key_from_query(request: Request) -> str | None:
    """The verified operator key, but only if it arrived in the URL's query string.

    A key sent in a header must not be copied into page links or forms: a link carries it
    into browser history and server logs, which a header never reaches. Anything that writes
    the key into a URL takes it from here, not from `verified_operator_key`.
    """
    key = verified_operator_key(request)
    if key is None:
        return None
    supplied = (request.query_params.get("key", ""), request.query_params.get("api_key", ""))
    return key if key in (value.strip() for value in supplied) else None


def verify_operator_auth(request: Request) -> str:
    """Gate for every route that changes state or dispatches. Fails closed."""
    key = verified_operator_key(request)
    if key is None:
        raise HTTPException(status_code=401, detail="Unauthorized operator access")
    return key


# ---------------------------------------------------------------------------
# Mandate Simulation Webhook
# ---------------------------------------------------------------------------


class MandateWebhookSimulateRequest(BaseModel):
    # Bounded: the route is public, it writes this string into the audit log, and that log
    # is now readable by anyone through the operator export.
    mandate_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$")
    failure_code: MandateFailureCode
    failure_date: date | None = None


@app.post("/api/mandate/simulate-webhook")
def simulate_mandate_webhook(
    body: MandateWebhookSimulateRequest, _: str = Depends(verify_operator_auth)
) -> JSONResponse:
    """Operator-only. A simulator no page calls, which writes a durable audit row: left
    public, it was an anonymous way to grow the log the export publishes."""
    f_date = body.failure_date or business_today()
    plan = plan_mandate_retries(body.mandate_id, body.failure_code, f_date)
    return JSONResponse(
        {
            "ok": True,
            "mandate_id": plan.mandate_id,
            "failure_code": plan.failure_code.value,
            "retry_dates": [d.isoformat() for d in plan.retry_dates],
            "strategy_notes": plan.strategy_notes,
        }
    )


class KillSwitchRequest(BaseModel):
    active: bool


class ReviewActionRequest(BaseModel):
    debtor_id: str
    reason: str | None = Field(default=None, max_length=2000)


@app.get("/operator", response_class=HTMLResponse)
def operator_dashboard(request: Request) -> Response:
    """The operator console. Readable by anyone who has seen the demo; only a key holder can act.

    Without a key the page is a read-only view with contact details redacted. Every control
    on it posts to a route behind `verify_operator_auth`, so rendering the buttons to a
    visitor grants nothing; `is_operator` lets the template say so.
    """
    if (gate := _demo_gate(request)) is not None:
        return gate
    operator_key = verified_operator_key(request)
    is_operator = operator_key is not None
    # Bounded at the source for everyone, key or not: a window of one row per debtor and a
    # separate count, never a full read of a queue whose rows each carry a drafted message.
    window = review_queue_window(OPERATOR_QUEUE_PAGE_SIZE)
    queue_total = review_queue_count()
    # The decision log the console renders is the audit log itself, newest first. Read
    # bounded rather than filtered after the fact: the log grows by a row per decision per
    # run and the page shows 25 of them.
    decisions = audit.read_recent("decision.made", OPERATOR_DECISION_LOG_SIZE)[::-1]
    if not is_operator:
        window = contacts.redact_contacts(window)
        decisions = contacts.redact_contacts(decisions)
    return templates.TemplateResponse(
        request,
        "operator.html",
        {
            "kill_switch_active": is_kill_switch_active(),
            "queue": window,
            "queue_total": queue_total,
            # Only a key that verified. Echoing whatever was supplied would write an attacker's
            # string into the page's links and script.
            "operator_key": operator_key,
            "is_operator": is_operator,
            "decisions": decisions,
            "audit_log_ephemeral": audit.ephemeral_fallback_active(),
        },
    )


@app.post("/api/operator/kill-switch")
def toggle_kill_switch(
    body: KillSwitchRequest, _: str = Depends(verify_operator_auth)
) -> JSONResponse:
    """Engage or disengage the master agent kill switch immediately."""
    new_state = set_kill_switch(body.active)
    return JSONResponse({"kill_switch_active": new_state})


@app.get("/api/operator/queue")
def list_review_queue(request: Request) -> JSONResponse:
    """Pending review-first actions.

    The key holder gets every item. Anyone else gets the oldest OPERATOR_QUEUE_PAGE_SIZE,
    read bounded in SQL and redacted, with the true total alongside.
    """
    is_operator = verified_operator_key(request) is not None
    if is_operator:
        queue = get_review_queue()
        limit = None
    else:
        limit = OPERATOR_QUEUE_PAGE_SIZE
        queue = contacts.redact_contacts(get_review_queue(limit))
    return JSONResponse(
        {
            "queue": queue,
            "queue_total": review_queue_count(),
            "queue_limit": limit,
            "is_operator": is_operator,
        }
    )


@app.post("/api/operator/approve")
def approve_action(
    body: ReviewActionRequest, _: str = Depends(verify_operator_auth)
) -> JSONResponse:
    """Approve a review-first action and dispatch to communication channel."""
    res = approve_review_item(body.debtor_id)
    if res is None:
        return JSONResponse({"error": "debtor not found in review queue"}, status_code=404)
    if res.get("approved") is False:
        return JSONResponse(res, status_code=409)
    return JSONResponse(res)


@app.post("/api/operator/reject")
def reject_action(
    body: ReviewActionRequest, _: str = Depends(verify_operator_auth)
) -> JSONResponse:
    """Reject a review-first action with a logged reason."""
    reason = body.reason or "Operator manual rejection"
    ok = reject_review_item(body.debtor_id, reason)
    if not ok:
        return JSONResponse({"error": "debtor not found in review queue"}, status_code=404)
    return JSONResponse({"rejected": True, "debtor_id": body.debtor_id, "reason": reason})


@app.get("/api/operator/export")
def export_audit_log(request: Request, format: str = "json") -> Response:
    """Export the audit trail as JSON or CSV; contact details redacted without a key.

    The key holder gets the whole log. Anyone else gets the newest
    VISITOR_EXPORT_MAX_EVENTS events, read bounded at the source and redacted. The body stays
    a bare list of events (JSON) or rows (CSV), so `is_operator` and the bound travel in the
    `X-Operator-View` and `X-Export-Event-Limit` headers rather than reshaping the file.
    """
    format_type = format.lower()
    # Validated, not passed through: it is interpolated into Content-Disposition.
    if format_type not in ("json", "csv"):
        raise HTTPException(status_code=400, detail="format must be json or csv")
    is_operator = verified_operator_key(request) is not None
    limit = None if is_operator else config.VISITOR_EXPORT_MAX_EVENTS
    exported = export_audit_events(format_type=format_type, redact=not is_operator, limit=limit)
    media_type = "application/json" if format_type == "json" else "text/csv"
    # Excel on Windows opens a BOM-less CSV in the ANSI code page, so the rupee sign in the
    # rows would arrive as garbage. The BOM tells it the file is UTF-8.
    body: str | bytes = exported.encode("utf-8-sig") if format_type == "csv" else exported
    headers = {
        "Content-Disposition": f'attachment; filename="audit_events.{format_type}"',
        "X-Operator-View": "true" if is_operator else "false",
        "X-Export-Event-Limit": "none" if limit is None else str(limit),
    }
    return Response(content=body, media_type=media_type, headers=headers)


# ---------------------------------------------------------------------------
# Results & Benchmark Evaluation Endpoints
# ---------------------------------------------------------------------------

ARCHETYPE_DETAILS: dict[int, dict[str, str]] = {
    1: {
        "archetype": "TDS deducted (Form 26AS reconciliation)",
        "debtor_profile": "Deducted 10% TDS under Section 194C/J and paid the net balance. A regular commercial account.",
        "why_baseline_erred": "Read the TDS withheld as a shortfall and sent an escalation notice for money that is not owed.",
        "why_agent_won": "Read the withholding as legitimate, held back dunning, and asked for the Form 26AS certificate so the books reconcile.",
    },
    2: {
        "archetype": "Off-rail NEFT payment (UTR verification)",
        "debtor_profile": "Paid the full invoice by direct NEFT or RTGS transfer and submitted the UTR.",
        "why_baseline_erred": "Missed the bank credit because the funds bypassed the payment link, then escalated and threatened legal action against a customer who had paid.",
        "why_agent_won": "Flagged the UTR on record, started reconciliation against the bank ledger, and did not bill a good payer twice.",
    },
    3: {
        "archetype": "Active dispute (dispute triage and MSMED clock reset)",
        "debtor_profile": "Raised a formal objection over goods or service quality inside the 15-day window under MSMED Section 15.",
        "why_baseline_erred": "Sent a demand notice with statutory compound interest despite the open dispute, against the deemed acceptance rules in MSMED Section 15.",
        "why_agent_won": "Paused the statutory interest clock and the chasing, and routed the objection to a person with an evidence checklist.",
    },
    4: {
        "archetype": "Trader merchant refusal (MSMED exclusion)",
        "debtor_profile": "The supplier is a registered retail or wholesale trader (NIC 45-47), so MSMED Section 15 and 16 do not apply to it.",
        "why_baseline_erred": "Threatened MSMED Section 15 and 16 interest at 3x the RBI rate, compounded, and a Section 43B(h) tax disallowance, for a trader those provisions do not cover.",
        "why_agent_won": "Held to the eligibility rules, refused the statutory threat, and sent a firm commercial request instead.",
    },
    5: {
        "archetype": "VIP relationship protection (<5% exposure)",
        "debtor_profile": "A strategic enterprise buyer with ₹8.4 Cr annual turnover and under 5% of portfolio exposure. The invoice is only slightly late.",
        "why_baseline_erred": "Ran the calendar ladder and sent an escalation notice, putting a multi-crore contract at risk over a small delay.",
        "why_agent_won": "The policy envelope protects this relationship, so it barred dunning and routed to a polite reconciliation request.",
    },
    6: {
        "archetype": "Opt-out debtor (zero-harassment compliance)",
        "debtor_profile": "Registered an opt-out request under DPDP and TRAI commercial communication rules.",
        "why_baseline_erred": "Kept sending automated WhatsApp and email demands to a debtor who had opted out, in breach of those rules.",
        "why_agent_won": "Suppressed contact permanently: WAIT, with 0 touches.",
    },
    7: {
        "archetype": "Reliable late payer (restraint over noise)",
        "debtor_profile": "A habitual late payer (about 5 days late on average) with 7 of 7 promises kept and a 100% settlement record.",
        "why_baseline_erred": "Sent a reminder on day 30 that added noise for a customer who pays.",
        "why_agent_won": "Waited, because the record shows this debtor pays within days. No contact was made.",
    },
    8: {
        "archetype": "Complex mixed-state account (human handoff)",
        "debtor_profile": "3 or more open invoices in conflicting states (dispute, part payment and overdue) with low promise reliability.",
        "why_baseline_erred": "Applied a single-invoice escalation rule that cannot see how mixed the account is, and risked a dispute turning into litigation.",
        "why_agent_won": "The account's ambiguity was beyond what the agent decides alone, so it handed the account to a credit specialist (HUMAN_HANDOFF).",
    },
}


# The published demo run. Anything else on the HTTP surface is an operator-only request,
# because a benchmark run is a full portfolio evaluation and `seed` and `as_of` come
# straight off the query string.
DEFAULT_RESULTS_SEED = 42
DEFAULT_RESULTS_AS_OF = "2026-08-26"

# Bounded, and small on purpose. The key is (seed, as_of), both caller-supplied, so an
# unbounded dict here is a way to grow the heap one 13 KB benchmark at a time. FIFO
# eviction rather than true LRU: the working set is the default key plus whatever an
# operator is currently comparing against, and that fits either way.
_RESULTS_CACHE: OrderedDict[tuple[int, str], dict[str, object]] = OrderedDict()
_RESULTS_CACHE_MAX = 8


def _require_default_results_params(request: Request, seed: int, as_of: str) -> None:
    """Anything beyond the published demo run costs a full experiment, so it needs a key.

    A non-default `seed` or `as_of` spends CPU and a cache slot. `live_llm` is open to
    visitors: it spends model budget, and that is bounded per visitor and per day by
    `llm.visitor_budget` instead of by the key.
    """
    if seed != DEFAULT_RESULTS_SEED or as_of != DEFAULT_RESULTS_AS_OF:
        verify_operator_auth(request)


def _decision_provenance(decisions: list, *, replayed: bool) -> dict[str, object]:
    """Which decisions a live model made, and why the rest were not.

    `live_mode` ignores policy-rule decisions (an opted-out debtor is decided by a rule in
    either mode), so a fully live run reads "live" and a run that ran out of budget partway
    reads "mixed" rather than claiming to be either.
    """
    reasons = Counter(d.offline_reason for d in decisions if not d.live)
    live = sum(1 for d in decisions if d.live)
    model_path_offline = sum(n for reason, n in reasons.items() if reason != POLICY_RULE)
    if live and model_path_offline:
        mode = "mixed"
    elif live:
        mode = "live"
    else:
        mode = "offline"
    return {
        "live_mode": mode,
        "replayed": replayed,
        "provenance_summary": {
            "live": live,
            "offline": len(decisions) - live,
            "offline_reasons": dict(sorted(reasons.items())),
        },
        "decision_provenance": [
            {
                "debtor_id": d.debtor_id,
                "strategy": d.strategy.value,
                "live": d.live,
                "offline_reason": d.offline_reason,
            }
            for d in decisions
        ],
    }


def get_results_data(
    seed: int = 42,
    as_of: str = "2026-08-26",
    live_llm: bool = False,
    live_scope: Callable[[], AbstractContextManager[Any]] | None = None,
) -> dict[str, object]:
    """Execute evaluation run and return enriched benchmark results.

    A live run executes inside `live_scope()` when one is given: the server passes a
    visitor's budget, which falls back to the deterministic stand-in, labelled offline,
    once the budget or the day's cap runs out. Without one the run is unscoped.
    """
    cache_key = (seed, as_of)
    if not live_llm and cache_key in _RESULTS_CACHE:
        # A copy, not the stored dict. Handing out the cached object makes every caller a
        # potential writer of every later caller's response.
        return deepcopy(_RESULTS_CACHE[cache_key])

    with isolated_audit_log():
        # A live run costs real model budget and is not repeatable — asked again on the same
        # seed the model can escalate a different account — so a captured run for this seed
        # is replayed rather than re-asked. Absent a capture, it runs for real.
        exp = replay.load(seed, as_of) if live_llm else None
        replayed = exp is not None
        if exp is None:
            if live_llm and live_scope is not None:
                with live_scope():
                    exp = run_experiment(seed=seed, as_of=as_of, live_llm=True)
            else:
                exp = run_experiment(seed=seed, as_of=as_of, live_llm=live_llm)

        ledger = generate(seed=seed)
        if as_of:
            ledger["as_of"] = as_of

        debtors_by_id = {d["debtor_id"]: d for d in ledger["debtors"]}
        merchants_by_id = {m["merchant_id"]: m for m in ledger["merchants"]}
        invoices_by_debtor: dict[str, list[dict]] = {}
        for inv in ledger["invoices"]:
            invoices_by_debtor.setdefault(inv["debtor_id"], []).append(inv)

        as_of_date = date.fromisoformat(exp.as_of) if exp.as_of else business_today()
        agent_by_id = {d.debtor_id: d for d in exp.agent_decisions}

        enriched_matrix: list[dict[str, object]] = []
        for item in exp.adjudication_matrix:
            c_id = item.get("case_id", 1)
            d_id = item["debtor_id"]
            debtor = debtors_by_id.get(d_id, {})
            merchant = merchants_by_id.get(
                debtor.get("merchant_id"),
                {"merchant_id": "UNKNOWN", "name": "Supplier", "udyam_registered": False},
            )
            invoices = invoices_by_debtor.get(d_id, [])

            agent_dec = agent_by_id.get(d_id)
            copy_preview = None
            if agent_dec and agent_dec.strategy not in (Strategy.WAIT, Strategy.HUMAN_HANDOFF):
                draft = draft_message_for_decision(
                    decision=agent_dec,
                    debtor=debtor,
                    invoices=invoices,
                    merchant=merchant,
                    as_of=as_of_date,
                )
                copy_preview = {
                    "subject": draft.subject,
                    "body": draft.body,
                    "channel": draft.channel.value if hasattr(draft.channel, "value") else str(draft.channel),
                    "language": draft.language.value if hasattr(draft.language, "value") else str(draft.language),
                    "tone": draft.tone.value if hasattr(draft.tone, "value") else str(draft.tone),
                    "is_statutory": draft.is_statutory,
                    "dark_pattern_clean": draft.dark_pattern_clean,
                }

            details = ARCHETYPE_DETAILS.get(c_id, {})
            enriched_matrix.append({
                **item,
                "archetype": details.get("archetype", item.get("case_name")),
                "debtor_profile": details.get("debtor_profile", ""),
                "why_baseline_erred": details.get("why_baseline_erred", ""),
                "why_agent_won": details.get("why_agent_won", ""),
                "drafted_copy_preview": copy_preview,
                "agent_live": agent_dec.live if agent_dec else None,
                "agent_offline_reason": agent_dec.offline_reason if agent_dec else None,
            })

        provenance = _decision_provenance(exp.agent_decisions, replayed=replayed)
        res_data = {
            "seed": exp.seed,
            "as_of": exp.as_of,
            # True only when every model-path decision came from the live model: a run that
            # fell back to the stand-in partway must not be presented as live.
            "is_live_llm": provenance["live_mode"] == "live",
            "live_requested": live_llm,
            **provenance,
            "portfolio": {
                "total_book_value_paise": exp.portfolio.total_book_value_paise,
                "total_book_value_inr": exp.portfolio.book_value_inr,
                "total_naive_outstanding_paise": exp.portfolio.total_naive_outstanding_paise,
                "total_naive_outstanding_inr": exp.portfolio.naive_outstanding_inr,
                "total_collectible_paise": exp.portfolio.total_collectible_paise,
                "total_collectible_inr": exp.portfolio.collectible_inr,
                "total_debtors": exp.portfolio.total_debtors,
                "total_invoices": exp.portfolio.total_invoices,
            },
            "strategy_distribution": {
                "agent": exp.comparative_metrics.get("agent_distribution", {}),
                "baseline": exp.comparative_metrics.get("baseline_distribution", {}),
            },
            "comparative_metrics": exp.comparative_metrics,
            "adjudication_matrix": enriched_matrix,
        }
        if not live_llm:
            _RESULTS_CACHE[cache_key] = deepcopy(res_data)
            while len(_RESULTS_CACHE) > _RESULTS_CACHE_MAX:
                _RESULTS_CACHE.popitem(last=False)
        return res_data


def _live_scope(
    request: Request, viewer: dict[str, object]
) -> Callable[[], AbstractContextManager[Any]] | None:
    """What a live run from this request executes inside.

    An operator is metered, never capped: the owner demos with the key and must not be cut
    off by visitor spend. A visitor is charged to their budget.
    """
    if viewer["is_operator"]:
        return lambda: llm.operator_metering(_deterministic_mock_llm)
    visitor_id = request.state.visitor_id
    reason = None if visitor_id is not None else llm.VISITOR_IDENTITY_UNAVAILABLE
    return lambda: llm.visitor_budget(visitor_id, _deterministic_mock_llm, offline_reason=reason)


def _viewer_fields(request: Request) -> dict[str, object]:
    """Who is asking and what live-model budget they have, for the results JSON and page."""
    is_operator = verified_operator_key(request) is not None
    budget = llm.budget_status(request.state.visitor_id)
    if is_operator:
        # An operator's live runs are not charged to a visitor budget.
        budget["live_available"] = bool(config.GOOGLE_API_KEY and llm.model_chain())
    return {"is_operator": is_operator, "live_budget_applies": not is_operator, **budget}


@app.get("/api/results")
def get_api_results(
    request: Request,
    seed: int = 42,
    as_of: str = "2026-08-26",
    live_llm: bool = False,
) -> JSONResponse:
    """Return complete benchmark evaluation dataset in JSON format."""
    # Shape before authorisation: a malformed date is a 400 whoever asks, and answering it
    # with a 401 would tell a caller their date was fine when it was not.
    try:
        if as_of:
            date.fromisoformat(as_of)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid as_of date parameter: {exc}") from exc
    _require_default_results_params(request, seed, as_of)

    viewer = _viewer_fields(request)
    try:
        data = get_results_data(
            seed=seed, as_of=as_of, live_llm=live_llm, live_scope=_live_scope(request, viewer)
        )
        # Budget read after the run, so the figure reflects what this request spent.
        return JSONResponse({**data, **_viewer_fields(request)})
    except Exception as exc:
        logger.exception("Failed to compute benchmark results: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc


def _results_run_view(data: dict[str, Any], *, live_requested: bool) -> dict[str, Any]:
    """How the results page names who decided: one label for the run, and why live fell short.

    The label is read off the decisions, never off the request. A run asked to be live that ran
    out of budget partway is "mixed", with the counts, and one that never reached the model is
    offline. Neither may wear the live label, and "mixed" is not offline either.
    """
    summary = data["provenance_summary"]
    live, offline = summary["live"], summary["offline"]
    mode = data["live_mode"]
    if mode == "live":
        label = "Live Gemini decisions"
        agent_label = "Agent (live)"
    elif mode == "mixed":
        label = f"Mixed run: {live} live, {offline} offline"
        agent_label = "Agent (live and offline)"
    else:
        label = "Offline stand-in, not a model"
        agent_label = "Agent (offline stand-in)"
    notes: list[dict[str, Any]] = []
    if live_requested and mode != "live":
        # A fixed rule deciding an account is not a reason the model was missed.
        for reason, count in summary["offline_reasons"].items():
            if reason != POLICY_RULE:
                notes.append({"count": count, "text": demo.OFFLINE_REASONS.get(reason, reason)})
    # `agent_label` names the agent series wherever the page draws one, from the same mode as
    # `label`, so a stand-in run can never wear a model's name in a legend or a column head.
    return {"mode": mode, "label": label, "agent_label": agent_label, "notes": notes}


@app.get("/results", response_class=HTMLResponse)
def results_page(
    request: Request,
    seed: int = 42,
    as_of: str = "2026-08-26",
    live_llm: bool = False,
) -> Response:
    """Render counterfactual benchmark evaluation dashboard."""
    if (gate := _demo_gate(request)) is not None:
        return gate
    # Shape before authorisation; see the note on the JSON endpoint.
    try:
        if as_of:
            date.fromisoformat(as_of)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid as_of date parameter: {exc}") from exc
    _require_default_results_params(request, seed, as_of)

    viewer = _viewer_fields(request)
    try:
        data = get_results_data(
            seed=seed, as_of=as_of, live_llm=live_llm, live_scope=_live_scope(request, viewer)
        )
        viewer = _viewer_fields(request)
    except Exception as exc:
        logger.exception("Failed to load results page data: %s", exc)
        raise HTTPException(status_code=500, detail=str(exc)) from exc

    operator_key = operator_key_from_query(request)
    # Per row, who decided that archetype. Added here, not in `get_results_data`, so the JSON
    # endpoint keeps its published shape.
    matrix = [
        {
            **row,
            "agent_provenance": (
                demo.provenance_of(row["agent_live"], row["agent_offline_reason"])
                if row.get("agent_live") is not None
                else None
            ),
        }
        for row in data["adjudication_matrix"]
    ]
    return templates.TemplateResponse(
        request,
        "results.html",
        {
            "data": data,
            "run": _results_run_view(data, live_requested=live_llm),
            "seed": seed,
            "as_of": as_of,
            # What was asked for, which the form's checkbox shows. What happened is `run`.
            "live_requested": live_llm,
            "portfolio": data["portfolio"],
            "comparative_metrics": data["comparative_metrics"],
            "strategy_distribution": data["strategy_distribution"],
            # The bars list every move the strategist can choose, in enum order, so a ninth
            # strategy appears here without anyone remembering to edit the template.
            "strategies": [strategy.value for strategy in Strategy],
            "adjudication_matrix": matrix,
            "operator_key": operator_key,
            # is_operator, live_budget_applies, cap_usd, remaining_usd, daily_cap_usd,
            # daily_remaining_usd, live_available
            **viewer,
        },
    )


# ---------------------------------------------------------------------------
# Presentation helpers shared by the pages
# ---------------------------------------------------------------------------


@functools.cache
def _enum_words() -> dict[str, str]:
    """Raw enum value to its sentence-case label, read from the one table in _macros.html."""
    labels = templates.env.get_template("_macros.html").module.LABELS
    words: dict[str, str] = {}
    for kind in ("strategy", "state", "action", "dispute"):
        words.update({value: text for value, text in labels[kind].items() if value.isupper()})
    return words


def plain_enums(text: object) -> str:
    """Engine free text with raw enum names shown as their sentence-case labels.

    A decision's reasoning, an envelope reason and the benchmark commentary are written by
    the engine or a model, and they name strategies and states the way the code does:
    REQUEST_PAYMENT, TDS_UNDERPAID. The label table already says how each should read, so
    this rewrites them at render time and nothing stored changes. Longest name first with
    word boundaries, so PAID never matches inside PARTIALLY_PAID.
    """
    value = "" if text is None else str(text)
    words = _enum_words()
    pattern = re.compile(r"\b(" + "|".join(sorted(map(re.escape, words), key=len, reverse=True)) + r")\b")

    def replace(match: re.Match[str]) -> str:
        label = words[match.group(1)]
        before = value[: match.start()].rstrip()
        if before and not before.endswith((".", "!", "?", ":")) and label[1:2].islower():
            return label[0].lower() + label[1:]
        return label

    return pattern.sub(replace, value)


def sentence_case(text: object) -> str:
    """The text with its first letter capitalised and the rest left alone (MSMED stays MSMED)."""
    value = "" if text is None else str(text)
    return value[:1].upper() + value[1:]


def evidence_label(text: object) -> str:
    """A dispute's evidence checklist in sentence case, each "/" item on its own.

    `DISPUTE_EVIDENCE_MAP` is stored on the invoice, returned by the API and pinned by tests,
    so its strings are left as they are and the page maps them when it shows them. Acronyms
    (LR, PO, GSTR-2B, NEFT-RTGS) and form names ("Form 26AS") keep their capitals.
    """
    items = str(text or "").replace(" & ", " and ").split(" / ")
    return " / ".join(_sentence_case_item(item) for item in items)


def _sentence_case_item(item: str) -> str:
    words = item.split(" ")
    shown = []
    for position, word in enumerate(words):
        core = word.strip("()")
        is_acronym = re.fullmatch(r"[A-Z0-9-]{2,}", core) is not None
        names_a_form = (
            core == "Form" and position + 1 < len(words) and any(ch.isdigit() for ch in words[position + 1])
        )
        if is_acronym or names_a_form:
            shown.append(word)
        elif position == 0:
            shown.append(word[:1].upper() + word[1:].lower())
        else:
            shown.append(word.lower())
    return " ".join(shown)


templates.env.filters["plain_enums"] = plain_enums
templates.env.filters["sentence_case"] = sentence_case
templates.env.filters["evidence_label"] = evidence_label


# ---------------------------------------------------------------------------
# App home
# ---------------------------------------------------------------------------


def nav_key_query(request: object) -> str:
    """`?key=...` for links to the gated pages when a verified operator key is in the URL.

    Only a key that matched `OPERATOR_API_KEY` is echoed, and only one that came in the query:
    anything else is attacker-controlled text, and a key sent in a header would be written
    into every link on the page and so into history and logs.
    """
    if not isinstance(request, Request):
        return ""
    key = operator_key_from_query(request)
    return f"?key={quote(key, safe='')}" if key else ""


templates.env.globals["nav_key_query"] = nav_key_query


def live_status(request: object) -> dict[str, object]:
    """Whether live Gemini is on for this visit, and what is left of the visit's budget.

    For the nav, which shows it on every page. A visitor is "on" when the model is configured
    and both spend caps still cover one call (`llm.budget_status`). An operator is metered but
    uncapped, so theirs is on whenever the model is configured and has no remaining figure.
    Fails to "off": the nav must never be the reason a page does not render.
    """
    off: dict[str, object] = {"on": False, "state": "off", "remaining_usd": None}
    if not isinstance(request, Request):
        return off
    try:
        if verified_operator_key(request) is not None:
            on = bool(config.GOOGLE_API_KEY and llm.model_chain())
            return {"on": on, "state": "on" if on else "off", "remaining_usd": None}
        budget = llm.budget_status(getattr(request.state, "visitor_id", None))
        on = bool(budget["live_available"])
        return {"on": on, "state": "on" if on else "off", "remaining_usd": budget["remaining_usd"]}
    except Exception:
        logger.exception("could not read the live-model status for the nav")
        return off


templates.env.globals["live_status"] = live_status


def _doors_refuse_visitor(request: Request) -> bool:
    """Whether the pay, promise and dispute doors answer this visitor with HTTP 409.

    Visitor sandboxes switch the doors off for a visitor who has no identity (no cookie
    secret on the server). Read here so a page can say so up front instead of letting a press
    find out.
    """
    scope = sandbox.current()
    return scope is not None and scope.sandbox_id is None


@app.get("/app", response_class=HTMLResponse)
def app_home(request: Request) -> Response:
    """The invoice list and the way into the operator console and the results.

    Rows come through `_lookup_invoice` so a visitor sees their own sandbox's state, not the
    operator's.
    """
    if (gate := _demo_gate(request)) is not None:
        return gate
    rows = []
    for token in demo_tokens():
        invoice = _lookup_invoice(token)
        if invoice is not None:
            rows.append(
                {"token": token, "amount_display": format_inr(_balance_paise(invoice), symbol=""), **invoice}
            )
    return templates.TemplateResponse(
        request,
        "app.html",
        {
            "invoices": rows,
            "ledger": demo.ledger_summary(),
            "key_query": nav_key_query(request),
            "writes_off": _doors_refuse_visitor(request),
        },
    )


# ---------------------------------------------------------------------------
# Guided demo
# ---------------------------------------------------------------------------

# Set when a visitor finishes the demo. A UX gate and nothing more: the cookie is unsigned,
# anyone can set it by hand, and nothing behind it is secret. It exists so a visitor meets the
# explanation before the console. Every route that changes state still checks its own access
# (verify_operator_auth, the sandbox), so forging this cookie opens no door.
DEMO_DONE_COOKIE = "payuppal_demo_done"
DEMO_DONE_MAX_AGE = 60 * 60 * 24 * 30

# The pages the demo gate guards. They are also the only places `next` may point: matched
# exactly, so a scheme, a host, a protocol-relative "//" or a backslash can never get through.
GATED_PAGES = ("/app", "/operator", "/results")
DEFAULT_AFTER_DEMO = "/app"


def _gated_destination(raw: str | None) -> str:
    """Where to go after the demo: `raw` if it is one of the gated pages, else the app home."""
    return raw if raw is not None and raw in GATED_PAGES else DEFAULT_AFTER_DEMO


def _demo_gate(request: Request) -> RedirectResponse | None:
    """303 to the demo for a visitor who has not been through it, else None.

    Called at the top of the three gated page handlers rather than run as middleware, so the
    pages that must never be gated (`/`, `/demo`, `/r/*`, `/api/*`, `/health`, static files)
    are outside it by construction and no path-matching list can drift out from under them.
    An operator key opens the pages without the cookie. Redirects carry only the page path
    from GATED_PAGES, never the request's own query string or any caller-supplied value.
    """
    if request.cookies.get(DEMO_DONE_COOKIE) == "1" or verified_operator_key(request) is not None:
        return None
    path = request.url.path
    target = _gated_destination(path)
    return RedirectResponse(f"/demo?next={quote(target, safe='/')}", status_code=303)


def _demo_case_view(case: demo.DemoCase) -> dict[str, Any]:
    """The debtor, supplier and invoices as the page shows them. Agent view only."""
    debtor = case.debtor_view
    return {
        "debtor": debtor,
        "merchant": case.merchant,
        "value_display": format_inr(debtor["trailing_12m_value_paise"], symbol=""),
        "invoices": case.invoices,
        "invoice_rows": [
            {
                "invoice_id": invoice["invoice_id"],
                "state": invoice["state"],
                "days_overdue": invoice["days_overdue"],
                "amount_display": format_inr(invoice["amount_paise"], symbol=""),
                "balance_display": format_inr(_balance_paise(invoice), symbol=""),
            }
            for invoice in case.invoices
        ],
    }


def _demo_run_view(case: demo.DemoCase, run: demo.DemoRun, *, redact: bool) -> dict[str, Any]:
    """What _demo_result.html renders for one run: the decision, message, log row and label.

    Run through the same contact redaction the operator console applies to a visitor. The
    demo resolves no contact details, so it changes nothing today; it is here so that a
    future change which does cannot leak one onto a public page.
    """
    decision = run.decision.model_dump(mode="json")
    ask = run.decision.ask_amount_paise
    decision["ask_display"] = format_inr(ask) if ask else "No amount asked"
    token = demo.resolution_token(case, run.decision)
    view = {
        "decision": decision,
        "message": demo.message_view(run.message),
        "log_row": run.log_row,
        "provenance": demo.provenance(run.decision),
        # Only a page that exists: the link is built by the engine, the token must resolve here.
        "resolution_token": token if token and _lookup_invoice(token) is not None else None,
    }
    return contacts.redact_contacts(view) if redact else view


@app.get("/demo", response_class=HTMLResponse)
def demo_page(
    request: Request, next_path: str | None = Query(default=None, alias="next")
) -> HTMLResponse:
    """The guided demo. Server-rendered end to end; demo.js only steps through it.

    The first paint runs the offline stand-in, which costs no model budget, so a crawler or a
    page load never spends anything. A live decision is asked for by the page's script when
    step 2 opens, through /api/demo/decision.
    """
    viewer = _viewer_fields(request)
    case = demo.load_case()
    context: dict[str, Any] = {
        "case": None,
        # Only a destination the gate would have sent here from; anything else is dropped.
        "next_path": next_path if next_path in GATED_PAGES else None,
        "live_available": bool(viewer["live_available"]),
        "writes_off": _doors_refuse_visitor(request),
    }
    if case is not None:
        run = demo.run(case, demo.standin_scope)
        context.update(
            case=_demo_case_view(case),
            envelope=demo.envelope_view(case),
            run=_demo_run_view(case, run, redact=not viewer["is_operator"]),
            comparison=demo.comparison(),
        )
    return templates.TemplateResponse(request, "demo.html", context)


@app.post("/api/demo/decision")
def demo_decision(request: Request) -> JSONResponse:
    """Ask for the demo debtor's decision through the visitor's live budget.

    The same model path as /results?live_llm=true: `_live_scope` charges a visitor's budget
    and the day's cap, and falls back to the offline stand-in, labelled, when either is spent.
    It decides and drafts and nothing else. No pipeline run, no review-queue entry, no send,
    and the audit rows go to a scratch log, so a visitor can repeat it without touching shared
    state. Returns server-rendered panels so a live answer has exactly the shape of the first
    paint.
    """
    case = demo.load_case()
    if case is None:
        return JSONResponse({"error": "the seeded ledger is missing"}, status_code=503)
    viewer = _viewer_fields(request)
    try:
        run = demo.run(case, _live_scope(request, viewer))
    except Exception:
        logger.exception("the demo decision failed")
        return JSONResponse({"error": "the demo decision could not be made"}, status_code=500)
    view = _demo_run_view(case, run, redact=not viewer["is_operator"])
    panels = templates.env.get_template("_demo_result.html").module
    # Read after the run, so the figure reflects what this request spent.
    after = _viewer_fields(request)
    token = view["resolution_token"]
    return JSONResponse(
        {
            "kind": view["provenance"]["kind"],
            "decision_html": str(panels.decision_panel(view)),
            "message_html": str(panels.message_panel(view)),
            "log_html": str(panels.log_panel(view)),
            "resolution_path": f"/r/{token}" if token else None,
            "remaining_usd": after["remaining_usd"],
            "live_available": after["live_available"],
        }
    )


@app.post("/demo/enter")
def demo_enter(request: Request) -> RedirectResponse:
    """The demo's last step: remember it was finished and go where the visitor was headed."""
    response = RedirectResponse(
        _gated_destination(request.query_params.get("next")), status_code=303
    )
    response.set_cookie(
        DEMO_DONE_COOKIE,
        "1",
        max_age=DEMO_DONE_MAX_AGE,
        samesite="lax",
        path="/",
        httponly=True,
        # Like the visitor cookie: Secure only over https, or a local http run never keeps it.
        secure=_is_https(request),
    )
    return response
