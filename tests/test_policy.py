"""The money gate, tested without any model in the loop."""

from __future__ import annotations

from datetime import datetime, timedelta

from dhaba_triage.models import Category, Refund, RefundDecision, Ticket
from dhaba_triage.policy import REFUND_RULES, RefundContext, decide_refund, evaluate

NOW = datetime.fromisoformat("2026-09-10T12:00:00+05:30")


def ticket(purchases, opens=0, body="please refund", received=NOW) -> Ticket:
    return Ticket.model_validate({
        "id": "T-X", "received_at": received.isoformat(), "subject": "", "body": body,
        "purchases": [
            {"id": f"p{i}", "type": t, "amount_inr": a, "status": s, "at": (received - age).isoformat()}
            for i, (t, a, s, age) in enumerate(purchases)
        ],
        "app_opens_since_renewal": opens,
    })


TRIAL_THEN_RENEWAL = [("trial", 1, "successful", timedelta(days=2)), ("renewal", 249, "successful", timedelta(days=1))]


def test_unused_recent_monthly_renewal_is_auto_approved():
    r = decide_refund(ticket(TRIAL_THEN_RENEWAL), Category.UNEXPECTED_CHARGE, True, [])
    assert r.decision is RefundDecision.APPROVED
    assert r.amount_inr == 249
    assert [p.payment_id for p in r.payments] == ["p1"]


def test_annual_renewal_goes_to_a_person_even_when_unused():
    t = ticket([("renewal", 1499, "successful", timedelta(hours=1))])
    r = decide_refund(t, Category.UNEXPECTED_CHARGE, True, [])
    assert r.decision is RefundDecision.HUMAN_REVIEW
    assert r.amount_inr == 1499


def test_some_usage_after_renewal_needs_review_heavy_usage_is_denied():
    assert decide_refund(ticket(TRIAL_THEN_RENEWAL, opens=2), Category.REFUND_REQUEST, True, []).decision \
        is RefundDecision.HUMAN_REVIEW
    assert decide_refund(ticket(TRIAL_THEN_RENEWAL, opens=40), Category.REFUND_REQUEST, True, []).decision \
        is RefundDecision.DENIED


def test_outside_window_is_denied():
    t = ticket([("renewal", 249, "successful", timedelta(days=20))])
    assert decide_refund(t, Category.REFUND_REQUEST, True, []).decision is RefundDecision.DENIED


def test_model_saying_refund_is_not_enough_without_customer_asking():
    t = ticket(TRIAL_THEN_RENEWAL, body="the app is slow")
    r = decide_refund(t, Category.UNEXPECTED_CHARGE, True, [])
    assert r.decision is RefundDecision.HUMAN_REVIEW
    assert "own words" in r.reason


def test_any_review_reason_blocks_auto_approval():
    r = decide_refund(ticket(TRIAL_THEN_RENEWAL), Category.UNEXPECTED_CHARGE, True, ["injection"])
    assert r.decision is RefundDecision.HUMAN_REVIEW


def test_unauthorised_claim_is_never_auto_approved_and_covers_all_captured_payments():
    t = ticket([*TRIAL_THEN_RENEWAL, ("renewal", 249, "failed", timedelta(hours=1))])
    r = decide_refund(t, Category.UNAUTHORIZED_CHARGE, True, [])
    assert r.decision is RefundDecision.HUMAN_REVIEW
    assert r.amount_inr == 250  # failed attempt excluded


def test_duplicate_with_one_failed_attempt_is_denied():
    t = ticket([("renewal", 249, "failed", timedelta(minutes=10)), ("renewal", 249, "successful", timedelta(minutes=7))])
    assert decide_refund(t, Category.DUPLICATE_CHARGE, True, []).decision is RefundDecision.DENIED


def test_real_duplicate_refunds_only_the_later_charge():
    t = ticket([("renewal", 249, "successful", timedelta(minutes=10)), ("renewal", 249, "successful", timedelta(minutes=7))])
    r = decide_refund(t, Category.DUPLICATE_CHARGE, True, [])
    assert r.decision is RefundDecision.APPROVED
    assert [p.payment_id for p in r.payments] == ["p1"]


def test_pending_payment_has_nothing_to_refund():
    t = ticket([("trial", 1, "successful", timedelta(days=2)), ("renewal", 249, "initiated", timedelta(days=1))])
    assert decide_refund(t, Category.PAYMENT_NOT_ACTIVATED, False, []).decision is RefundDecision.NONE


def test_trial_alone_is_never_refunded():
    t = ticket([("trial", 1, "successful", timedelta(minutes=5))])
    assert decide_refund(t, Category.REFUND_REQUEST, True, []).decision is RefundDecision.NONE


def test_category_cannot_unlock_money_on_an_old_heavily_used_renewal(tickets):
    # Whatever category the model picks for T-1003, the facts say no.
    for category in Category:
        r = decide_refund(tickets["T-1003"], category, True, [])
        assert r.decision is not RefundDecision.APPROVED, category


def test_every_sample_ticket_and_category_is_decided_by_a_named_rule(tickets):
    for t in tickets.values():
        for category in Category:
            for wants in (True, False):
                assert decide_refund(t, category, wants, []).policy_rule != "R-NO-RULE"


def test_a_rule_list_that_misses_a_case_fails_toward_a_person():
    r = decide_refund(ticket(TRIAL_THEN_RENEWAL), Category.UNEXPECTED_CHARGE, True, [], rules=())
    assert r.decision is RefundDecision.HUMAN_REVIEW
    assert r.policy_rule == "R-NO-RULE"


def test_a_new_rule_is_one_function_in_the_list():
    def freeze_refunds(ctx: RefundContext):
        return Refund(decision=RefundDecision.HUMAN_REVIEW, reason="refunds frozen", policy_rule="R-FREEZE")

    r = decide_refund(ticket(TRIAL_THEN_RENEWAL), Category.UNEXPECTED_CHARGE, True, [],
                      rules=(freeze_refunds, *REFUND_RULES))
    assert r.policy_rule == "R-FREEZE"


def test_severity_floors(tickets):
    assert evaluate(tickets["T-1008"], Category.UNAUTHORIZED_CHARGE, True, []).severity_floor.value == "critical"
    assert evaluate(tickets["T-1004"], Category.CANCELLATION, False, []).severity_floor.value == "high"
    assert evaluate(tickets["T-1012"], Category.REFUND_REQUEST, True, []).severity_floor.value == "medium"
