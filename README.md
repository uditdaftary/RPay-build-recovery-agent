# PayUpPal

[![CI](https://github.com/uditdaftary/RPay-build-recovery-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/uditdaftary/RPay-build-recovery-agent/actions/workflows/ci.yml)

PayUpPal is a B2B receivables recovery agent for Indian small suppliers. For each debtor it decides whether to wait, reconcile a tax or bank-transfer gap, ask for payment, get a promise to pay, resolve a dispute, escalate under the MSMED Act, or hand off to a human.

This matters because calendar dunning (a nudge on day 7, firmer on day 15, a legal notice on day 30) sends the same escalation to everyone. A loyal buyer three days late gets it, a buyer who legitimately withheld TDS gets it, and so does a buyer who already paid by NEFT. In B2B, that can lose the supplier the next purchase order, and it sometimes asserts a statutory claim the supplier is not entitled to make.

## Live run and ablation

Two kinds of number appear in this repo, and they are not interchangeable. **Live** numbers come from real Gemini calls. **Offline** numbers come from `_deterministic_mock_llm`, a rule-based stand-in that needs no key and is reproducible. The live and ablation numbers come first because they are the evidence about the model. The offline table follows, labelled, because it is what the CI-checked benchmark reproduces.

**Live run, seed 2026.** One captured Gemini run (`runs/seed2026_live.json`) over a seeded synthetic book of 20 debtors:

- 18 of the 19 legal notices a day 7/15/30 calendar would send were withheld. The agent sent one.
- 6 accounts (30%) were routed to TDS or UTR reconciliation instead of a demand, and 2 (10%) were left alone: one by the model's choice, and one opted-out account that the envelope suppresses before any model call.
- Post-checks corrected 7 of 20 outputs.
- 3 of the 8 adjudication-matrix cases were credited.

Live runs are not repeatable. Two later runs at this seed disagreed on 2 of 19 debtors. One of those two debtors was answered by `gemini-3.5-flash` in the first run; on the 18 debtors both runs got from Flash-Lite they disagreed on 1. The captured run (serving model unknown) differed from them on 1 to 3. The notice count across the three was 1, 2 and 3.

**Ablation, four seeds.** How much does the live model add beyond the deterministic envelope? [`ABLATION.md`](ABLATION.md) compares four arms under the same envelope and post-checks: the live model, the offline stand-in, a calendar that proposes with the envelope vetoing (no strategist), and the plain calendar. Over seeds 2026, 7, 42 and 1729 (78 calendar notices):

| Arm | Legal notices withheld | Notices to protected accounts | Archetype accuracy |
|---|---|---|---|
| Calendar | 0 | 53 | 0 of 56 |
| Calendar with the envelope, no strategist | 34 (44%) | 21 | 13 of 56 |
| Offline stand-in | 78 (by construction) | 0 | 56 of 56 (circular) |
| Live Gemini (3.5 Flash-Lite) | 68 (87%) | 1 | 45 of 56 |

The live model routed 28 of the 29 accounts labelled for reconciliation (a TDS or off-rail invoice and no dispute) to reconciliation, which the envelope alone cannot do, but the rule-based stand-in does the same, and the harness has no outcome simulator to reward judgment, so nothing here is attributable to the model specifically. The model added nothing on the cases the envelope already forces, never waited on a reliable late payer (0 of 9), and still sent 10 notices. These live runs were served almost entirely by `gemini-3.5-flash-lite`, because the primary models were overloaded and then out of free-tier daily quota, so read them as Flash-Lite behaviour. Four seeds and 75 model-reachable decisions is a small sample; the limitations are in `ABLATION.md`.

**Offline stand-in, seed 42.** The same comparison with the stand-in in place of a model, on a seeded book of 70 invoices across 20 debtors (₹6.29 crore). It shows the pipeline and the baseline, not model behaviour:

| Metric | Agent (offline stand-in) | Calendar baseline |
|---|---|---|
| Debtors deliberately left alone (`WAIT`) | 10% (2/20) | 0% |
| Debtors routed to TDS / UTR reconciliation instead of a demand | 40% (8/20) | 0% |
| Statutory escalations sent | 0 | 20 |
| Outreach touches | 16 | 20 |

The baseline escalates the whole book by construction, so the 0 versus 20 escalation count proves little alone, and the stand-in has no escalation branch at all. The 8-case adjudication matrix is the stronger comparison (see [Evaluation](#evaluation)).

## How the agent decides

The model never acts on its raw output. Every decision passes through four layers, and each boundary is enforced in code, not just requested in the prompt.

```
ledger (debtor + open invoices + supplier)
        |
        v
1. Policy envelope (app/envelope.py)           deterministic: permitted strategies,
        |                                       excluded strategies with reasons
        v
2. Strategist (app/strategist.py, app/llm.py)  Gemini structured output against a Pydantic
        |                                       schema, then re-checked against the envelope
        v
3. Message drafting (app/messages.py)          statute-aware copy, anti-dark-pattern filter
        |
        v
4. Dispatch (app/pipeline.py, app/operator.py) kill switch checked per send; review-required
        |                                       decisions go to a human queue
        v
debtor resolution page /r/{invoice_id}: pay (Razorpay) / promise a date / dispute
        |
        v
payment.captured webhook -> raw-byte HMAC check -> idempotent settlement -> chasing stops
```

**1. Deterministic policy envelope.** Before the model sees anything, `evaluate_envelope` works out which strategies are permitted and records a reason for each one it excludes. The rules:

- An opted-out debtor gets `WAIT` only, with no channel.
- An open dispute bars payment demands and escalation.
- A trading-category supplier cannot cite MSMED s.15/16.
- Invoices with TDS withheld or paid off-rail are routed to `RECONCILE`.
- High-value accounts are protected from escalation.
- A contact cooldown and an intensity cap apply.
- Money asks are barred while a promise to pay is open.

**2. LLM strategist with schema-validated decisions.** `decide_for_debtor` decides once per debtor, across all of that debtor's open invoices. The prompt is built from `agent_view(debtor)`, which strips the hidden behaviour parameters the synthetic ledger uses as ground truth. The model returns a `StrategistDecision` with:

- strategy, channel, language and tone
- an ask in integer paise
- a deadline as a real `date`
- reasoning and a confidence score
- `rejected_actions`: the alternatives it considered, and why it rejected each

The code then re-checks the decision:

- An excluded strategy is replaced by the safe fallback (`HUMAN_HANDOFF`) and logged as `envelope.violation_intercepted`.
- An ask outside the pre-authorised band is clamped into `[min_ask, collectible]`.
- A stray field is dropped: an ask on a strategy that requests no money, a channel or deadline on a no-contact strategy, or a deadline already in the past.

Each correction is logged and sets `review_required`, which later steps cannot clear.

**3. Message generation and anti-dark-pattern filter.** Drafts are written in English or Hinglish. Copy is checked for prohibited coercive or false-legal phrasing. Statutory interest and due dates are computed in code (`app/statute.py`, `app/messages.py`); the model does not produce them.

**4. Human review and kill switch.** Review-required decisions wait in an operator queue. A master kill switch (`/api/operator/kill-switch`) blocks outbound dispatch, and the pipeline checks it before every send. Every step writes an append-only audit event (`decision.made`, `envelope.*`, `strategist.*`). Cooldowns and open promise windows are rebuilt from that log, so the log feeds later decisions as well as recording them.

## Evaluation

```bash
python run_experiment.py --seed 42                     # table
python run_experiment.py --seed 42 --output markdown
python run_experiment.py --seed 42 --output json --save runs/report.json
python run_experiment.py --seed 42 --live-llm          # real Gemini decisions; needs GOOGLE_API_KEY
```

**What it runs.** `app/ledger.py` generates a seeded synthetic ledger, so the same seed always gives the same book. Seed 42 is pinned to fingerprint `7c1314468565fc3d`, and drift fails the build. The ledger includes:

- TDS withholding
- off-rail UTR payments
- disputes
- partial settlements
- opted-out debtors
- a trading-category supplier

The agent and `app/baseline.py` each decide for every debtor with open invoices. The run writes to an isolated temporary audit log, so it never touches live state.

**Offline mode is a stand-in for the model.** Without `--live-llm`, the LLM call is replaced by `_deterministic_mock_llm`, a rule-based solver. It reads the same prompt sections the model gets: debtor profile, invoices, supplier and envelope. This keeps the run reproducible and free. Everything downstream is the real code path: the envelope, schema validation, post-checks and audit records. Live mode is not repeatable, because the model can choose differently on the same seed.

**What it measures:**

- the strategy distribution for the agent and for the baseline
- the `WAIT` restraint share
- the reconciliation routing share
- escalations the baseline sent and the agent did not
- outreach touches per ₹1 lakh of collectible balance
- portfolio totals: naive outstanding, and collectible net of TDS and off-rail payments

**How failure is defined.** The adjudication matrix has 8 archetypes:

- TDS deducted
- off-rail NEFT payment
- active dispute
- trader-ineligible supplier
- VIP relationship
- opted-out debtor
- reliable late payer
- complex mixed-state account

A case's verdict is credited only when all four conditions hold:

1. The debtor has the target invoice state.
2. The agent diverged from the baseline.
3. The agent chose a strategy that the archetype is about.
4. The case's mechanism check holds. This stops, for example, an opt-out `WAIT` from passing as reliable-payer restraint.

If any condition fails, the row reads `N/A (case does not reproduce at this seed)` and the authored verdict is withheld. `test_experiment.py` feeds deliberately mislabelled cases through this gate and checks that they are rejected. With the offline stand-in at seed 42, all 8 reproduce: seven are agent wins, and the mixed-state account is deferred to human review. The cases are pinned to seed-42 debtor IDs, so other seeds reproduce fewer; the live run at seed 2026 credits 3 of 8.

## Failure modes we found and fixed

The worst of these passed every test while the system was confidently wrong.

- **A legal demand overstated by ₹95,253.** MSMED s.16 compound interest was computed once, on the debtor's aggregate balance, against a single invoice's statutory clock. On a two-invoice probe that inflated the demand by ₹95,253. Interest is now summed per invoice, each from its own acceptance-derived due date, in exact Decimal paise.
- **Falling back to `WAIT` disguised an outage as restraint.** `WAIT` is this system's word for deliberate judgment. There are three failure paths: an unreachable model, unparseable output, and an intercepted policy violation. All three now go through one `_safe_fallback`, which returns `HUMAN_HANDOFF`. Each path is logged under its own event (`strategist.model_unavailable`, `strategist.parse_failed`, `envelope.violation_intercepted`) with a confidence of 0.0 or 0.5, so a run can be filtered down to the decisions the model actually made.
- **Brittle structured output voided sound decisions.** The prompt leaves `rejected_actions` free-form, so it is the field most likely to come back wrong. It used to be validated with the rest of the decision, and one bad entry discarded a valid strategy, ask and reasoning. Each entry is now validated against `RejectedAction` on its own. Bad entries are dropped and recorded as `strategist.rejection_discarded`.
- **The failover chain missed the failure it was built for.** The four-model Gemini chain caught `APIError`, but a client-side `httpx.ReadTimeout` is not an `APIError`, and a demo hung. The chain now catches `httpx.TimeoutException` and `TransportError` as well, with one attempt per model under `LLM_TIMEOUT_MS`.
- **The test suite could have truncated the production audit log.** The agent reads that log back for cooldowns and promise windows. `conftest.py` now clears `DATABASE_URL` for the whole session. Destructive store tests run only against a separate `STORE_TEST_DATABASE_URL`.

[`bugs.md`](bugs.md) is the running adversarial-review ledger: 65 findings, 48 resolved and 17 open, none of them critical. The open items are written up as fully as the fixed ones, including a payment-claim race under Postgres READ COMMITTED.

## Quickstart

Requires Python 3.12+ (the ruff target in `pyproject.toml`).

```bash
git clone https://github.com/uditdaftary/RPay-build-recovery-agent.git
cd RPay-build-recovery-agent
pip install -r requirements.txt
cp .env.example .env
```

`app/config.py` refuses to import unless `RAZORPAY_KEY_ID` and `RAZORPAY_KEY_SECRET` are set. The placeholder values in `.env.example` satisfy that check, so the commands below need no real keys and no network:

```bash
python -m pytest                        # durable-store checks skip without STORE_TEST_DATABASE_URL
python run_experiment.py --seed 42      # offline benchmark
python -m app.ledger --seed 42 --check  # ledger self-check
python verify_all.py                    # tests, ruff, ledger fingerprint, benchmark, leak scan
```

To run the web app with visitor live mode, add `VISITOR_COOKIE_SECRET` to `.env`, and either `DATABASE_URL` or `LIVE_LLM_ALLOW_EPHEMERAL_BUDGET=1`. Without them the app still runs, with visitor live mode off. Generate a secret with `python -c "import secrets; print(secrets.token_urlsafe(48))"`.

```bash
python -m uvicorn app.server:app --reload --port 8000
```

| Route | Purpose |
|---|---|
| `/` | Landing page, with a link to a live debtor page |
| `/demo` | Guided demo: six steps on one seeded debtor, each the real output of the engine (the debtor, the envelope's locked strategies, the decision, the drafted message, the debtor's page, the logged decision, and the calendar baseline against the agent). Always reachable |
| `POST /demo/enter` | The demo's last step. Sets the `payuppal_demo_done` cookie and redirects to `next`, which must be exactly `/app`, `/operator` or `/results` (anything else goes to `/app`) |
| `POST /api/demo/decision` | The demo's decision, message and log row. The only demo path that reaches the model: it spends the visitor's live budget (an operator is metered, not capped), and it only decides and drafts, in a scratch audit log, with no queue write and no send. Without a live budget the stand-in answers |
| `/app` | The invoice list and the way into the operator console and the results, on the synthetic seeded ledger. Needs the demo cookie or the operator key |
| `/r/{invoice_id}` | Debtor resolution page: pay, promise or dispute. A door the invoice's state rules out (settled, disputed, nothing owed), or that the demo has switched off, is shown shut with the reason |
| `/operator` | Review queue, kill switch state, decision log, audit export. Needs the demo cookie or the operator key. Without a key it is read only and contact details are redacted |
| `/api/operator/queue`, `/api/operator/export` | The same data as JSON or CSV. Without a key: redacted, the oldest 25 queue items and the newest 500 audit events |
| `POST /api/operator/kill-switch`, `/approve`, `/reject`, `/api/mandate/simulate-webhook` | Operator actions. Each needs `OPERATOR_API_KEY`; without it they return 401 |
| `/results` | Benchmark dashboard. Needs the demo cookie or the operator key. `?live_llm=true` asks Gemini, charged to the visitor's budget; any other `seed` or `as_of` needs the operator key. The badge and each matrix row say whether a live model, the stand-in or a fixed policy rule decided it |
| `/health` | Health check |

`/app`, `/operator` and `/results` answer 303 to `/demo?next=<page>` until the visitor has finished the demo (the cookie) or sends a verified operator key. That is a UX step so a first visit meets the explanation before the console, not access control: the cookie is unsigned, `/`, `/demo`, `/r/*`, `/api/*`, `/health` and static files are never gated, and every route that changes state keeps its own check. A key is carried onto the nav links only when it came in the URL query, never from a header.

### Visitor mode

The site is meant to be opened by anyone with the link. After the guided demo, a visitor without the operator key can read everything the operator sees, minus contact details, and can change nothing the operator sees.

On the resolution page a visitor can pay (Razorpay test mode), promise a date or raise a dispute. Each visitor's actions land in their own sandbox, keyed by the signed visitor cookie described below. A visitor sees the seeded ledger plus their own changes, never another visitor's and never the operator's. Their audit rows are kept out of the operator's log, and the agent never reads them. A payment still settles through the webhook: `create-order` records which sandbox owns the order, and the webhook credits that sandbox only. Sandboxes expire after 7 days. Each one holds at most 500 audit rows and 25 orders; past either limit the page's buttons return 429. With the operator key, the same endpoints act on the real state.

Live model decisions are open to visitors too, with a spend limit, through `/api/results?live_llm=true` and the guided demo's `POST /api/demo/decision`. Each visitor gets a random id in a signed, `HttpOnly`, `SameSite=Lax` cookie. Every live call reserves its worst-case cost before it is made: the prompt's byte length plus the output ceiling (which includes thinking tokens), at the model's price. It then settles to the billed usage. A visitor is capped at USD 0.15 for the cookie's lifetime, and all visitors together at USD 1.00 per UTC day. Once a reservation is refused, the rest of that run is answered by the deterministic stand-in.

Visitor live mode turns itself off, logging why, rather than run unsafely:

- Without `DATABASE_URL` the spend ledger would live in each process, so on serverless every instance would get its own daily cap. Visitor runs get the stand-in, labelled `budget_ledger_unavailable`, unless `LIVE_LLM_ALLOW_EPHEMERAL_BUDGET=1` opts in for local development.
- Without `VISITOR_COOKIE_SECRET` no visitor can be identified, so none can be charged. Visitor runs get the stand-in, labelled `visitor_identity_unavailable`. Without an identity there is no sandbox either, so a visitor's pay, promise and dispute return 409 with a message saying so; the resolution page still renders, with every door shut and the reason shown, and the webhook still settles operator orders.
- A run stops going live at `LIVE_LLM_RUN_DEADLINE_SECONDS` (45, under the 60 s function limit in `vercel.json`). No model attempt starts unless it would time out first. The rest of the run is labelled `deadline`.

An operator with the key is never capped, so a demo cannot be cut off by visitor spend. Each operator call's billed cost is logged instead.

Every decision says which it was. `/api/results` returns `live_mode` (`live`, `offline` or `mixed`), a per-decision `decision_provenance` list with `live` and `offline_reason`, and the visitor's `cap_usd`, `remaining_usd` and `live_available`.

Anything beyond the offline benchmark needs real configuration. Every variable is listed here and in `.env.example`.

| Variable | Needed for |
|---|---|
| `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` | Real checkout (Razorpay test mode) |
| `RAZORPAY_WEBHOOK_SECRET` | Verifying `payment.captured` webhooks |
| `GOOGLE_API_KEY`, `LLM_MODEL`, `LLM_FALLBACK_MODELS` | `--live-llm` and live strategist decisions |
| `OPERATOR_API_KEY` | Operator actions and unredacted views. No default; unset, every action returns 401 and every view is redacted |
| `VISITOR_COOKIE_SECRET` | Signing the visitor cookie the live budget is charged to. At least 32 characters. Unset, visitor live mode is off and a visitor's pay, promise and dispute return 409 (the operator key still works) |
| `LIVE_LLM_VISITOR_BUDGET_USD` | Live-model spend per visitor (default `0.15`) |
| `LIVE_LLM_DAILY_BUDGET_USD` | Live-model spend across all visitors per UTC day (default `1.00`) |
| `LIVE_LLM_MAX_OUTPUT_TOKENS` | Output ceiling on a budgeted call, thinking included (default `8192`) |
| `LIVE_LLM_RUN_DEADLINE_SECONDS` | Wall-clock limit on one live run (default `45`) |
| `LIVE_LLM_ALLOW_EPHEMERAL_BUDGET` | `1` lets visitor live calls use an in-process spend ledger when `DATABASE_URL` is unset. Local development only |
| `DATABASE_URL` | Postgres for the audit log, invoice state, kill switch and review queue. Unset, these use a local file and process memory |
| `SEND_MODE`, `RESEND_API_KEY`, `FROM_EMAIL`, `ALLOWED_RECIPIENT` | Live email. Every message is redirected to the one allowlisted address |

## Repository layout

```
app/envelope.py        policy envelope (stage 1)
app/strategist.py      LLM strategist, schema, post-checks, safe fallback (stage 2)
app/llm.py             Gemini client with model failover chain
app/messages.py        message drafting and anti-dark-pattern filter (stage 3)
app/pipeline.py        batch pipeline: decide, draft, kill-switch check, queue or dispatch
app/operator.py        review queue, kill switch, audit export
app/statute.py         MSMED s.15/16 interest and s.43B(h)
app/disputes.py        dispute classification and statutory clock reset
app/baseline.py        calendar dunning baseline
app/ledger.py          seeded synthetic ledger generator and fingerprint
app/audit.py, store.py append-only audit log; optional Postgres persistence
app/server.py          FastAPI routes, Razorpay webhook, resolution page, demo gate
app/demo.py            guided demo: one seeded debtor through the real engine, provenance labels
run_experiment.py      agent vs baseline evaluation harness
run_ablation.py        live vs stand-in vs envelope-only ablation runner and scorer
ABLATION.md            ablation design, expectation, results and limitations
verify_all.py          five-gate verification script
test_*.py              test suites
ARCHITECTURE.md        detailed component notes
bugs.md                defect ledger
```
