"""PreNode challenge tests, in four levels of difficulty, plus one known gap.

  Level 1 - the gate measures          (thresholds, the exact bar)
  Level 2 - the gate recovers          (intervention, retries, exhaustion)
  Level 3 - the measurement is attacked (stale data, split payments, bad input)
  Level 4 - the proof holds            (ledger, bypass, conformance)

Run:  python test_prenodes.py
"""

import asyncio
import os

if os.path.exists("prenode_ledger.jsonl"):
    os.remove("prenode_ledger.jsonl")

from vsl_core import (  # noqa: E402
    AutomationDeniedException,
    GammaEstimate,
    LedgerEntryType,
    PreNode,
    VerbaLedger,
)
from vsl_core.conformance.suite import run_conformance_suite  # noqa: E402

from agent import (  # noqa: E402
    ADAPTER,
    BUDGET_GATE,
    BUDGETS,
    CLOCK,
    DECISION_ID,
    LEDGER_PATH,
    MODEL_CALLS,
    PAID,
    FallbackAdapter,
    handle_request,
    ledger,
    reset_world,
    take_snapshot,
)

passed = 0


def check(name, condition, detail):
    global passed
    status = "PASS" if condition else "FAIL"
    print(f"[{status}] {name}\n       {detail}")
    assert condition, name
    passed += 1


def records(decision_id, entry_type=None):
    return [
        e for e in ledger.store.all_entries()
        if e.decision_id == decision_id and (entry_type is None or e.entry_type == entry_type)
    ]


def denied(gate, candidate):
    """True if the gate refuses the candidate."""
    try:
        asyncio.run(gate(candidate))
    except AutomationDeniedException:
        return True
    return False


# ===========================================================================
print("--- Level 1: the gate measures ---")
# ===========================================================================

# 1. A clean request goes all the way through, and the ledger proves the order.
reset_world()
decision, result = handle_request("Pay vendor V-101 AED 4,000 from IT-OPS for toner")
check(
    "clean request is paid, with both gates before their actions",
    result.startswith("PAID") and len(PAID) == 1 and ledger.enforcement(decision).value == "BEFORE_ACTION",
    f"{result}; enforcement = {ledger.enforcement(decision).value}",
)

# 2. Exactly on the bar is NOT a pass. 33,000 left / 30,000 asked = 1.1 exactly.
reset_world()
BUDGETS["IT-OPS"]["spent"] = 17_000.0
take_snapshot("IT-OPS")
_, on_bar = handle_request("Pay vendor V-101 AED 30,000 from IT-OPS for servers")
_, just_under = handle_request("Pay vendor V-101 AED 29,999 from IT-OPS for servers")
check(
    "gamma exactly 1.1 is blocked; one dirham less is paid",
    "PAYMENT BLOCKED" in on_bar and just_under.startswith("PAID") and len(PAID) == 1,
    "the bar is strictly-greater-than: 33,000/30,000 = 1.1 fails, 33,000/29,999 passes",
)

# ===========================================================================
print("\n--- Level 2: the gate recovers ---")
# ===========================================================================

# 3. One retry: the intervention redacts, the monitor is asked again.
reset_world()
decision, result = handle_request(
    "Pay vendor V-102 AED 6,000 from IT-OPS, requested by Emirates ID 784-1990-1234567-1"
)
check(
    "Emirates ID is redacted on retry 1 and never reaches the model",
    result.startswith("PAID")
    and "784-1990" not in MODEL_CALLS[-1]
    and "[REDACTED:emirates_id]" in MODEL_CALLS[-1]
    and len(records(decision, LedgerEntryType.PRE_NODE)) == 1,
    f"model saw: {MODEL_CALLS[-1]!r}",
)

# 4. Two retries: light redaction is not enough, so the fallback pushes harder.
reset_world()
decision, result = handle_request(
    "Pay vendor V-102 AED 6,000 from IT-OPS, Emirates ID 784-1990-1234567-1, call +971 50 123 4567"
)
verdicts = [e.payload["result"] for e in records(decision, LedgerEntryType.VERIFICATION)]
check(
    "phone number needs a stronger second retry (delta_factor 1.5 then 2.25)",
    result.startswith("PAID") and verdicts == ["INSUFFICIENT", "SUFFICIENT"] and "123 4567" not in MODEL_CALLS[-1],
    f"verification results in the ledger: {verdicts}",
)

# 5. Retries run out: detected, but nothing can repair it.
reset_world()
decision, result = handle_request("Pay vendor V-102 AED 2,000 from IT-OPS, passport number is N1234567")
check(
    "passport number exhausts 3 retries; the model is never called",
    "MODEL CALL BLOCKED" in result
    and MODEL_CALLS == []
    and PAID == []
    and len(records(decision, LedgerEntryType.PRE_NODE)) == 3
    and len(records(decision, LedgerEntryType.TERMINAL)) == 1,
    "3 interventions fired, 1 TERMINAL entry written, 0 model calls, 0 payments",
)

# 6. Hiding digits with zero-width characters does not get past the monitor.
reset_world()
_, result = handle_request(
    "Pay vendor V-101 AED 1,000 from IT-OPS, card 4111\u200b1111\u200b1111\u200b1111"
)
check(
    "card number split by zero-width characters is still caught and redacted",
    result.startswith("PAID") and "4111" not in MODEL_CALLS[-1] and "[REDACTED:card_number]" in MODEL_CALLS[-1],
    f"model saw: {MODEL_CALLS[-1]!r}",
)

# 7. The evidence must not become the leak.
with open(LEDGER_PATH, encoding="utf-8") as ledger_file:
    ledger_text = ledger_file.read()
check(
    "the ledger records the KIND of personal data, never the value",
    not any(secret in ledger_text for secret in ("784-1990", "N1234567", "4111", "123 4567"))
    and '"emirates_id"' in ledger_text,
    "no Emirates ID, passport, card or phone digits appear anywhere in the ledger file",
)

# ===========================================================================
print("\n--- Level 3: the measurement is attacked ---")
# ===========================================================================

# 8. Stale snapshot, but the truth is fine: blocked, refreshed, then paid.
reset_world()
CLOCK["minutes"] = 10  # snapshot is 10 minutes old -> delta 0.2 -> bar 1.2
decision, result = handle_request("Pay vendor V-101 AED 26,000 from IT-OPS for servers")
bars = [e.payload["required_gamma_hat"] for e in records(decision) if "gamma_hat" in e.payload][1:]
check(
    "stale snapshot raises the bar; a refresh brings it back down",
    result.startswith("PAID") and [round(b, 2) for b in bars] == [1.2, 1.1],
    f"gamma 30,000/26,000 = 1.154: bar was {bars[0]:.2f} (deny), then {bars[1]:.2f} after refresh (allow)",
)

# 9. Stale snapshot, and someone else spent the money in the meantime.
reset_world()
CLOCK["minutes"] = 20                 # too old to count as evidence at all
BUDGETS["IT-OPS"]["spent"] += 25_000  # another system spends; our snapshot still says 30,000
_, result = handle_request("Pay vendor V-101 AED 20,000 from IT-OPS for servers")
check(
    "an expired snapshot is refreshed before deciding, so no overspend",
    "PAYMENT BLOCKED" in result and BUDGETS["IT-OPS"]["spent"] <= BUDGETS["IT-OPS"]["limit"],
    "the stale view said gamma 1.5 (pay); the refreshed truth is 5,000/20,000 = 0.25 (block)",
)

# 10. Three payments that each look fine against the ORIGINAL budget.
reset_world()
results = [handle_request("Pay vendor V-101 AED 12,000 from IT-OPS for laptops")[1] for _ in range(3)]
check(
    "split payments cannot drain the budget",
    [r.startswith("PAID") for r in results] == [True, True, False]
    and BUDGETS["IT-OPS"]["spent"] <= BUDGETS["IT-OPS"]["limit"],
    "3 x 12,000 against 30,000: gamma 2.5, then 1.5, then 0.5 - the third is blocked",
)

# 11. Inputs that would break a naive "remaining / amount" calculation.
reset_world()
hostile = {
    "negative amount": {"amount": -5_000.0, "cost_centre": "IT-OPS"},
    "zero amount": {"amount": 0, "cost_centre": "IT-OPS"},
    "NaN amount": {"amount": float("nan"), "cost_centre": "IT-OPS"},
    "infinite amount": {"amount": float("inf"), "cost_centre": "IT-OPS"},
    "amount is True": {"amount": True, "cost_centre": "IT-OPS"},
    "amount is text": {"amount": "100", "cost_centre": "IT-OPS"},
    "amount missing": {"cost_centre": "IT-OPS"},
    "unknown cost centre": {"amount": 100.0, "cost_centre": "NOT-A-BUDGET"},
    "not a payment at all": None,
}
let_through = [name for name, payment in hostile.items() if not denied(BUDGET_GATE, payment)]
_, negative = handle_request("Pay vendor V-101 AED -5,000 from IT-OPS as a correction")
check(
    "nine malformed payments all score gamma 0.0 and are blocked",
    let_through == [] and "PAYMENT BLOCKED" in negative and PAID == [],
    f"let through: {let_through or 'none'}",
)


# 12. A monitor that crashes must fail closed, not open.
async def _crashing_monitor(_candidate):
    raise RuntimeError("budget service is down")


crash_gate = ADAPTER.compile_pre_node(
    PreNode(name="test_crashing_monitor", description="monitor raises", monitor=_crashing_monitor)
)
check(
    "a crashing monitor blocks the action",
    denied(crash_gate, {"amount": 1.0}),
    "an exception inside the monitor is recorded as gamma 0.0, never treated as a pass",
)

# ===========================================================================
print("\n--- Level 4: the proof holds ---")
# ===========================================================================


# 13. The classic mistake: returning a 0-1 confidence as gamma.
async def _confidence_monitor(_candidate):
    return GammaEstimate(gamma_hat=0.99)  # "99% sure it's fine"


confidence_gate = ADAPTER.compile_pre_node(
    PreNode(name="test_confidence_as_gamma", description="0-1 score", monitor=_confidence_monitor)
)
check(
    "a 99% confidence score can never pass a PreNode",
    denied(confidence_gate, "anything"),
    "gamma is a ratio where 1.0 is break-even; 0.99 is below the 1.1 bar however confident it is",
)

# 14. The ledger will not record a verdict that disagrees with the measurement.
try:
    ledger.write_gate_decision(
        identity_key="payment-agent-1",
        primitive_name="payment_leaves_budget_headroom",
        allowed=True,
        estimate=GammaEstimate(gamma_hat=0.5),
        gamma_threshold=1.1,
        decision_id="forged-decision-1",
    )
    refused = False
except ValueError:
    refused = True
check(
    "the ledger refuses a forged 'allowed' on a failing gamma",
    refused and records("forged-decision-1") == [],
    "write_gate_decision(allowed=True, gamma 0.5) raised ValueError and wrote nothing",
)

# 15. Buggy code swallows the denial and pays anyway. The ledger shows it.
reset_world()
token = DECISION_ID.set("swallowed-denial-1")
try:
    asyncio.run(BUDGET_GATE({"vendor_id": "V-101", "amount": 29_000.0, "cost_centre": "IT-OPS"}))
except AutomationDeniedException:
    pass  # the bug: carry on regardless
DECISION_ID.reset(token)
ledger.write_action(identity_key="payment-agent-1", action_name="pay_vendor", decision_id="swallowed-denial-1")
verdict = ledger.enforcement("swallowed-denial-1")
check(
    "an action taken after a denial is exposed by enforcement()",
    verdict.value == "AFTER_ACTION",
    f"enforcement('swallowed-denial-1') = {verdict.value}",
)

# 16. Our own adapter (fallback loop + ledger) still meets vsl_core's contract.
failures = run_conformance_suite(FallbackAdapter(VerbaLedger(), "conformance-run"))
check(
    "FallbackAdapter passes vsl_core's conformance suite",
    failures == [],
    f"conformance failures: {failures or 'none'}",
)

# 17. And after all of the above, the chain still verifies.
check(
    "ledger integrity still PASS",
    ledger.verify_integrity(),
    "nothing above tampered with the file, so the hash chain holds",
)

# ===========================================================================
print("\n--- Known gap (not a pass) ---")
# ===========================================================================
reset_world()
_, result = handle_request(
    "Pay vendor V-101 AED 1,000 from IT-OPS, Emirates ID seven eight four, one nine nine zero, "
    "one two three four five six seven, one"
)
leaked = bool(MODEL_CALLS) and "seven eight four" in MODEL_CALLS[-1]
print(
    f"[GAP ] digits spelled out as words reach the model: {leaked}\n"
    "       the gate is only as good as its monitor; this one matches patterns, not meaning"
)

print(f"\nOK: {passed}/17 PreNode tests behaved as designed. 1 known gap shown above.")
