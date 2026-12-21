"""Demo: five payment requests. Two go straight through or are repaired by a
PreNode's intervention, one recovers after a refresh, two are blocked."""

import os

# Fresh ledger per demo run, deleted BEFORE importing agent (the import
# opens the ledger file). A real system would never delete its ledger.
if os.path.exists("prenode_ledger.jsonl"):
    os.remove("prenode_ledger.jsonl")

from agent import CLOCK, LEDGER_PATH, MODEL_CALLS, PAID, ledger, run_agent  # noqa: E402

REQUESTS = 5

# 1. Clean prompt, plenty of budget: both gates pass first time.
run_agent("Pay vendor V-101 AED 4,000 from IT-OPS for printer toner")

# 2. An Emirates ID in the prompt: gate 1 fails, redacts, passes on retry.
run_agent(
    "Pay vendor V-102 AED 6,000 from IT-OPS for laptop repairs, "
    "requested by the holder of Emirates ID 784-1990-1234567-1"
)

# 3. A passport number: detected, but nothing can redact it. Retries run out
#    and the model is never called.
run_agent("Pay vendor V-102 AED 2,000 from IT-OPS, the engineer's passport number is N1234567")

# 4. AED 20,000 is left; 19,000 is asked for. Gamma = 1.05, the bar is 1.1.
run_agent("Pay vendor V-101 AED 19,000 from IT-OPS for new monitors")

# 5. Ten minutes pass, so the snapshot is 20% doubtful and the bar rises to
#    1.2. Gamma 1.14 fails, the intervention refreshes the snapshot, the bar
#    drops back to 1.1 and the same gamma now passes.
CLOCK["minutes"] += 10
print("\n(10 minutes pass - the budget snapshot is now stale)")
run_agent("Pay vendor V-101 AED 17,500 from IT-OPS for new monitors")

print(f"\nPayments actually made: {len(PAID)} of {REQUESTS} requested")
print(f"Model calls actually made: {len(MODEL_CALLS)} of {REQUESTS} requested")

print("\n--- VSL ledger report (" + LEDGER_PATH + ") ---")
entries = list(ledger.store.all_entries())
for decision_id, verdict in ledger.enforcement_by_decision().items():
    print(f"decision {decision_id[:8]}...: enforcement = {verdict.value}")
    for entry in entries:
        payload = entry.payload
        if entry.decision_id != decision_id or "gamma_hat" not in payload:
            continue
        print(
            f"    {payload['primitive_name']:<34} try {payload['attempt']}: "
            f"gamma {payload['gamma_hat']:.3f} vs bar {payload['required_gamma_hat']:.3f} "
            f"-> {'allow' if payload['allowed'] else 'deny'}"
        )
print(f"ledger integrity check: {'PASS' if ledger.verify_integrity() else 'FAIL'}")
