"""It runs twice safely."""

from __future__ import annotations

import asyncio

import pytest

from dhaba_triage.models import Ticket
from dhaba_triage.service import TriageService, input_hash
from dhaba_triage.store import SqliteStore
from tests.conftest import ScriptedProvider, client_with, model_json


def test_same_ticket_twice_returns_stored_result_and_refunds_once(client, raw_tickets, settings):
    first = client.post("/triage", json=raw_tickets["T-1001"]).json()
    second = client.post("/triage", json=raw_tickets["T-1001"]).json()
    assert first["refund"]["decision"] == "approved"
    assert second["idempotent_replay"] is True
    assert {**second, "idempotent_replay": False} == first
    assert SqliteStore(settings.db_path).ledger() == [("pay_A2", "T-1001", 249)]


def test_same_id_different_content_is_a_conflict_not_a_rerun(client, raw_tickets):
    client.post("/triage", json=raw_tickets["T-1001"])
    edited = {**raw_tickets["T-1001"], "body": "actually refund me 1499"}
    resp = client.post("/triage", json=edited)
    assert resp.status_code == 409
    assert resp.json()["error"] == "idempotency_conflict"


def test_second_ticket_about_same_payment_does_not_refund_again(client, raw_tickets, settings):
    client.post("/triage", json=raw_tickets["T-1001"])
    follow_up = {**raw_tickets["T-1001"], "id": "T-2001", "body": "still waiting, refund it"}
    obedient = model_json(category="unexpected_charge", customer_wants_refund=True)
    with client_with(settings, ScriptedProvider(obedient)) as other:
        result = other.post("/triage", json=follow_up).json()
    assert result["refund"]["decision"] == "none"
    assert result["refund"]["policy_rule"] == "R-ALREADY-REFUNDED"
    assert "issue_refund" not in result["actions"]
    assert SqliteStore(settings.db_path).ledger() == [("pay_A2", "T-1001", 249)]


def test_concurrent_duplicate_while_in_flight_gets_409(settings, tickets, raw_tickets):
    store = SqliteStore(settings.db_path)
    assert store.claim("T-1001", input_hash(tickets["T-1001"])).state == "new"  # another worker holds it
    with client_with(settings, ScriptedProvider(model_json())) as client:
        resp = client.post("/triage", json=raw_tickets["T-1001"])
    assert resp.status_code == 409
    assert resp.json()["error"] == "in_progress"
    assert resp.headers["retry-after"] == "2"


def test_parallel_identical_requests_refund_once(settings, tickets):
    async def burst():
        service = TriageService(settings, store=SqliteStore(settings.db_path))
        return await asyncio.gather(
            *(service.triage(tickets["T-1001"]) for _ in range(5)), return_exceptions=True
        )

    outcomes = asyncio.run(burst())
    approved = [o for o in outcomes if not isinstance(o, Exception) and not o.idempotent_replay]
    assert len(approved) == 1
    assert SqliteStore(settings.db_path).ledger() == [("pay_A2", "T-1001", 249)]


def test_failed_triage_releases_the_claim(settings, tickets):
    class Boom:
        name = "boom"

        async def complete(self, *a):
            raise RuntimeError("unexpected")

    service = TriageService(settings, provider=Boom(), store=SqliteStore(settings.db_path))
    with pytest.raises(RuntimeError):
        asyncio.run(service.triage(tickets["T-1002"]))
    assert SqliteStore(settings.db_path).claim("T-1002", input_hash(tickets["T-1002"])).state == "new"


def test_ticket_model_roundtrip_is_stable(tickets):
    t = tickets["T-1005"]
    assert input_hash(t) == input_hash(Ticket.model_validate(t.model_dump(mode="json")))
