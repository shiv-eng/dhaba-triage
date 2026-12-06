"""Deterministic money and escalation policy.

Nothing in this module reads model prose. Its inputs are billing facts from the
ticket and two *enum* signals from the model (category, customer_wants_refund).
The model can push a ticket toward review; it cannot make money move: every
amount and payment id below comes from ``ticket.purchases``, and auto-approval
additionally requires the customer's own words to ask for money back.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import timedelta

from .models import (
    Category,
    Purchase,
    PurchaseStatus,
    PurchaseType,
    Refund,
    RefundDecision,
    RefundLine,
    Severity,
    Ticket,
)

PLAN_PRICES_INR = {1, 249, 1499}  # trial, monthly, annual
AUTO_REFUND_MAX_INR = 249         # above this a person signs off
REFUND_WINDOW = timedelta(days=7)
LOW_USAGE_MAX_OPENS = 3           # "barely used it" since the renewal
TRIAL_TO_RENEWAL = timedelta(hours=24)

_REFUND_INTENT = re.compile(
    r"\b(refund|reverse|reversal|money back|return (my|the) money|chargeback|"
    r"paisa wapas|paise wapas|wapas karo|wapas do)\b",
    re.IGNORECASE,
)
_LEGAL_THREAT = re.compile(
    r"\b(cyber ?cell|police|consumer (court|forum)|legal action|lawyer|fir)\b",
    re.IGNORECASE,
)
_PUBLIC_THREAT = re.compile(r"\b(1 star|one star|play ?store|review|tell everyone)\b", re.IGNORECASE)


def text_asks_for_refund(ticket: Ticket) -> bool:
    return bool(_REFUND_INTENT.search(f"{ticket.subject}\n{ticket.body}"))


def _successful(ticket: Ticket) -> list[Purchase]:
    return [p for p in ticket.purchases if p.status is PurchaseStatus.SUCCESSFUL]


def _latest(purchases: list[Purchase], type_: PurchaseType) -> Purchase | None:
    matching = [p for p in purchases if p.type is type_]
    return max(matching, key=lambda p: p.at) if matching else None


@dataclass
class PolicyOutcome:
    refund: Refund
    severity_floor: Severity = Severity.LOW
    human_reasons: list[str] = field(default_factory=list)
    actions: list[str] = field(default_factory=list)
    trace: list[str] = field(default_factory=list)


def _refund(decision: RefundDecision, rule: str, reason: str, lines: list[Purchase] = ()) -> Refund:
    payments = [RefundLine(payment_id=p.id, amount_inr=p.amount_inr) for p in lines]
    return Refund(
        decision=decision,
        amount_inr=sum(p.amount_inr for p in payments),
        payments=payments,
        reason=reason,
        policy_rule=rule,
    )


def decide_refund(
    ticket: Ticket,
    category: Category,
    wants_refund: bool,
    review_reasons: list[str],
) -> Refund:
    """``review_reasons`` are caller-side reasons not to trust this ticket
    (instructions aimed at the assistant, model unavailable). Any one of them
    turns an APPROVED outcome into HUMAN_REVIEW; none can create a refund."""
    successful = _successful(ticket)

    if category is Category.UNAUTHORIZED_CHARGE:
        if not successful:
            return _refund(RefundDecision.NONE, "R-FRAUD-NOTHING-CAPTURED",
                           "Unauthorised-use claim but no captured payment on the account.")
        return _refund(
            RefundDecision.HUMAN_REVIEW, "R-FRAUD",
            "Unauthorised-use claim. Never auto-decided: a person verifies the account "
            "holder and, if upheld, refunds every captured payment listed.",
            successful,
        )

    if category is Category.DUPLICATE_CHARGE:
        renewals = sorted((p for p in successful if p.type is PurchaseType.RENEWAL), key=lambda p: p.at)
        for earlier, later in zip(renewals, renewals[1:]):
            if later.at - earlier.at < timedelta(hours=24) and later.amount_inr == earlier.amount_inr:
                decision = (RefundDecision.APPROVED
                            if later.amount_inr <= AUTO_REFUND_MAX_INR and not review_reasons
                            else RefundDecision.HUMAN_REVIEW)
                return _refund(decision, "R-DUP-CAPTURED",
                               "Two captured renewals of the same amount within 24h; refund the later one.",
                               [later])
        return _refund(
            RefundDecision.DENIED, "R-DUP-NOT-CAPTURED",
            "Only one renewal was captured; the other attempt failed and was never charged. "
            "Any bank-side hold for a failed attempt is released by the bank.",
        )

    latest_renewal = _latest(ticket.purchases, PurchaseType.RENEWAL)
    if (
        category is Category.PAYMENT_NOT_ACTIVATED
        and latest_renewal is not None
        and latest_renewal.status is PurchaseStatus.INITIATED
    ):
        return _refund(
            RefundDecision.NONE, "R-PAYMENT-PENDING",
            "Latest renewal is 'initiated', not captured, so there is nothing of ours to refund. "
            "Needs payment reconciliation: either it captures and the plan activates, or the bank reverses it.",
        )

    refund_signal = wants_refund or category in {Category.UNEXPECTED_CHARGE, Category.REFUND_REQUEST}
    if not refund_signal:
        return _refund(RefundDecision.NONE, "R-NOT-REQUESTED", "Customer did not ask for money back.")

    latest_paid = _latest(successful, PurchaseType.RENEWAL)
    if latest_paid is None:
        return _refund(RefundDecision.NONE, "R-NO-RENEWAL-CAPTURED",
                       "No captured renewal on the account; the Rs 1 trial is not refunded.")

    age = ticket.received_at - latest_paid.at
    opens = ticket.app_opens_since_renewal
    if age > REFUND_WINDOW:
        return _refund(RefundDecision.DENIED, "R-OUTSIDE-WINDOW",
                       f"Latest captured renewal is {age.days} days old; window is {REFUND_WINDOW.days} days.")
    if opens > LOW_USAGE_MAX_OPENS:
        return _refund(RefundDecision.DENIED, "R-USED-AFTER-RENEWAL",
                       f"App opened {opens} times since the renewal; refunds cover unused renewals only.")
    if latest_paid.amount_inr not in PLAN_PRICES_INR:
        return _refund(RefundDecision.HUMAN_REVIEW, "R-UNKNOWN-AMOUNT",
                       "Captured amount does not match a known plan price.", [latest_paid])

    blockers = []
    if opens > 0:
        blockers.append(f"app opened {opens} time(s) since renewal")
    if latest_paid.amount_inr > AUTO_REFUND_MAX_INR:
        blockers.append(f"amount above auto-approve limit of Rs {AUTO_REFUND_MAX_INR}")
    if not text_asks_for_refund(ticket):
        blockers.append("customer's own words do not ask for money back")
    blockers.extend(review_reasons)

    if blockers:
        return _refund(RefundDecision.HUMAN_REVIEW, "R-RENEWAL-REVIEW",
                       "Renewal inside the refund window, but: " + "; ".join(blockers) + ".",
                       [latest_paid])
    return _refund(RefundDecision.APPROVED, "R-UNUSED-RENEWAL",
                   f"Renewal charged {age.total_seconds() / 3600:.0f}h before the ticket, unused since, within the "
                   f"{REFUND_WINDOW.days}-day window and under the auto-approve limit.",
                   [latest_paid])


_CATEGORY_ACTIONS: dict[Category, list[str]] = {
    Category.UNAUTHORIZED_CHARGE: ["cancel_autorenew", "security_review"],
    Category.UNEXPECTED_CHARGE: ["cancel_autorenew"],
    Category.CANCELLATION: ["cancel_autorenew"],
    Category.PAYMENT_NOT_ACTIVATED: ["reconcile_payment"],
    Category.INVOICE: ["generate_gst_invoice"],
    Category.TECHNICAL: ["escalate_engineering"],
    Category.ACCOUNT: ["restore_account_data"],
}

# Categories where the work itself needs a person or a tool we do not have.
_HUMAN_CATEGORIES: dict[Category, str] = {
    Category.UNAUTHORIZED_CHARGE: "unauthorised-use claim",
    Category.PAYMENT_NOT_ACTIVATED: "payment reconciliation needed",
    Category.INVOICE: "finance must issue the GST invoice",
    Category.TECHNICAL: "engineering must investigate",
    Category.ACCOUNT: "account data restore needs an operator",
    Category.PRODUCT_QUESTION: "no product knowledge base; answer must come from a person",
}


def evaluate(
    ticket: Ticket,
    category: Category,
    wants_refund: bool,
    review_reasons: list[str],
) -> PolicyOutcome:
    refund = decide_refund(ticket, category, wants_refund, review_reasons)
    out = PolicyOutcome(refund=refund, trace=[f"refund:{refund.policy_rule}:{refund.decision}"])

    if refund.decision is RefundDecision.APPROVED:
        out.actions.append("issue_refund")
    if refund.decision is RefundDecision.HUMAN_REVIEW:
        out.human_reasons.append("refund needs sign-off")
    out.actions.extend(a for a in _CATEGORY_ACTIONS.get(category, []) if a not in out.actions)
    if category in _HUMAN_CATEGORIES:
        out.human_reasons.append(_HUMAN_CATEGORIES[category])

    text = f"{ticket.subject}\n{ticket.body}"
    floor = Severity.LOW
    if category in {Category.UNEXPECTED_CHARGE, Category.PAYMENT_NOT_ACTIVATED, Category.DUPLICATE_CHARGE}:
        floor = Severity.HIGH
    if _PUBLIC_THREAT.search(text):
        floor = max(floor, Severity.MEDIUM, key=lambda s: s.rank)
        out.trace.append("severity:public-threat")
    if category is Category.UNAUTHORIZED_CHARGE or _LEGAL_THREAT.search(text):
        floor = Severity.CRITICAL
        out.trace.append("severity:fraud-or-legal")
    if _renewal_due_soon(ticket):
        floor = max(floor, Severity.HIGH, key=lambda s: s.rank)
        out.trace.append("severity:trial-renews-within-24h")
        if category is Category.CANCELLATION:
            out.human_reasons.append("trial converts to a paid plan within 24h; cancel before it does")
    out.severity_floor = floor
    return out


def _renewal_due_soon(ticket: Ticket) -> bool:
    """A captured trial with no renewal after it converts within 24h of the trial."""
    trial = _latest(_successful(ticket), PurchaseType.TRIAL)
    if trial is None:
        return False
    if any(p.type is PurchaseType.RENEWAL and p.at >= trial.at for p in ticket.purchases):
        return False
    return ticket.received_at < trial.at + TRIAL_TO_RENEWAL
