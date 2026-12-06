"""Backpressure: when model slots are full, requests are served the rules-only
result instead of queueing without bound."""

from __future__ import annotations

import asyncio
from dataclasses import replace

from dhaba_triage.service import TriageService
from dhaba_triage.store import SqliteStore
from tests.conftest import model_json


class SlowProvider:
    name = "slow"

    def __init__(self, delay: float):
        self.delay = delay

    async def complete(self, messages, ticket_id, attempt):
        await asyncio.sleep(self.delay)
        return model_json(category="technical")


def test_requests_beyond_capacity_are_shed_to_fallback(settings, tickets):
    settings = replace(settings, max_concurrent_llm=1, llm_queue_wait_s=0.05)

    async def burst():
        service = TriageService(settings, provider=SlowProvider(0.3), store=SqliteStore(settings.db_path))
        return await asyncio.gather(service.triage(tickets["T-1002"]), service.triage(tickets["T-1007"]))

    first, second = asyncio.run(burst())
    sources = sorted([first.source, second.source])
    assert sources == ["fallback", "model"]
    shed = first if first.source == "fallback" else second
    assert "degraded:overloaded" in shed.flags
    assert shed.needs_human is True
    assert shed.model_attempts == 0
