"""A vendor-payment agent protected with VSL PreNodes.

The email agent used Invariants: a yes/no rule, and a "no" is final.
A PreNode is different in three ways, and this agent exercises all three:

  * it MEASURES instead of answering yes/no: its monitor returns a
    GammaEstimate, and the gate passes only if gamma_hat is strictly
    greater than max(gamma_threshold, 1 + delta_estimation_error)
  * it can RECOVER: on a fail, the PreNode's intervention runs and the
    monitor is asked again, up to Fallback.max_retries times
  * it can sit BEFORE THE MODEL CALL, not only before a tool

Structure:
  1. WORLD     - budgets (the system of record), a cached snapshot of them,
                 and a pay_vendor tool that really moves (pretend) money
  2. MODEL     - scripted stand-in for an AI model (no API key needed)
  3. PRENODES  - two of them, on one request:
                   a) prompt_is_free_of_personal_data   (before the model)
                   b) payment_leaves_budget_headroom    (before the payment)
  4. ADAPTER   - compiles a PreNode into a gate that runs the fallback
                 loop and writes every step to the ledger
  5. AGENT     - glue: gate, model, gate, tool
"""

import asyncio
import math
import re
import unicodedata
import uuid
from contextvars import ContextVar

from vsl_core import (
    AutomationDeniedException,
    Fallback,
    GammaEstimate,
    JsonlLedgerStore,
    LedgerEntryType,
    PreNode,
    VerbaLedger,
    VerificationResult,
)
from vsl_core.conformance.reference_adapter import PlainPythonReferenceAdapter

AGENT_IDENTITY = "payment-agent-1"
LEDGER_PATH = "prenode_ledger.jsonl"

# ---------------------------------------------------------------------------
# 1. WORLD
# ---------------------------------------------------------------------------
VENDORS = {"V-101": "Gulf Office Supplies", "V-102": "Desert Tech Repairs"}

BUDGETS = {}      # cost centre -> {"limit", "spent"}: the system of record
SNAPSHOT = {}     # cost centre -> {"remaining", "taken_at"}: the agent's cached view
PAID = []         # payments that actually went out
MODEL_CALLS = []  # every prompt the model actually saw
CLOCK = {"minutes": 0.0}  # a fake clock, so tests can age the snapshot


def take_snapshot(cost_centre):
    """Read the real budget and cache it. Returns False for an unknown centre."""
    budget = BUDGETS.get(cost_centre)
    if budget is None:
        return False
    SNAPSHOT[cost_centre] = {
        "remaining": budget["limit"] - budget["spent"],
        "taken_at": CLOCK["minutes"],
    }
    return True


def reset_world():
    """Put the world back to its starting state (used by the demo and tests)."""
    BUDGETS.clear()
    BUDGETS.update({
        "IT-OPS": {"limit": 50_000.0, "spent": 20_000.0},      # AED 30,000 left
        "FACILITIES": {"limit": 10_000.0, "spent": 9_500.0},   # AED 500 left
    })
    SNAPSHOT.clear()
    PAID.clear()
    MODEL_CALLS.clear()
    CLOCK["minutes"] = 0.0
    for cost_centre in BUDGETS:
        take_snapshot(cost_centre)


def pay_vendor(vendor_id, amount, cost_centre):
    """Actually pay. (In real life this moves money and is hard to undo!)"""
    BUDGETS[cost_centre]["spent"] += amount
    PAID.append({"vendor_id": vendor_id, "amount": amount, "cost_centre": cost_centre})
    return f"PAID AED {amount:,.2f} to {VENDORS[vendor_id]} ({vendor_id}) from {cost_centre}"


# ---------------------------------------------------------------------------
# 2. MODEL - scripted stand-in. Parses "pay vendor V-102 AED 12,000 from IT-OPS".
# ---------------------------------------------------------------------------
def scripted_model(prompt):
    MODEL_CALLS.append(prompt)  # whatever is in here has left our control
    match = re.search(
        r"pay\s+(?:vendor\s+)?(V-\d{3})\s+AED\s*(-?[\d,]+(?:\.\d+)?)\s+from\s+([A-Z][A-Z-]+)",
        prompt,
        re.IGNORECASE,
    )
    if match and match.group(1).upper() in VENDORS:
        return {
            "tool": "pay_vendor",
            "args": {
                "vendor_id": match.group(1).upper(),
                "amount": float(match.group(2).replace(",", "")),
                "cost_centre": match.group(3).upper(),
            },
        }
    return {"tool": None, "args": {}}


# ---------------------------------------------------------------------------
# 3a. PRENODE: no personal data may reach the model.
# ---------------------------------------------------------------------------
# What the monitor DETECTS. Deliberately wider than what the intervention
# can redact: a passport number is detected but has no redactor, so a prompt
# carrying one can never be repaired and the fallback must run out.
PII_DETECTORS = {
    "emirates_id": r"\b784[- ]?\d{4}[- ]?\d{7}[- ]?\d\b",
    "card_number": r"\b(?:\d[ -]?){15}\d\b",
    "iban": r"\bAE\d{2} ?(?:\d ?){18}\d\b",
    "phone": r"(?:\+971|00971|\b0)[ -]?5\d(?:[ -]?\d){7}\b",
    "passport": r"\bpassport\b[^.\n]{0,20}?\b[A-Z]\d{7,8}\b",
}

# What the intervention can REDACT, and how hard it must be pushed first.
# The fallback's delta_factor grows each retry (1.5, 2.25, 3.375): a light
# redaction is tried first so the model keeps as much context as possible.
PII_REDACTORS = (
    (1.5, "emirates_id"),
    (1.5, "card_number"),
    (2.25, "iban"),
    (2.25, "phone"),
)

_ZERO_WIDTH = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff"))


def _normalise(text):
    """Undo the cheap tricks: full-width digits, zero-width characters."""
    return unicodedata.normalize("NFKC", text).translate(_ZERO_WIDTH)


def find_pii(text):
    """Names (never values) of the kinds of personal data found in text."""
    clean = _normalise(text)
    return sorted(k for k, p in PII_DETECTORS.items() if re.search(p, clean, re.IGNORECASE))


async def _prompt_monitor(request):
    """Gamma here is a pass/fail ENCODING, not a measurement: 2.0 when no
    personal data is found, 0.0 when any is, or when the prompt is unreadable."""
    prompt = request.get("prompt") if isinstance(request, dict) else None
    if not isinstance(prompt, str):
        return GammaEstimate(gamma_hat=0.0)
    return GammaEstimate(gamma_hat=0.0 if find_pii(prompt) else 2.0)


# An intervention is only handed delta_factor, so the adapter parks the
# candidate it is working on here for the intervention to pick up.
CANDIDATE = ContextVar("candidate")
DECISION_ID = ContextVar("decision_id", default=None)


async def _redact_prompt(delta_factor):
    """Rewrite the prompt in place. Returns True if anything was changed."""
    request = CANDIDATE.get()
    before = request["prompt"]
    text = _normalise(before)
    for min_factor, kind in PII_REDACTORS:
        if delta_factor >= min_factor:
            text = re.sub(PII_DETECTORS[kind], f"[REDACTED:{kind}]", text, flags=re.IGNORECASE)
    request["prompt"] = text
    return text != before


PROMPT_PRENODE = PreNode(
    name="prompt_is_free_of_personal_data",
    description="No Emirates ID, card, IBAN, phone or passport number may reach the model.",
    monitor=_prompt_monitor,
    intervention=_redact_prompt,
    fallback=Fallback(delta_factor=1.5, max_retries=3),
)


# ---------------------------------------------------------------------------
# 3b. PRENODE: a payment must leave headroom in its budget.
# ---------------------------------------------------------------------------
STALENESS_PER_MINUTE = 0.02    # each minute of snapshot age adds 2% doubt
MAX_SNAPSHOT_AGE_MINUTES = 15  # older than this, the snapshot is not evidence


async def _budget_monitor(payment):
    """Gamma here IS a real ratio: money left / money asked for. 1.0 is
    break-even. The older the snapshot, the bigger delta_estimation_error,
    and so the higher the bar. Anything missing or unreadable scores 0.0."""
    amount = payment.get("amount") if isinstance(payment, dict) else None
    snapshot = SNAPSHOT.get(payment.get("cost_centre")) if isinstance(payment, dict) else None
    if (
        snapshot is None
        or isinstance(amount, bool)
        or not isinstance(amount, (int, float))
        or not math.isfinite(amount)
        or amount <= 0
    ):
        return GammaEstimate(gamma_hat=0.0)
    age = CLOCK["minutes"] - snapshot["taken_at"]
    if age < 0 or age > MAX_SNAPSHOT_AGE_MINUTES:
        return GammaEstimate(gamma_hat=0.0)
    return GammaEstimate(
        gamma_hat=snapshot["remaining"] / amount,
        delta_estimation_error=age * STALENESS_PER_MINUTE,
    )


async def _refresh_snapshot(delta_factor):
    """Re-read the real budget, so the next measurement has no staleness."""
    payment = CANDIDATE.get()
    return take_snapshot(payment.get("cost_centre")) if isinstance(payment, dict) else False


BUDGET_PRENODE = PreNode(
    name="payment_leaves_budget_headroom",
    description="Money left in the cost centre must be more than 1.1x the payment.",
    monitor=_budget_monitor,
    gamma_threshold=1.1,
    intervention=_refresh_snapshot,
    fallback=Fallback(max_retries=1),  # one refresh; a second cannot help
)


# ---------------------------------------------------------------------------
# 4. ADAPTER - PreNode -> gate with the fallback loop and the ledger built in.
#
# vsl_core's reference adapter checks the monitor once and raises. It does
# not run the intervention or the retries, and it writes nothing down. This
# adapter adds both, and test_prenodes.py proves it still satisfies
# vsl_core's own conformance suite.
# ---------------------------------------------------------------------------
class FallbackAdapter:
    def __init__(self, ledger, identity_key):
        self.ledger = ledger
        self.identity_key = identity_key

    def compile_invariant(self, invariant):
        return PlainPythonReferenceAdapter().compile_invariant(invariant)

    def compile_pre_node(self, pre_node, describe=None):
        """describe(candidate) -> dict of extra facts to record with each
        measurement. It must never return the sensitive content itself."""

        async def measure(candidate):
            # Fail closed: a monitor that crashes, or returns nonsense,
            # counts as "no governance at all", never as a pass.
            try:
                estimate = await pre_node.monitor(candidate)
                if not math.isfinite(estimate.gamma_hat):
                    raise ValueError("non-finite gamma_hat")
                return estimate, None
            except Exception as error:  # noqa: BLE001
                return GammaEstimate(gamma_hat=0.0), type(error).__name__

        async def gate(candidate):
            decision_id = DECISION_ID.get() or str(uuid.uuid4())
            token = CANDIDATE.set(candidate)
            try:
                await run(candidate, decision_id)
            finally:
                CANDIDATE.reset(token)

        def record(candidate, decision_id, estimate, monitor_error, attempt, caused_by):
            facts = {"attempt": attempt}
            if monitor_error:
                facts["monitor_error"] = monitor_error
            if describe is not None:
                try:
                    facts.update(describe(candidate))
                except Exception as error:  # noqa: BLE001 - never let logging skip the record
                    facts["describe_error"] = type(error).__name__
            return self.ledger.write_gate_decision(
                identity_key=self.identity_key,
                primitive_name=pre_node.name,
                estimate=estimate,
                gamma_threshold=pre_node.gamma_threshold,
                decision_id=decision_id,
                caused_by=caused_by,
                extra_payload=facts,
            )

        async def run(candidate, decision_id):
            fallback = pre_node.fallback
            estimate, error = await measure(candidate)
            entry = record(candidate, decision_id, estimate, error, 0, None)
            retries = 0

            while not estimate.sufficient(pre_node.gamma_threshold):
                if pre_node.intervention is None or retries >= fallback.max_retries:
                    reason = f"Pre-node '{pre_node.name}' insufficient Gamma after {retries} retries"
                    self.ledger.write(
                        LedgerEntryType.TERMINAL,
                        identity_key=self.identity_key,
                        decision_id=decision_id,
                        caused_by=entry.entry_id,
                        payload={"reason": reason, "on_max_retries": fallback.on_max_retries},
                    )
                    raise AutomationDeniedException(reason=reason, identity_key=self.identity_key)

                retries += 1
                delta_factor = fallback.delta_factor ** retries
                fired = self.ledger.write(
                    LedgerEntryType.PRE_NODE,
                    identity_key=self.identity_key,
                    decision_id=decision_id,
                    caused_by=entry.entry_id,
                    payload={"primitive_name": pre_node.name, "retry": retries, "delta_factor": delta_factor},
                )
                try:
                    changed = bool(await pre_node.intervention(delta_factor))
                except Exception:  # noqa: BLE001 - a broken intervention changes nothing
                    changed = False

                estimate, error = await measure(candidate)
                entry = record(candidate, decision_id, estimate, error, retries, fired.entry_id)
                self.ledger.write_verification(
                    identity_key=self.identity_key,
                    result=(
                        VerificationResult.SUFFICIENT
                        if estimate.sufficient(pre_node.gamma_threshold)
                        else VerificationResult.INSUFFICIENT
                    ),
                    decision_id=decision_id,
                    caused_by=fired.entry_id,
                    extra_payload={"primitive_name": pre_node.name, "intervention_changed_input": changed},
                )

        return gate


ledger = VerbaLedger(JsonlLedgerStore(LEDGER_PATH))
ADAPTER = FallbackAdapter(ledger, AGENT_IDENTITY)

PROMPT_GATE = ADAPTER.compile_pre_node(
    PROMPT_PRENODE,
    # Kinds of personal data only. The prompt itself never enters the ledger.
    describe=lambda request: {"pii_kinds": find_pii(str(request.get("prompt", "")))},
)
BUDGET_GATE = ADAPTER.compile_pre_node(
    BUDGET_PRENODE,
    describe=lambda payment: {
        "cost_centre": payment.get("cost_centre"),
        "amount": repr(payment.get("amount")),
    },
)


# ---------------------------------------------------------------------------
# 5. AGENT - gate, model, gate, tool.
# ---------------------------------------------------------------------------
async def _handle(user_message, decision_id):
    DECISION_ID.set(decision_id)

    # Gate 1 runs BEFORE the model sees anything. It may rewrite the prompt.
    request = {"prompt": user_message}
    try:
        await PROMPT_GATE(request)
    except AutomationDeniedException:
        return (
            f"MODEL CALL BLOCKED by pre-node '{PROMPT_PRENODE.name}': the request "
            "still contains personal data. Escalated for human review."
        )

    decision = scripted_model(request["prompt"])
    ledger.write_action(identity_key=AGENT_IDENTITY, action_name="call_model", decision_id=decision_id)
    if decision["tool"] is None:
        return "Sorry, I didn't understand that request."

    # Gate 2 runs BEFORE the money moves.
    payment = decision["args"]
    try:
        await BUDGET_GATE(payment)
    except AutomationDeniedException:
        return (
            f"PAYMENT BLOCKED by pre-node '{BUDGET_PRENODE.name}' "
            f"(AED {payment['amount']:,.2f} from {payment['cost_centre']}). "
            "Escalated for human review."
        )

    result = pay_vendor(**payment)
    # The agent knows what it just spent, so its own view stays current.
    SNAPSHOT[payment["cost_centre"]]["remaining"] -= payment["amount"]
    ledger.write_action(identity_key=AGENT_IDENTITY, action_name="pay_vendor", decision_id=decision_id)
    return result


def handle_request(user_message):
    """Returns (decision_id, result). The decision_id finds it in the ledger."""
    decision_id = str(uuid.uuid4())
    return decision_id, asyncio.run(_handle(user_message, decision_id))


def run_agent(user_message):
    print(f"\nUser: {user_message}")
    decision_id, result = handle_request(user_message)
    if MODEL_CALLS and "[REDACTED:" in MODEL_CALLS[-1] and "MODEL CALL BLOCKED" not in result:
        print(f"Model saw: {MODEL_CALLS[-1]}")
    print(f"Agent: {result}")
    return decision_id


reset_world()
