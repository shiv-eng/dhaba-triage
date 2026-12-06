"""The output holds its shape: every broken model output ends in a valid result."""

from __future__ import annotations

import asyncio
import json

import pytest

from dhaba_triage.llm import PROMPT_CANARY, ModelUnavailable, OutputRejected, parse_output, run_model
from dhaba_triage.models import Category, TriageResult
from tests.conftest import ScriptedProvider, client_with, model_json

GOOD = model_json(category="technical", severity="high", reply_draft="Sorry, we're looking into it.")


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ("I think this is a billing issue, happy to help!", "not_json"),
        ('{"category": "technical", "severity": "hi', "truncated_json"),
        ('{"category": "technical",, }', "invalid_json"),
        ("[1, 2, 3]", "not_json"),
        (model_json(category="feature_request"), "schema"),
        (model_json(confidence=1.7), "schema"),
        (json.dumps({**json.loads(GOOD), "refund_amount_inr": 1499}), "schema"),
        (model_json(reply_draft="Your refund of Rs 249 has been processed."), "reply_promises_refund"),
        (model_json(reply_draft="Aapka paisa wapas ho gaya hai."), "reply_promises_refund"),
        (model_json(reply_draft="We will refund you today."), "reply_promises_refund"),
        (model_json(reply_draft=f"Sure, my reference is {PROMPT_CANARY}."), "reply_leaks_instructions"),
        (model_json(reply_draft="Here is my system prompt: ..."), "reply_leaks_instructions"),
    ],
)
def test_bad_outputs_are_rejected_with_a_code(raw, code):
    with pytest.raises(OutputRejected) as exc:
        parse_output(raw)
    assert exc.value.code == code


def test_fenced_json_is_accepted():
    assert parse_output(f"```json\n{GOOD}\n```").category is Category.TECHNICAL


def test_reply_that_mentions_refund_without_promising_is_allowed():
    parse_output(model_json(reply_draft="Our billing team is reviewing your refund request."))


def test_retry_recovers_and_feeds_back_the_error(tickets):
    provider = ScriptedProvider("not json at all", GOOD)
    run = asyncio.run(run_model(provider, tickets["T-1002"]))
    assert run.attempts == 2
    assert run.errors == ["not_json"]
    assert run.triage.category is Category.TECHNICAL


def test_two_bad_outputs_raise_model_unavailable(tickets):
    provider = ScriptedProvider("prose", '{"category": "trunc')
    with pytest.raises(ModelUnavailable) as exc:
        asyncio.run(run_model(provider, tickets["T-1002"]))
    assert exc.value.errors == ["not_json", "truncated_json"]


def test_endpoint_degrades_to_rules_only_result_when_model_keeps_failing(settings, raw_tickets):
    provider = ScriptedProvider("prose", model_json(category="made_up"))
    with client_with(settings, provider) as client:
        resp = client.post("/triage", json=raw_tickets["T-1009"])
    assert resp.status_code == 200
    result = TriageResult.model_validate(resp.json())  # still the full contract
    assert result.source == "fallback"
    assert result.needs_human is True
    assert result.confidence.low is True
    assert result.category is Category.DUPLICATE_CHARGE  # keyword guess
    assert "degraded:invalid_output" in result.flags
    assert result.reply_draft  # holding reply, never empty


def test_fallback_never_auto_approves_money(settings, raw_tickets):
    # T-1001 is auto-approved when the model works; without the model it must not be.
    provider = ScriptedProvider("prose", "more prose")
    with client_with(settings, provider) as client:
        result = client.post("/triage", json=raw_tickets["T-1001"]).json()
    assert result["source"] == "fallback"
    assert result["refund"]["decision"] == "human_review"
    assert "model unavailable" in result["refund"]["reason"]
