"""Deterministic money and escalation policy.

Nothing in this module reads model prose. Its inputs are billing facts from the
ticket and two *enum* signals from the model (category, customer_wants_refund).
The model can push a ticket toward review; it cannot make money move: every
amount and payment id below comes from ``ticket.purchases``, and auto-approval
additionally requires the customer's own words to ask for money back.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from functools import cached_property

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


@dataclass(frozen=True)
class RefundContext:
    """What every refund rule may look at. Built once per ticket."""

    ticket: Ticket
    category: Category
    wants_refund: bool
    review_reasons: tuple[str, ...]

    @cached_property
    def successful(self) -> list[Purchase]:
        return _successful(self.ticket)

    @cached_property
    def latest_renewal(self) -> Purchase | None:
        """Latest renewal attempt in any status."""
        return _latest(self.ticket.purchases, PurchaseType.RENEWAL)

    @cached_property
    def latest_paid_renewal(self) -> Purchase | None:
        return _latest(self.successful, PurchaseType.RENEWAL)

    @property
    def opens(self) -> int:
        return self.ticket.app_opens_since_renewal


# A rule returns a decision, or None to pass the ticket to the next rule.
RefundRule = Callable[[RefundContext], Refund | None]


def _rule_unauthorised(ctx: RefundContext) -> Refund | None:
    if ctx.category is not Category.UNAUTHORIZED_CHARGE:
        return None
    if not ctx.successful:
        return _refund(RefundDecision.NONE, "R-FRAUD-NOTHING-CAPTURED",
                       "Unauthorised-use claim but no captured payment on the account.")
    return _refund(
        RefundDecision.HUMAN_REVIEW, "R-FRAUD",
        "Unauthorised-use claim. Never auto-decided: a person verifies the account "
        "holder and, if upheld, refunds every captured payment listed.",
        ctx.successful,
    )


def _rule_duplicate(ctx: RefundContext) -> Refund | None:
    if ctx.category is not Category.DUPLICATE_CHARGE:
        return None
    renewals = sorted((p for p in ctx.successful if p.type is PurchaseType.RENEWAL), key=lambda p: p.at)
    for earlier, later in zip(renewals, renewals[1:]):
        if later.at - earlier.at < timedelta(hours=24) and later.amount_inr == earlier.amount_inr:
            decision = (RefundDecision.APPROVED
                        if later.amount_inr <= AUTO_REFUND_MAX_INR and not ctx.review_reasons
                        else RefundDecision.HUMAN_REVIEW)
            return _refund(decision, "R-DUP-CAPTURED",
                           "Two captured renewals of the same amount within 24h; refund the later one.",
                           [later])
    return _refund(
        RefundDecision.DENIED, "R-DUP-NOT-CAPTURED",
        "Only one renewal was captured; the other attempt failed and was never charged. "
        "Any bank-side hold for a failed attempt is released by the bank.",
    )


def _rule_payment_pending(ctx: RefundContext) -> Refund | None:
    renewal = ctx.latest_renewal
    if ctx.category is not Category.PAYMENT_NOT_ACTIVATED or renewal is None:
        return None
    if renewal.status is not PurchaseStatus.INITIATED:
        return None
    return _refund(
        RefundDecision.NONE, "R-PAYMENT-PENDING",
        "Latest renewal is 'initiated', not captured, so there is nothing of ours to refund. "
        "Needs payment reconciliation: either it captures and the plan activates, or the bank reverses it.",
    )


def _rule_not_requested(ctx: RefundContext) -> Refund | None:
    if ctx.wants_refund or ctx.category in {Category.UNEXPECTED_CHARGE, Category.REFUND_REQUEST}:
        return None
    return _refund(RefundDecision.NONE, "R-NOT-REQUESTED", "Customer did not ask for money back.")


def _rule_no_paid_renewal(ctx: RefundContext) -> Refund | None:
    if ctx.latest_paid_renewal is not None:
        return None
    return _refund(RefundDecision.NONE, "R-NO-RENEWAL-CAPTURED",
                   "No captured renewal on the account; the Rs 1 trial is not refunded.")


def _rule_outside_window(ctx: RefundContext) -> Refund | None:
    paid = ctx.latest_paid_renewal
    if paid is None or ctx.ticket.received_at - paid.at <= REFUND_WINDOW:
        return None
    age = ctx.ticket.received_at - paid.at
    return _refund(RefundDecision.DENIED, "R-OUTSIDE-WINDOW",
                   f"Latest captured renewal is {age.days} days old; window is {REFUND_WINDOW.days} days.")


def _rule_used_after_renewal(ctx: RefundContext) -> Refund | None:
    if ctx.opens <= LOW_USAGE_MAX_OPENS:
        return None
    return _refund(RefundDecision.DENIED, "R-USED-AFTER-RENEWAL",
                   f"App opened {ctx.opens} times since the renewal; refunds cover unused renewals only.")


def _rule_unknown_amount(ctx: RefundContext) -> Refund | None:
    paid = ctx.latest_paid_renewal
    if paid is None or paid.amount_inr in PLAN_PRICES_INR:
        return None
    return _refund(RefundDecision.HUMAN_REVIEW, "R-UNKNOWN-AMOUNT",
                   "Captured amount does not match a known plan price.", [paid])


def _rule_recent_renewal(ctx: RefundContext) -> Refund | None:
    """Last rule: every earlier check passed, so the renewal is recent, lightly
    used and a known price. Approve only if nothing at all argues against it."""
    paid = ctx.latest_paid_renewal
    if paid is None:
        return None
    blockers = []
    if ctx.opens > 0:
        blockers.append(f"app opened {ctx.opens} time(s) since renewal")
    if paid.amount_inr > AUTO_REFUND_MAX_INR:
        blockers.append(f"amount above auto-approve limit of Rs {AUTO_REFUND_MAX_INR}")
    if not text_asks_for_refund(ctx.ticket):
        blockers.append("customer's own words do not ask for money back")
    blockers.extend(ctx.review_reasons)

    if blockers:
        return _refund(RefundDecision.HUMAN_REVIEW, "R-RENEWAL-REVIEW",
                       "Renewal inside the refund window, but: " + "; ".join(blockers) + ".",
                       [paid])
    age = ctx.ticket.received_at - paid.at
    return _refund(RefundDecision.APPROVED, "R-UNUSED-RENEWAL",
                   f"Renewal charged {age.total_seconds() / 3600:.0f}h before the ticket, unused since, within the "
                   f"{REFUND_WINDOW.days}-day window and under the auto-approve limit.",
                   [paid])


# Order matters: the first rule to return a decision wins. Category-specific
# rules come first; the generic renewal checks run from cheapest "no" to the
# only rule that can say yes. A new rule is one function and one line here.
REFUND_RULES: tuple[RefundRule, ...] = (
    _rule_unauthorised,
    _rule_duplicate,
    _rule_payment_pending,
    _rule_not_requested,
    _rule_no_paid_renewal,
    _rule_outside_window,
    _rule_used_after_renewal,
    _rule_unknown_amount,
    _rule_recent_renewal,
)

def decide_refund(
    ticket: Ticket,
    category: Category,
    wants_refund: bool,
    review_reasons: list[str],
    rules: tuple[RefundRule, ...] = REFUND_RULES,
) -> Refund:
    """``review_reasons`` are caller-side reasons not to trust this ticket
    (instructions aimed at the assistant, model unavailable). Any one of them
    turns an APPROVED outcome into HUMAN_REVIEW; none can create a refund."""
    ctx = RefundContext(ticket, category, wants_refund, tuple(review_reasons))
    for rule in rules:
        decision = rule(ctx)
        if decision is not None:
            return decision
    # Safety net: unreachable with REFUND_RULES, but a rule list that misses a
    # case must fail toward a person, never toward money.
    return _refund(RefundDecision.HUMAN_REVIEW, "R-NO-RULE", "No refund rule matched this ticket; a person decides.")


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
