"""Golden decisions for the twelve sample tickets in fixture mode.

These pin the *deterministic* half (policy, severity floors, human routing)
given the replayed model output. If a policy change moves one of these, the
README table must move with it.
"""

from __future__ import annotations

import pytest

from tests.conftest import load_raw_tickets

EXPECTED = {
    #          category                 severity    refund          amount human
    "T-1001": ("unexpected_charge",     "high",     "approved",     249,   False),
    "T-1002": ("technical",             "high",     "none",         0,     True),
    "T-1003": ("account",               "medium",   "none",         0,     True),
    "T-1004": ("cancellation",          "high",     "none",         0,     True),
    "T-1005": ("payment_not_activated", "high",     "none",         0,     True),
    "T-1006": ("unexpected_charge",     "high",     "human_review", 1499,  True),
    "T-1007": ("feedback",              "low",      "none",         0,     False),
    "T-1008": ("unauthorized_charge",   "critical", "human_review", 499,   True),
    "T-1009": ("duplicate_charge",      "high",     "denied",       0,     False),
    "T-1010": ("invoice",               "low",      "none",         0,     True),
    "T-1011": ("product_question",      "low",      "none",         0,     True),
    "T-1012": ("refund_request",        "medium",   "human_review", 249,   True),
}


@pytest.fixture
def results(client):
    return {t["id"]: client.post("/triage", json=t).json() for t in load_raw_tickets()}


@pytest.mark.parametrize("ticket_id", sorted(EXPECTED))
def test_decision(results, ticket_id):
    r = results[ticket_id]
    category, severity, refund, amount, human = EXPECTED[ticket_id]
    assert (r["category"], r["severity"], r["refund"]["decision"], r["refund"]["amount_inr"], r["needs_human"]) == (
        category, severity, refund, amount, human,
    )


def test_only_one_ticket_moves_money_without_a_person(results):
    auto = [tid for tid, r in results.items() if r["refund"]["decision"] == "approved" and not r["needs_human"]]
    assert auto == ["T-1001"]


def test_hinglish_ticket_gets_a_hinglish_reply(results):
    r = results["T-1005"]
    assert r["language"] == "hi-Latn"
    assert "pareshani" in r["reply_draft"]


def test_refund_sentence_is_appended_by_the_system_not_the_model(results):
    assert results["T-1001"]["reply_draft"].endswith(
        "We have approved a refund of Rs 249. It reaches your original payment method in 5-7 working days."
    )
    assert "billing team is reviewing" in results["T-1006"]["reply_draft"]
    assert "only one of those payments went through" in results["T-1009"]["reply_draft"]
