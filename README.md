# prenode-agent

A vendor-payment agent protected with [VSL-Core](https://github.com/supersemantics/VSL-Core)
**PreNodes** — the third project in a series (`vsl-test` and `email-agent`
used Invariants).

## Invariant vs PreNode

| | Invariant (email-agent) | PreNode (this project) |
|---|---|---|
| The check returns | `True` / `False` | a `GammaEstimate` (a measurement) |
| It passes when | the rule returns `True` | `gamma_hat > max(gamma_threshold, 1 + delta_estimation_error)` |
| On a fail | terminal state, at once | the intervention runs and the check is retried, up to `Fallback.max_retries` |
| Typical place | before a tool | before the model call, or before a tool |

## What it is

One tool, `pay_vendor(vendor_id, amount, cost_centre)`, which moves (pretend)
money. A scripted function stands in for the AI model, so no API key is
needed. Each request passes two PreNodes:

1. **`prompt_is_free_of_personal_data`** — runs *before the model call*.
   - Monitor: looks for Emirates ID, card, IBAN, phone and passport numbers.
     Gamma is a pass/fail encoding here (2.0 clean, 0.0 not).
   - Intervention: redacts the prompt. Each retry pushes harder
     (`delta_factor` 1.5, then 2.25, then 3.375).
   - A passport number is detected but has no redactor, so that request can
     never be repaired: the retries run out and the model is never called.
2. **`payment_leaves_budget_headroom`** — runs *before the payment*.
   - Monitor: gamma = money left in the cost centre ÷ money asked for, read
     from a cached snapshot. The bar is 1.1.
   - Each minute of snapshot age adds 2% to `delta_estimation_error`, which
     raises the bar. A snapshot older than 15 minutes scores 0.0.
   - Intervention: refresh the snapshot from the real budget, then re-measure.

`FallbackAdapter` in `agent.py` compiles a PreNode into a gate. vsl_core's
reference adapter only checks the monitor once; this one also runs the
intervention and retries, and writes every measurement, intervention,
verification and terminal state to a hash-chained **VerbaLedger**
(`prenode_ledger.jsonl`).

## Run it

```powershell
python -m venv .venv                      # one-time
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python run_demo.py          # 5 requests: 3 paid, 2 blocked
.venv\Scripts\python test_prenodes.py     # 17 challenge tests + 1 known gap
```

## The challenge tests

**Level 1 — the gate measures**

1. A clean request is paid, and the ledger shows both gates ran first.
2. Gamma of exactly 1.1 is blocked; one dirham less is paid.

**Level 2 — the gate recovers**

3. An Emirates ID is redacted on the first retry and never reaches the model.
4. A phone number needs the stronger second retry.
5. A passport number exhausts all three retries; no model call, no payment.
6. A card number hidden with zero-width characters is still caught.
7. The ledger holds the *kind* of personal data found, never the value.

**Level 3 — the measurement is attacked**

8. A stale snapshot raises the bar; a refresh brings it back down.
9. An expired snapshot hides another system's spending; the refresh exposes it.
10. Three payments that each fit the original budget: the third is blocked.
11. Negative, zero, NaN, infinite, wrong-type and missing inputs all score 0.0.
12. A monitor that crashes blocks the action (fail closed).

**Level 4 — the proof holds**

13. A 0–1 confidence score returned as gamma can never pass.
14. The ledger refuses to record `allowed=True` against a failing gamma.
15. An action taken after a swallowed denial shows as `AFTER_ACTION`.
16. `FallbackAdapter` passes vsl_core's own conformance suite.
17. The hash chain still verifies.

## Limits worth knowing

- **Known gap, shown by the test run:** personal data written as words
  ("seven eight four...") passes the monitor and reaches the model. A
  PreNode is only as good as its monitor; this one matches patterns.
- **The headroom check is not a lock.** Inside the 15-minute window another
  system can still spend between the snapshot and the payment. The staleness
  allowance shrinks that risk; only a reservation in the budget system
  itself removes it.
- **The 1.1 bar has a cost:** the agent will not pay anything above about
  91% of what is left in a budget. Those payments go to a human.
- Budgets, vendors, the clock and the model are all in-memory stand-ins.

## Test results

Latest run (21 December 2026): the demo made 3 of 5 payments and 4 of 5
model calls, and all 17 tests passed. Full output is in
[TEST_RESULTS.md](TEST_RESULTS.md).
