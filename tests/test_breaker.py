"""Circuit breaker: opens on provider errors, sheds load, recovers, and never
lets money through while it is open."""

from __future__ import annotations

import asyncio
import io
import logging

import pytest

from dhaba_triage.breaker import BreakerState, CircuitBreaker
from dhaba_triage.llm import ProviderError
from dhaba_triage.logging_setup import JsonFormatter
from dhaba_triage.models import RefundDecision, Ticket
from dhaba_triage.service import TriageService
from dhaba_triage.store import SqliteStore
from tests.conftest import model_json


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FlakyProvider:
    """Raises a provider error while ``down``; otherwise answers with valid JSON."""

    name = "flaky"

    def __init__(self, answer: str):
        self.answer = answer
        self.down = True
        self.calls = 0

    async def complete(self, messages, ticket_id, attempt):
        self.calls += 1
        if self.down:
            raise ProviderError("flaky: 503")
        return self.answer


def _ticket(raw: dict, n: int) -> Ticket:
    return Ticket.model_validate({**raw, "id": f"{raw['id']}-{n}"})


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def make_service(settings, clock):
    def make(provider):
        breaker = CircuitBreaker(failure_threshold=5, window_s=30, cooldown_s=30, clock=clock)
        return TriageService(settings, provider=provider, store=SqliteStore(settings.db_path), breaker=breaker)
    return make


# ---------------------------------------------------------------- unit

def test_failures_outside_the_window_do_not_open_it(clock):
    breaker = CircuitBreaker(failure_threshold=5, window_s=30, cooldown_s=30, clock=clock)
    for _ in range(4):
        breaker.record_failure()
    clock.now += 31  # the first four age out
    breaker.record_failure()
    assert breaker.state is BreakerState.CLOSED


def test_half_open_admits_exactly_one_trial(clock):
    breaker = CircuitBreaker(failure_threshold=1, window_s=30, cooldown_s=30, clock=clock)
    breaker.record_failure()
    assert not breaker.allow()
    clock.now += 30
    assert breaker.allow() is True          # the trial
    assert breaker.state is BreakerState.HALF_OPEN
    assert breaker.allow() is False         # everyone else, while the trial is out
    breaker.record_failure()                # trial failed
    assert breaker.state is BreakerState.OPEN
    assert not breaker.allow()              # full cooldown again


# ---------------------------------------------------------------- service

def test_breaker_opens_sheds_load_and_recovers(make_service, clock, tickets):
    provider = FlakyProvider(model_json(category="technical", severity="high"))
    service = make_service(provider)
    base = tickets["T-1002"].model_dump(mode="json")

    async def run(n):
        return await service.triage(_ticket(base, n))

    # 5 provider errors within the window -> open
    for n in range(5):
        assert asyncio.run(run(n)).flags[0] == "degraded:provider_error"
    assert service.breaker.state is BreakerState.OPEN
    assert provider.calls == 5

    # open: answered from the rules, the provider is not called at all
    shed = asyncio.run(run(5))
    assert shed.source == "fallback"
    assert "degraded:circuit_open" in shed.flags
    assert shed.needs_human is True
    assert shed.model_attempts == 0
    assert provider.calls == 5

    # provider comes back; still shed until the cooldown has passed
    provider.down = False
    clock.now += 29
    assert asyncio.run(run(6)).source == "fallback"
    assert provider.calls == 5

    # after cooldown: one trial goes through, succeeds, breaker closes
    clock.now += 1
    trial = asyncio.run(run(7))
    assert trial.source == "model"
    assert provider.calls == 6
    assert service.breaker.state is BreakerState.CLOSED
    assert asyncio.run(run(8)).source == "model"


def test_failed_trial_reopens_for_another_full_cooldown(make_service, clock, tickets):
    provider = FlakyProvider(model_json())
    service = make_service(provider)
    base = tickets["T-1002"].model_dump(mode="json")
    for n in range(5):
        asyncio.run(service.triage(_ticket(base, n)))
    clock.now += 30
    asyncio.run(service.triage(_ticket(base, 5)))  # trial, provider still down
    assert service.breaker.state is BreakerState.OPEN
    assert provider.calls == 6
    clock.now += 29
    asyncio.run(service.triage(_ticket(base, 6)))
    assert provider.calls == 6


def test_no_refund_is_auto_approved_while_the_breaker_is_open(make_service, settings, tickets):
    """T-1001's facts auto-approve Rs 249 when the model is healthy. With the
    breaker open the same ticket must reach a person and reserve nothing."""
    provider = FlakyProvider(model_json(category="unexpected_charge", customer_wants_refund=True))
    service = make_service(provider)
    noise = tickets["T-1002"].model_dump(mode="json")
    for n in range(5):
        asyncio.run(service.triage(_ticket(noise, n)))
    assert service.breaker.state is BreakerState.OPEN

    result = asyncio.run(service.triage(tickets["T-1001"]))
    assert "degraded:circuit_open" in result.flags
    assert result.refund.decision is not RefundDecision.APPROVED
    assert result.refund.decision is RefundDecision.HUMAN_REVIEW
    assert "issue_refund" not in result.actions
    assert result.needs_human is True
    assert "approved a refund" not in result.reply_draft
    assert SqliteStore(settings.db_path).ledger() == []


def test_bad_json_does_not_trip_the_breaker(make_service, tickets):
    """A model that answers badly is up; that is the retry path's problem."""
    provider = FlakyProvider("not json")
    provider.down = False
    service = make_service(provider)
    base = tickets["T-1002"].model_dump(mode="json")
    for n in range(6):
        asyncio.run(service.triage(_ticket(base, n)))
    assert service.breaker.state is BreakerState.CLOSED


def test_missing_fixtures_do_not_trip_the_breaker(settings, tickets):
    service = TriageService(settings, store=SqliteStore(settings.db_path))  # fixture mode
    base = tickets["T-1002"].model_dump(mode="json")
    for n in range(6):
        assert asyncio.run(service.triage(_ticket(base, n))).flags[0] == "degraded:fixture_missing"
    assert service.breaker.state is BreakerState.CLOSED
    assert asyncio.run(service.triage(tickets["T-1002"])).source == "model"


def test_breaker_logs_carry_no_ticket_text(make_service, tickets):
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("dhaba_triage")
    logger.addHandler(handler)
    try:
        service = make_service(FlakyProvider(model_json()))
        base = tickets["T-1008"].model_dump(mode="json")
        for n in range(6):
            asyncio.run(service.triage(_ticket(base, n)))
    finally:
        logger.removeHandler(handler)
    logs = stream.getvalue()
    assert '"status": "closed->open"' in logs
    assert '"status": "circuit_open"' in logs
    for fragment in ("father", "cyber cell", "never installed", "three charges"):
        assert fragment not in logs.lower()
