"""Single call site for the model.

Deliberately provider-agnostic. Razorpay's own Agent Studio is built on the Claude Agent
SDK, so parity with their stack is worth keeping reachable in the pitch, but this build
runs on Google AI Studio. Swapping providers should touch this file and nothing else,
which is why no other module imports google.genai.

Model availability is not assumed. Measured on 2026-08-26, gemini-3.7-flash returned 503
on two of three consecutive calls while gemini-3.6-flash answered first time, and the
SDK's own retry can hang for minutes before surfacing the error. A recovery agent that
stalls because its own model is busy is a bad demo and a worse product, so calls fail
over across a model chain on a bounded clock and the audit log records which model
actually answered.
"""

import contextlib
import contextvars
import json
import logging
import math
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from google import genai
from google.genai import errors, types

from app import audit, config, store

logger = logging.getLogger(__name__)

# Transient upstream conditions worth trying the next model for. A 400 or a 404 is a bug
# in the request or a dead model name, and retrying either just wastes the clock.
RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})

_client: genai.Client | None = None
_complete_override: contextvars.ContextVar[Callable[..., str] | None] = contextvars.ContextVar(
    "_complete_override", default=None
)


@contextlib.contextmanager
def override_complete(override: Callable[..., str]) -> Generator[None, None, None]:
    """Context-local override for complete(), preserving the global function identity across threads."""
    token = _complete_override.set(override)
    try:
        yield
    finally:
        _complete_override.reset(token)


# Why a decision did not come from the live model. Stored on every decision payload, because
# a page that mixes live and stand-in answers without saying which is which is a defect.
OFFLINE_EVALUATOR = "deterministic_evaluator"
LIVE_MODEL_NOT_CONFIGURED = "live_model_not_configured"
BUDGET_LEDGER_UNAVAILABLE = "budget_ledger_unavailable"
VISITOR_IDENTITY_UNAVAILABLE = "visitor_identity_unavailable"
DEADLINE = "deadline"
VISITOR_BUDGET_EXHAUSTED = store.VISITOR_BUDGET_EXHAUSTED
DAILY_BUDGET_EXHAUSTED = store.DAILY_BUDGET_EXHAUSTED


@dataclass(frozen=True)
class Completion:
    """The model's text, and whether a live model actually produced it."""

    text: str
    live: bool
    offline_reason: str | None = None


@dataclass
class LiveBudget:
    """A visitor's spend limit for the duration of one request.

    `standin` answers instead of the model once the budget refuses a call. It is carried
    here rather than imported because the deterministic stand-in lives in run_experiment,
    which imports this module. `offline_reason` latches: once one call is refused, every
    later call in the request is served by the stand-in, so a batch stops going live at one
    point instead of flickering back on for a debtor with a shorter prompt.
    """

    visitor_id: str | None
    standin: Callable[..., str]
    offline_reason: str | None = None
    # False for an operator: every call is costed and logged, nothing is reserved or capped.
    metered: bool = True
    # time.monotonic() after which no model attempt may start; set when the block opens.
    deadline: float | None = None

    def out_of_time(self) -> bool:
        """Whether a new attempt could still be running when the deadline passes."""
        if self.deadline is None:
            return False
        return time.monotonic() + config.LLM_TIMEOUT_MS / 1000 > self.deadline
    live_calls: int = 0
    spent_micro_usd: int = 0


_live_budget: contextvars.ContextVar[LiveBudget | None] = contextvars.ContextVar(
    "_live_budget", default=None
)


@contextlib.contextmanager
def visitor_budget(
    visitor_id: str | None,
    standin: Callable[..., str],
    *,
    offline_reason: str | None = None,
) -> Generator[LiveBudget, None, None]:
    """Charge every live call made inside this block to `visitor_id`'s budget.

    Outside such a block calls are unbudgeted, which is what the CLI and the ablation run
    under; an operator holding the key runs under `operator_metering`. `offline_reason` starts the block already latched
    offline, for a caller that knows up front no live call may be made; a budget with no
    visitor to charge must be opened that way.
    """
    if visitor_id is None and offline_reason is None:
        raise ValueError("a live budget needs a visitor to charge, or an offline reason")
    budget = LiveBudget(
        visitor_id=visitor_id,
        standin=standin,
        offline_reason=offline_reason,
        deadline=_run_deadline(),
    )
    token = _live_budget.set(budget)
    try:
        yield budget
    finally:
        _live_budget.reset(token)


def _run_deadline() -> float:
    return time.monotonic() + config.LIVE_LLM_RUN_DEADLINE_SECONDS


@contextlib.contextmanager
def operator_metering(standin: Callable[..., str]) -> Generator[LiveBudget, None, None]:
    """An operator's live run: never capped, never refused for budget, but costed.

    The owner demos with the key and must not be cut off by a visitor having spent the
    day's cap, so nothing here touches the spend ledger. Each call's cost is still logged,
    and the run's total on exit, so operator spend is visible rather than unaccounted.
    """
    budget = LiveBudget(
        visitor_id=None, standin=standin, metered=False, deadline=_run_deadline()
    )
    token = _live_budget.set(budget)
    try:
        yield budget
    finally:
        _live_budget.reset(token)
        logger.info(
            "operator live run (uncapped): %d live calls, %d micro-USD",
            budget.live_calls,
            budget.spent_micro_usd,
        )


def spend_day() -> str:
    """The day the daily cap is counted against: a UTC calendar day."""
    return datetime.now(UTC).date().isoformat()


def _cost_micro_usd(model: str, input_tokens: int, output_tokens: int) -> int:
    """Cost in micro-USD, rounded up: a cap rounds against the spender."""
    input_price, output_price = config.model_price(model)
    return math.ceil(input_tokens * input_price + output_tokens * output_price)


def _input_token_bound(prompt: str, system: str | None, response_schema: Any) -> int:
    """An upper bound on billed input tokens, without a network round trip.

    Every token covers at least one byte of UTF-8, so the byte count bounds the token
    count. The response schema is sent with the request and billed as input too.
    """
    if hasattr(response_schema, "model_json_schema"):
        schema_text = json.dumps(response_schema.model_json_schema())
    else:
        schema_text = "" if response_schema is None else str(response_schema)
    return sum(len(part.encode("utf-8")) for part in (prompt, system or "", schema_text))


def _billed_cost_micro_usd(model: str, response: Any) -> int | None:
    """The call's cost from its usage metadata, or None when the response carries none."""
    usage = getattr(response, "usage_metadata", None)
    prompt_tokens = getattr(usage, "prompt_token_count", None)
    total_tokens = getattr(usage, "total_token_count", None)
    if not isinstance(prompt_tokens, int) or not isinstance(total_tokens, int):
        return None
    # total = prompt + candidates + thoughts + tool-use prompt. Billing everything past the
    # prompt at the output rate can only over-count, never under-count.
    return _cost_micro_usd(model, prompt_tokens, max(total_tokens - prompt_tokens, 0))


def _actual_cost_micro_usd(model: str, response: Any, reserved: int) -> int:
    cost = _billed_cost_micro_usd(model, response)
    if cost is None:
        logger.warning("%s returned no usage metadata; charging the full reservation", model)
        return reserved
    return cost


def _meter(budget: LiveBudget, model: str, response: Any) -> None:
    """Cost an uncapped (operator) call: logged, never reserved against a cap."""
    cost = _billed_cost_micro_usd(model, response)
    if cost is None:
        logger.warning("operator call to %s returned no usage metadata; its cost is unknown", model)
        return
    budget.spent_micro_usd += cost
    logger.info("operator live call to %s cost %d micro-USD (uncapped)", model, cost)


def _settle(budget: LiveBudget, model: str, reservation: tuple[str, int] | None, actual: int) -> None:
    if reservation is None:
        return
    reservation_id, reserved = reservation
    if actual > reserved:
        logger.error(
            "%s cost %d micro-USD against a %d reservation; the worst-case bound is wrong",
            model,
            actual,
            reserved,
        )
    try:
        store.settle_live_spend(reservation_id, actual)
    except Exception:
        # Fail soft on purpose: the call has already happened, and an unsettled
        # reservation stays charged at its worst case, which over-counts.
        logger.exception("could not settle reservation %s; its worst case stays charged", reservation_id)
        actual = reserved
    budget.spent_micro_usd += actual


def _standin(budget: LiveBudget, reason: str, prompt: str, **kwargs: Any) -> Completion:
    if budget.offline_reason is None:
        budget.offline_reason = reason
        logger.warning(
            "live model off for visitor %s...: %s; serving the deterministic stand-in",
            (budget.visitor_id or "unknown")[:6],
            reason,
        )
    return Completion(
        text=budget.standin(prompt, **kwargs), live=False, offline_reason=budget.offline_reason
    )


def durable_ledger_available() -> bool:
    """A spend ledger every instance shares, or an explicit opt-in to a per-process one."""
    return store.is_enabled() or config.ephemeral_budget_allowed()


def budget_status(visitor_id: str | None) -> dict[str, Any]:
    """What a visitor has left, in the shape the results page and API publish.

    `live_available` is a necessary condition, not a promise: it is true when the model is
    configured and both caps still hold at least the output ceiling of one call to the
    primary model. A long prompt can still be refused. `visitor_id=None` is a visitor the
    server could not identify, who gets no live calls.
    """
    cap = config.LIVE_LLM_VISITOR_BUDGET_MICRO_USD
    daily_cap = config.LIVE_LLM_DAILY_BUDGET_MICRO_USD
    if visitor_id is None:
        return {
            "cap_usd": cap / config.MICRO_USD_PER_USD,
            "remaining_usd": None,
            "daily_cap_usd": daily_cap / config.MICRO_USD_PER_USD,
            "daily_remaining_usd": None,
            "live_available": False,
        }
    try:
        spent, daily_spent = store.live_spend(visitor_id, spend_day())
    except Exception:
        # Fail soft for the display only; the reservation path fails closed on its own.
        logger.exception("could not read the live-model spend ledger")
        return {
            "cap_usd": cap / config.MICRO_USD_PER_USD,
            "remaining_usd": None,
            "daily_cap_usd": daily_cap / config.MICRO_USD_PER_USD,
            "daily_remaining_usd": None,
            "live_available": False,
        }
    remaining = max(cap - spent, 0)
    daily_remaining = max(daily_cap - daily_spent, 0)
    chain = model_chain()
    one_call = _cost_micro_usd(chain[0], 0, config.LIVE_LLM_MAX_OUTPUT_TOKENS) if chain else 0
    return {
        "cap_usd": cap / config.MICRO_USD_PER_USD,
        "remaining_usd": remaining / config.MICRO_USD_PER_USD,
        "daily_cap_usd": daily_cap / config.MICRO_USD_PER_USD,
        "daily_remaining_usd": daily_remaining / config.MICRO_USD_PER_USD,
        "live_available": bool(config.GOOGLE_API_KEY and chain)
        and durable_ledger_available()
        and min(remaining, daily_remaining) >= one_call,
    }


def _get_client() -> genai.Client:
    global _client
    if _client is None:
        if not config.GOOGLE_API_KEY:
            raise RuntimeError(
                "GOOGLE_API_KEY is not set. Create one at https://aistudio.google.com/apikey "
                "and add it to .env."
            )
        _client = genai.Client(
            api_key=config.GOOGLE_API_KEY,
            http_options=types.HttpOptions(
                timeout=config.LLM_TIMEOUT_MS,
                # One attempt per model. Retrying a busy model in place costs the demo
                # clock; the next model in the chain is the faster recovery.
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )
    return _client


def model_chain() -> list[str]:
    """Primary model first, then fallbacks, with duplicates removed."""
    chain = [config.LLM_MODEL, *config.LLM_FALLBACK_MODELS]
    return list(dict.fromkeys(name for name in chain if name))


def complete(
    prompt: str,
    *,
    system: str | None = None,
    response_schema: Any | None = None,
    temperature: float = 0.2,
) -> Completion:
    """Return the model's text response, failing over across the model chain.

    Inside `visitor_budget`, each model attempt first reserves its worst-case cost against
    the visitor's and the day's caps, and settles to the billed cost afterwards. A refused
    reservation returns the budget's stand-in, labelled offline, rather than raising: the
    strategist routes an exception to a human handoff, which is not the stand-in.

    Passing `response_schema` constrains the model to JSON matching that schema, which is
    how the recovery strategist returns a decision object rather than prose.

    Never returns an empty string. A model that answers with nothing has failed, and the
    caller cannot tell that apart from a model that answered badly, so the failover is
    made here rather than guessed at upstream.
    """
    call_kwargs: dict[str, Any] = {
        "system": system,
        "response_schema": response_schema,
        "temperature": temperature,
    }
    override = _complete_override.get()
    if override is not None:
        return Completion(
            text=override(prompt, **call_kwargs), live=False, offline_reason=OFFLINE_EVALUATOR
        )
    generation_config = types.GenerateContentConfig(
        system_instruction=system,
        temperature=temperature,
    )
    if response_schema is not None:
        generation_config.response_mime_type = "application/json"
        generation_config.response_schema = response_schema

    budget = _live_budget.get()
    input_bound = 0
    if budget is not None:
        if budget.offline_reason is not None:
            return _standin(budget, budget.offline_reason, prompt, **call_kwargs)
        if not config.GOOGLE_API_KEY:
            return _standin(budget, LIVE_MODEL_NOT_CONFIGURED, prompt, **call_kwargs)
    if budget is not None and budget.metered:
        if not durable_ledger_available():
            return _standin(budget, BUDGET_LEDGER_UNAVAILABLE, prompt, **call_kwargs)
        # Without an output ceiling there is no worst case to reserve. Thinking tokens count
        # against it, so it bounds the whole billed output.
        generation_config.max_output_tokens = config.LIVE_LLM_MAX_OUTPUT_TOKENS
        input_bound = _input_token_bound(prompt, system, response_schema)

    # Before any reservation: a missing key raises here and must not cost a visitor anything.
    client = _get_client()
    chain = model_chain()
    failures: list[str] = []

    for index, model in enumerate(chain):
        # Checked before reserving, so a run that stops on time holds no reservation: every
        # one already taken has been settled by the attempt that took it.
        if budget is not None and budget.out_of_time():
            return _standin(budget, DEADLINE, prompt, **call_kwargs)
        reservation: tuple[str, int] | None = None
        if budget is not None and budget.metered:
            reserved = _cost_micro_usd(model, input_bound, config.LIVE_LLM_MAX_OUTPUT_TOKENS)
            try:
                reservation_id, refusal = store.reserve_live_spend(
                    budget.visitor_id,
                    spend_day(),
                    reserved,
                    config.LIVE_LLM_VISITOR_BUDGET_MICRO_USD,
                    config.LIVE_LLM_DAILY_BUDGET_MICRO_USD,
                )
            except Exception:
                # Fail closed: no live call is made without a ledger to charge it to.
                logger.exception("live-model spend ledger unavailable; refusing the live call")
                reservation_id, refusal = None, BUDGET_LEDGER_UNAVAILABLE
            if reservation_id is None:
                return _standin(budget, refusal or BUDGET_LEDGER_UNAVAILABLE, prompt, **call_kwargs)
            reservation = (reservation_id, reserved)
        try:
            response = client.models.generate_content(
                model=model, contents=prompt, config=generation_config
            )
        except (errors.APIError, httpx.TimeoutException, httpx.TransportError) as exc:
            if budget is not None and reservation is not None:
                # An error response is not billed. A client-side timeout or a dropped
                # connection may have been, after the fact, so it keeps its worst case.
                billed = isinstance(exc, httpx.TimeoutException | httpx.TransportError)
                _settle(budget, model, reservation, reservation[1] if billed else 0)
            # A client-side read timeout is not an APIError and would otherwise skip the
            # whole chain, which is the failure this fallback exists to survive.
            status_code = getattr(exc, "code", None)
            status = status_code if isinstance(status_code, int) else type(exc).__name__
            failures.append(f"{model}:{status}")
            retryable = (
                isinstance(status_code, int) and status_code in RETRYABLE_STATUS
            ) or isinstance(exc, httpx.TimeoutException | httpx.TransportError)
            if retryable and index < len(chain) - 1:
                continue
            # Only a retryable failure on the last model has exhausted anything. A 400 or a
            # 404 stops on the first model by design, and calling that "exhausted" told the
            # audit log four models had been tried when none had. The log is the evidence
            # for the failover story, so it has to say which of the two happened.
            audit.record(
                "llm.exhausted" if retryable else "llm.unrecoverable",
                chain=chain,
                failures=failures,
            )
            raise
        except BaseException:
            # Unknown outcome: keep the worst case charged.
            if budget is not None and reservation is not None:
                _settle(budget, model, reservation, reservation[1])
            raise

        if budget is not None and reservation is not None:
            _settle(budget, model, reservation, _actual_cost_micro_usd(model, response, reservation[1]))
        elif budget is not None:
            _meter(budget, model, response)

        # An empty body is a failure, not an answer. Every call here passes a
        # response_schema, so no request has "no text" as its correct reply: a blocked
        # candidate, a safety stop and a truncated stream all arrive as response.text of
        # None, with no exception raised. Returning "" handed the caller something only it
        # could misinterpret, and the chain that exists for exactly this never fired.
        text = response.text or ""
        if not text.strip():
            failures.append(f"{model}:empty_response")
            if index < len(chain) - 1:
                continue
            audit.record("llm.exhausted", chain=chain, failures=failures)
            raise RuntimeError(
                f"every model in {chain} returned an empty response: {failures}"
            )

        if index > 0:
            # Evidence for the failure-recovery story: the agent kept working through a
            # provider outage rather than stalling.
            audit.record(
                "llm.failover", served_by=model, skipped=failures, primary=chain[0]
            )
        if budget is not None:
            budget.live_calls += 1
        return Completion(text=text, live=True)

    raise RuntimeError(f"no model in {chain} could be reached")


def available_models() -> list[str]:
    """List model ids this key can reach.

    Note that appearing here does not guarantee generateContent works: gemini-2.5-flash
    is listed by this endpoint and returns 404 when called.
    """
    return [m.name for m in _get_client().models.list()]
