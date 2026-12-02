# Ablation: what does the live model add beyond the envelope?

Status: design and expectation, written before any ablation run. The results section is
filled in by a later commit, so the order is visible in git history.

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

## Limitations

Synthetic ledger: debtor behaviour is generated, not observed. Small n: four seeds, about 75
live decisions, so a difference of one or two debtors is within the noise the repeat run
measures. One model family, served through a failover chain, so a run can be served by more
than one model; each run records which. Labels are the project's own authored archetypes, not
an independent standard, so accuracy against them measures agreement with the spec.
