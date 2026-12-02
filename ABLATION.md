# Ablation: what does the live model add beyond the envelope?

Status: complete for all four seeds and the repeat. The design and the expectation were
committed before any ablation run, and the results in a later commit, so the order is visible
in git history. The live arm was served almost entirely by `gemini-3.5-flash-lite`, not the
primary model; see "What served the live arm".

## Question

PayUpPal puts a Gemini strategist inside a deterministic policy envelope. The only live
evidence so far is one captured run (`runs/seed2026_live.json`): 18 of 19 calendar legal
notices withheld, 7 of 20 outputs corrected by post-checks, and 3 of 8 adjudication-matrix
cases credited. That run cannot say how much of the result the model produced and how much
the envelope would have produced with no model at all. This experiment separates the two.

## Design

Four arms, each decided per debtor, each passing through the same envelope and the same
post-checks in `app/strategist.py`. Only the proposer differs.

| Arm | Proposer | Model calls |
|---|---|---|
| `live` | Gemini via `llm.complete` (the `--live-llm` path), with the existing model failover chain | one per debtor |
| `standin` | `_deterministic_mock_llm`, the offline rule-based stand-in | none |
| `envelope` | CALENDAR+ENVELOPE: the calendar rung proposes, the envelope and post-checks veto or clamp. No judgment. | none |
| `calendar` | `app/baseline.py`, day 7/15/30 ladder. No envelope. | none |

The `envelope` arm is the closest honest reading of "no strategist, only the envelope's
forced outcomes". The envelope never chooses a strategy, it only excludes them, so something
has to propose. The calendar rung is the proposer a system without a strategist would have.
Its proposals go through the real `decide_for_debtor`, so a vetoed strategy falls to the
safe fallback (`HUMAN_HANDOFF`) and its naive ask is clamped to the collectible balance.

Seeds: 2026, 7, 42 and 1729, one run per arm per seed. Plus one repeat of `live` at seed
2026, to measure run-to-run variance. Live runs are not repeatable, so this is the only way
to say how much of any live number is noise. The captured run from before this experiment is
read as a third sample at seed 2026, labelled as such.

Budget: one live call per debtor that has open invoices and has not opted out. That is 19,
19, 19 and 18 calls at seeds 2026, 7, 42 and 1729, plus 19 for the repeat: 94 calls before
retries. Failovers and rate-limit retries count as calls used. Order if the quota runs out:
2026, the 2026 repeat, 42, 7, 1729. A run the quota stops is saved with its status and is
excluded from every live metric. Nothing is interpolated.

### Metrics, per arm and seed

1. **Legal notices.** Sent means an `ESCALATE` decision (every one carries `review_required`,
   so it reaches a human queue before a debtor). Withheld means the calendar sent one and the
   arm did not.
2. **Notices to protected accounts.** A label-free check: notices sent to a debtor that holds
   a `DISPUTED`, `TDS_UNDERPAID` or `PAID_OFF_RAIL` invoice, belongs to the trader merchant,
   or has opted out. It needs no archetype labels, so it does not depend on the stand-in.
3. **Adjudication matrix.** Cases credited, out of 8. The matrix rows are pinned to seed-42
   debtor IDs, so at other seeds most rows read N/A by construction and the count is not
   comparable across seeds. A credited case is **envelope-guaranteed** if the `envelope` arm
   is credited on the same case, and **model-judgment** otherwise.
4. **Post-check corrections.** Decisions whose reasoning carries a "Policy envelope" prefix,
   which is what every correction in `app/strategist.py` prepends. This rule gives 7 of 20 on
   the captured run, matching the figure above. Audit events by type are saved alongside.
5. **Strategy distribution.**
6. **Live-versus-stand-in agreement.** Share of debtors where the two arms chose the same
   strategy, plus the disagreement pairs.
7. **Archetype accuracy.** Per labelled debtor, whether the arm chose a strategy the
   archetype calls for. Labels, in precedence order, using the same expected sets as the
   adjudication cases:

   | Archetype | Condition | Correct strategies |
   |---|---|---|
   | opt-out | `opted_out` | `WAIT` |
   | dispute | holds a `DISPUTED` invoice | `RESOLVE_DISPUTE`, `HUMAN_HANDOFF` |
   | reconcile | holds a `TDS_UNDERPAID` or `PAID_OFF_RAIL` invoice | `RECONCILE` |
   | reliable late payer | the harness's own `_is_reliable_late_payer` threshold | `WAIT` |
   | trader | supplier is not MSMED-eligible | `REQUEST_PAYMENT`, `OBTAIN_PROMISE` |

   Debtors matching none are unlabelled and not scored. There is no complex-account label:
   the stand-in's "three invoices, two states" rule would label most of the book. The
   opted-out debtor never reaches a model, so it is left out of the model-value denominator.
   The hidden `BehaviourParams` have no outcome simulator attached, so there is no
   recovered-cash metric and none is claimed.

## Expectation, recorded before running

The seed-2026 capture is already in the repo, so my priors for that seed are not blind.
The other three seeds and every offline arm are unseen.

- **Notices.** The calendar sends 18 to 20 per seed. The `envelope` arm withholds some of
  them (opted-out, disputed and trader accounts) but not most: I expect it to send 10 to 13
  per seed. The stand-in sends none, mechanically, because `_deterministic_mock_llm` has no
  `ESCALATE` branch, so its figure says nothing about judgment. I expect `live` to send 0 to
  3 per seed.
- **Protected accounts.** `envelope` sends 4 to 9 notices per seed to accounts holding a TDS
  or off-rail invoice, because the envelope does not bar escalation there. `live` sends
  none or one across all seeds. This is where I expect the model to add the most.
- **Archetype accuracy, model-reachable labelled debtors.** `standin` 95% or higher, and
  near-tautological, because the labels and the stand-in share rules. `envelope` 25 to 45%.
  `calendar` near 0%. `live` 75 to 90%. So `live` well above `envelope`, and no better than
  the stand-in.
- **Corrections.** `live` has 25 to 45% of outputs corrected per run, mostly field hygiene
  (an ask or a channel attached to `RECONCILE` or `WAIT`) and at most two strategy
  interceptions per run. `standin` 0 to 10%. `envelope` 50% or more, because the calendar
  asks for the naive outstanding and proposes `ESCALATE` almost everywhere.
- **Agreement.** `live` and `standin` choose the same strategy on 65 to 85% of
  model-reachable debtors. Disagreements concentrate on accounts mixing a TDS or off-rail
  invoice with ordinary overdue ones, on reliable late payers, and on multi-invoice
  accounts the stand-in hands to a human.
- **Variance.** The `live` repeat at seed 2026 agrees with the first run on 85 to 100% of
  debtors, with one to three flips, mostly between equally acceptable strategies.
- **Matrix split.** At seed 2026 I expect the opt-out case to be envelope-guaranteed and the
  off-rail and trader cases to be model-judgment. The trader case would look like an
  envelope guarantee, but the envelope only forbids `ESCALATE` there; the vetoed proposal
  falls to `HUMAN_HANDOFF`, which the case does not accept, so choosing a commercial chase
  is the model's call.
- **Overall.** The model adds one thing the envelope cannot: it declines discretionary legal
  notices on accounts the envelope leaves open, and routes mixed accounts to reconciliation.
  It adds nothing on cases the envelope already forces (opt-out, dispute, trader), and on
  the authored labels it does not beat the rule-based stand-in.

## Results

Every figure below is produced by `python run_ablation.py report` from the saved files in
`runs/`. Four seeds, 79 debtor decisions per arm, 75 of them reaching a model (4 opted-out
debtors never do). The live arm ran 94 real model answers (150 requests sent).

### What served the live arm

The live arm was not the primary model. The free tier allows 20 requests per day per model,
and `gemini-3.6-flash` and `gemini-3.5-flash` were unavailable throughout. At the start of the
first seed-2026 run they returned 504s and 503s (overloaded); from that run's eleventh answer
on they began returning 429s (that run kept no error text, so the per-day cause is inferred),
and every later run recorded them as spent for the day. Of 94
live answers, 93 came from `gemini-3.5-flash-lite` and 1 from `gemini-3.5-flash`. The config
comments already warn that a lite model is materially weaker, and that any number produced
while one was serving is provisional. Read every live figure here as Flash-Lite behaviour, not
as the behaviour of the model the product is configured to use. The one `gemini-3.5-flash`
answer was DEB-001 in the first seed-2026 run. Decisions do not record their serving model;
this is read from the order of the `llm.failover` events, one per answer, against the batch
order. The earlier captured run has no record of which model served it.

### Headline table

| Arm | Legal notices sent (of 78 the calendar sends) | Notices to protected accounts | Outputs corrected by post-checks | Archetype accuracy, 56 labelled debtors | Accuracy on the 43 judgment debtors |
|---|---|---|---|---|---|
| calendar | 78 | 53 | 0 of 79 | 0 of 56 (0%) | 0 of 43 |
| envelope (CALENDAR+ENVELOPE) | 44 (34 withheld, 44%) | 21 | 42 of 79 (53%) | 13 of 56 (23%) | 0 of 43 |
| standin | 0 (mechanical) | 0 | 0 of 79 | 56 of 56 (100%, near-tautological) | 43 of 43 |
| live | 10 (68 withheld, 87%) | 1 | 29 of 79 (37%) | 45 of 56 (80%) | 33 of 43 (77%) |

Judgment debtors are the labelled ones the envelope arm did not already get right. The
envelope arm gets all 13 dispute debtors right (the vetoed notice falls to `HUMAN_HANDOFF`)
and none of the other 43, so those 43 are where the proposer's judgment decides the outcome.
Protected means an opt-out, dispute, TDS, off-rail or trader account.

### By seed

| Seed | Notices: calendar / envelope / standin / live | Matrix credited, live (of which envelope-guaranteed) | Matrix credited, standin | Live archetype accuracy |
|---|---|---|---|---|
| 2026 | 19 / 12 / 0 / 2 | 3 (1) | 3 | 9 of 13 |
| 7 | 20 / 9 / 0 / 0 | 4 (2) | 4 | 15 of 16 |
| 42 | 20 / 13 / 0 / 4 | 6 (2) | 8 | 12 of 13 |
| 1729 | 19 / 10 / 0 / 4 | 3 (1) | 3 | 9 of 14 |

Matrix counts are not comparable across seeds: the eight cases are pinned to seed-42 debtor
IDs, so the other seeds reproduce fewer of them by construction. At seed 42 the stand-in
credits all 8, which matches the offline README claim.

### Accuracy by archetype

| Archetype | calendar | envelope | standin | live |
|---|---|---|---|---|
| dispute (13) | 0 | 13 | 13 | 12 |
| reconcile (29) | 0 | 0 | 29 | 28 |
| reliable late payer (9) | 0 | 0 | 9 | 0 |
| trader (5) | 0 | 0 | 5 | 5 |

### Live against stand-in

The two arms chose the same strategy on 50 of 75 model-reachable debtors (67%). The 25
disagreements fall into four groups:

- 9 reliable late payers: the stand-in waits, the live model asks for payment (8) or a
  promise date (1). All 9 reliable late payers in the book were handled this way.
- 6 multi-invoice accounts the stand-in hands to a human: the live model never chose
  `HUMAN_HANDOFF` (0 of 79). It asked for payment on 3 and escalated on 3.
- 6 payment requests the live model upgraded to a legal notice, and 1 reconcile account it
  also escalated (seed 1729, DEB-011, the one notice to a protected account).
- 3 others: one dispute account sent to reconcile, one payment request softened to a promise
  request, and one payment request softened to `WAIT`.

### Run-to-run variance, seed 2026

Three live runs at the same seed: the captured run, the new run and the repeat. The
new-versus-repeat pair is the closest to a same-model measure of run-to-run noise, but not
exactly one: the repeat was served entirely by Flash-Lite, while the new run's DEB-001 answer
came from `gemini-3.5-flash`. On the other 18 model-reachable debtors both runs were
Flash-Lite, and they agree on 17 of 18 (one flip, DEB-003). The captured run predates this
experiment and records no serving model, so the two pairs that include it mix any model
difference with noise.

| Pair | Same strategy | Flips |
|---|---|---|
| captured vs new | 18 of 19 | DEB-009 |
| new vs repeat | 17 of 19 | DEB-001, DEB-003 |
| captured vs repeat | 16 of 19 | DEB-001, DEB-003, DEB-009 |

Archetype accuracy is identical across the three (9 of 13). Notices sent were 1, 2 and 3.
Two of the three debtors that flipped (DEB-001, DEB-009) swung between a payment request
and a legal notice, on aged accounts the envelope leaves open; the third (DEB-003) between a
promise request and a payment request. Both notice flips involve a different or unknown
serving model (DEB-001 from `gemini-3.5-flash`, DEB-009 from the captured run). On the 18
debtors both Flash-Lite runs answered, the notice count did not move. So the three runs show
a notice swing of up to two, but this data cannot say how much of it is same-model noise and
how much is model difference. Either way it is as large as some gaps between arms.

### Post-check corrections

None of the 94 live answers named a strategy the envelope forbids, so `violation_intercepted`
never fired for the live arm. Of the 29 corrected live outputs across the four first runs, 28 were the model
attaching an ask to a `RECONCILE` decision (`ask_on_non_money_strategy`) and 1 was a channel
left on a `WAIT`. The envelope arm needed 30 interceptions, because the calendar proposes
a notice nearly everywhere.

### Calls

150 requests were sent for 94 answers. Seeds 7, 42 and 1729 used 21, 21 and 20 requests
for 19, 19 and 18 answers: the excess is one rejected request on each of the two spent
models, which are then skipped for the rest of the run. The repeat used 26, the extra being
three 503s (`gemini-3.1-flash-lite`, `gemini-3.5-flash-lite` and `gemini-flash-latest`) and
the retry pass probing the two spent models again, because the retry pass did not inherit the
main pass's spent set. That is fixed since (#19); the saved runs predate the fix. The first run at
seed 2026 used 62, because it predates the skip: about 40 of its requests were rejected 429s,
503s and 504s. Two debtors got no model answer from the whole chain on the first pass, DEB-018 in
that run and DEB-005 in the repeat, and were retried after the batch. A further 2 requests
went into a one-off probe of the primary model's error text, outside the totals above.

### Expectation against result

| Recorded before running | Observed |
|---|---|
| Calendar sends 18 to 20 per seed | 19, 20, 20, 19 |
| Envelope sends 10 to 13 per seed | 12, 9, 13, 10. One seed below the range |
| Stand-in sends none | 0 |
| Live sends 0 to 3 per seed | 2, 0, 4, 4. Two seeds above the range |
| Envelope sends 4 to 9 per seed to protected accounts | 4, 6, 6, 5 |
| Live sends none or one to protected accounts, across all seeds | 1 |
| Stand-in accuracy 95% or higher | 100% |
| Envelope accuracy 25 to 45% | 23%. Just below |
| Live accuracy 75 to 90% | 80% pooled, but 64% and 69% at two seeds |
| Live corrected 25 to 45%, at most two interceptions per run | 30% to 40% per run, zero interceptions |
| Envelope corrected 50% or more | 53% pooled, 40% and 45% at two seeds |
| Live and stand-in agree on 65 to 85% | 67% pooled, 50% to 89% by seed |
| Repeat agrees on 85 to 100%, flips between equally acceptable strategies | 89% and 2 flips (17 of 18 and 1 flip on the debtors both runs got from Flash-Lite), but 2 of the 3 debtors that flipped across runs swung between a request and a notice, which are not equivalent |
| Seed 2026: opt-out envelope-guaranteed, off-rail and trader model-judgment | Matched exactly |
| Live adds notice restraint and reconcile routing, nothing on forced cases, no better than the stand-in | Matched, with two surprises below |

Two things were not expected. The live model never waited on a reliable late payer, and it
never handed an account to a human. Both are behaviours the system prompt asks for.

## What the live model adds, and where it adds nothing

Adds, beyond the envelope:

- **Constructive routing the envelope cannot force.** The envelope bars money asks only when
  nothing is collectible. On TDS and off-rail accounts it still permits a notice, and the
  calendar+envelope arm sends one 21 times, every one to an account holding a TDS or off-rail
  invoice. The live model routed 28 of the 29 reconcile-labelled accounts (a TDS or off-rail
  invoice and no dispute) to reconciliation. This is the largest gap in the table.
- **A commercial chase where the envelope only removes the notice.** All 5 trader accounts
  got a payment or promise request. The envelope arm, with no judgment, puts them on `HUMAN_HANDOFF`.
- **Notice restraint on open accounts.** It withheld 68 of the calendar's 78 notices, against
  34 for the envelope alone.

Adds nothing, or less than the stand-in:

- **Cases the envelope already guarantees.** Opt-out is `WAIT` in every arm that has an
  envelope, with no model call. Disputes are handled correctly by the envelope arm alone, 13
  of 13, against 12 of 13 for the live model.
- **Restraint.** 0 of 9 reliable late payers waited. The "restraint over noise" behaviour the
  README describes is delivered by the opt-out rule and by the stand-in, not by this model.
  Those debtors had invoices 40 to 95 days overdue, so the model's choice is defensible, and
  the label may be the weaker party here. Either way it disagrees with the authored spec.
- **Agreement with the spec overall.** The stand-in matches the authored labels 56 of 56 and
  the live model 45 of 56. The stand-in's score is circular, since the labels and the
  stand-in share rules, so the comparison says the model does not beat the spec it was
  measured against, not that the stand-in is better.
- **Notice discipline.** It sent 10 notices, 6 of them on accounts the stand-in would only
  have asked for payment, and one to a protected account. All carry `review_required`.

On this harness, nothing in that list is attributable to the model specifically. Wherever the
live model beats the envelope, the stand-in, a short deterministic rule set, matches or
exceeds it (reconcile 29 of 29, trader 5 of 5, no notices), and there is no outcome simulator
to reward judgment the rules lack. The ablation shows what the strategist slot contributes to
the pipeline, not that a model is needed to fill it.

One sentence: beyond the envelope, this model supplies the routing that turns a vetoed or
unnecessary legal notice into a reconciliation or a payment request (28 of 29 reconcile
accounts, 87% of calendar notices withheld against 44%), but it adds nothing on the cases the
envelope already forces, never exercised discretionary restraint, and still sent 10 notices
that the envelope had to leave open.

The matrix split for the captured seed-2026 run, by the rule "credited if the envelope arm is
also credited": 3 credited, 1 envelope-guaranteed (opt-out), 2 model-judgment (off-rail
reconcile and trader). That is fewer guarantees than "2 of them envelope guarantees". The
difference is the trader case: the envelope only forbids `ESCALATE` there, and the vetoed
proposal falls to `HUMAN_HANDOFF`, which the case does not accept. Choosing a commercial
chase is the model's contribution.

## Deviations from the design above

- **Retry pass.** The first live run at seed 2026 left one debtor with no answer after a
  503 on every model, which would have excluded an otherwise complete run. A retry pass
  was added: debtors with no model answer are asked once more after the batch, up to two
  passes. A debtor that still has no answer keeps the run incomplete and excluded, as
  designed. Two debtors needed it (listed under Calls). The first-run failure counts for
  seed 2026 are partial, because failure counting was added after that run. As run, the
  retry also covered answers that did not parse; after the runs it was narrowed to calls
  with no answer, and an unparsed answer is now scored as the model's decision and listed
  per run (#24). No saved run has an unparsed answer, so no figure changes.
- **Skipping spent models.** Added after the same run, to stop spending a request per debtor
  on a model whose daily quota was gone. After the runs, the retry pass was made to inherit
  the main pass's spent set and to be skipped when the 429 breaker has tripped (#19). Both
  changes only remove rejected requests; no saved run was re-run.
- **In-place retry on a per-minute 429.** The live arm's request wrapper retries a
  per-minute 429 on the same model, up to three times with 10, 20 and 40 s backoff, before
  `llm.complete` fails over. The `--live-llm` path makes one attempt per model and fails
  over at once, so under rate limiting the two can be served by different models. The
  design budgeted these retries as calls but did not flag the policy difference. It
  happened once across all live runs (`rate_limit_retries` is 1 in the first seed-2026 run,
  0 elsewhere). After the runs, the 429 breaker was changed to count one 429 per model call
  rather than one per retry (#23); it never tripped in any saved run.
- **Serving model.** Not a deviation in the code, but in the premise: see above.

## Limitations

Synthetic ledger: debtor behaviour is generated, not observed, and the hidden
`BehaviourParams` have no outcome simulator, so there is no recovered-cash number and none is
claimed. Small n: four seeds and 75 model-reachable decisions, and notice counts of 1, 2 and
3 across three runs at one seed (not a clean same-model measure, see the variance section),
so a one-or-two debtor difference between arms cannot be told apart from noise. One model family,
and in practice one lite-tier model, because of the free-tier quota. Labels
are the project's own authored archetypes, not an independent standard. They are not hidden
ground truth either: the harness has no hidden archetype labels, and `archetype_for` computes
each one from fields the model also sees (invoice states, `opted_out`, the promise record,
`avg_days_late`, the merchant's MSMED eligibility). No metric reads the hidden
`BehaviourParams`. So archetype accuracy measures agreement with a rule over the model's own
inputs, which is why the stand-in, built on the same rules, scores 56 of 56. The reliable
late payer label is arguable for accounts 40 to 95 days overdue. Precedence between labels
is a choice: a dispute account that also holds a TDS invoice is labelled dispute, so routing
it to reconciliation scores as wrong. The stand-in has no `ESCALATE` branch, so its notice
count is mechanical. A sent notice means a proposed notice that reaches the review queue.

## Reproduce

```bash
pip install -r requirements.txt
cp .env.example .env     # set GOOGLE_API_KEY for the live arm

# offline arms: deterministic, byte-identical on re-run
for s in 2026 7 42 1729; do python run_ablation.py run --seed $s --arms standin envelope calendar; done

# live arm: real model calls, not repeatable, refuses to overwrite without --force
python run_ablation.py run --seed 2026 --arms live
python run_ablation.py run --seed 2026 --arms live --tag repeat
for s in 7 42 1729; do python run_ablation.py run --seed $s --arms live; done
python run_ablation.py repair --seed 2026     # only if a run reports incomplete

python run_ablation.py report                 # the tables above, from runs/ablation_seed*.json
```

The live arm needs about 94 answers. On the free tier (20 requests per day per model) that
does not fit in a day on the primary model; the chain falls to the lite models, as it did here.
A key with a higher quota, or one seed per day, gives a primary-model run.
