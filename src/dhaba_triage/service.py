"""Orchestration: idempotency -> model (or fallback) -> policy -> ledger -> result.

The pipeline for a new ticket is three steps, each a method:

    _assess   ticket -> Assessment     model call or fallback, policy, routing. No writes.
    _persist  Assessment -> result     reserve refunds and store the result, atomically.
    _build_result                      Assessment + ledger state -> response; runs inside
                                       the store's transaction, so it must stay pure.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from dataclasses import dataclass, field
from functools import partial
from typing import Literal

from . import fallback, injection, policy
from .breaker import CircuitBreaker
from .config import Settings
from .llm import ModelUnavailable, Provider, make_provider, run_model
from .logging_setup import log_event
from .models import (
    Confidence,
    ModelTriage,
    Refund,
    RefundDecision,
    Severity,
    Ticket,
    TriageResult,
)
from .replies import compose
from .store import RefundReservation, SqliteStore, TriageStore

log = logging.getLogger("dhaba_triage.service")

RETRY_PENALTY = 0.15
AMBIGUITY_CAP = 0.55
FALLBACK_CONFIDENCE = 0.3

Source = Literal["model", "fallback"]


class IdempotencyConflict(Exception):
    """Same ticket id, different content."""


class TriageInProgress(Exception):
    """Same ticket id is being processed by another request right now."""


def input_hash(ticket: Ticket) -> str:
    canonical = json.dumps(ticket.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def score_confidence(triage: ModelTriage, source: Source, attempts: int, threshold: float) -> Confidence:
    if source == "fallback":
        score, reported = FALLBACK_CONFIDENCE, None
    else:
        reported = triage.confidence
        score = reported - (RETRY_PENALTY if attempts > 1 else 0.0)
        if triage.ambiguity_note:
            score = min(score, AMBIGUITY_CAP)
    score = round(max(0.0, min(1.0, score)), 2)
    low = score < threshold
    action = ("needs_human=true; reply is a draft for a person to approve, never auto-sent"
              if low else "eligible for auto-send if no other human reason applies")
    return Confidence(score=score, model_reported=reported, low=low, action=action)


@dataclass(frozen=True)
class ModelOutcome:
    triage: ModelTriage
    source: Source
    attempts: int
    flags: list[str]


@dataclass
class Assessment:
    """Everything decided about a ticket before anything is written."""

    ticket: Ticket
    model: ModelOutcome
    policy: policy.PolicyOutcome
    severity: Severity
    confidence: Confidence
    human_reasons: list[str]
    flags: list[str]
    trace: list[str] = field(default_factory=list)

    @property
    def refund_reservation(self) -> RefundReservation:
        refund = self.policy.refund
        if refund.decision is not RefundDecision.APPROVED:
            return []
        return [(p.payment_id, p.amount_inr) for p in refund.payments]


class TriageService:
    def __init__(
        self,
        settings: Settings,
        provider: Provider | None = None,
        store: TriageStore | None = None,
        breaker: CircuitBreaker | None = None,
    ):
        self.settings = settings
        self.provider = provider or make_provider(settings)
        self.store: TriageStore = store or SqliteStore(settings.db_path)
        self.breaker = breaker or CircuitBreaker(
            failure_threshold=settings.breaker_failure_threshold,
            window_s=settings.breaker_window_s,
            cooldown_s=settings.breaker_cooldown_s,
        )
        self._llm_slots = asyncio.Semaphore(settings.max_concurrent_llm)

    # ------------------------------------------------------------ entry point

    async def triage(self, ticket: Ticket) -> TriageResult:
        started = time.perf_counter()
        claim = await asyncio.to_thread(self.store.claim, ticket.id, input_hash(ticket))
        if claim.state == "done":
            result = TriageResult.model_validate_json(claim.response_json or "")
            result.idempotent_replay = True
            log_event(log, "triage.replayed", ticket_id=ticket.id, idempotent_replay=True)
            return result
        if claim.state == "conflict":
            log_event(log, "triage.conflict", logging.WARNING, ticket_id=ticket.id)
            raise IdempotencyConflict(ticket.id)
        if claim.state == "in_progress":
            raise TriageInProgress(ticket.id)

        try:
            result = await self._persist(await self._assess(ticket))
        except BaseException:
            await asyncio.to_thread(self.store.release, ticket.id)
            raise

        log_event(
            log, "triage.completed", ticket_id=ticket.id, category=result.category, severity=result.severity,
            language=result.language, refund_decision=result.refund.decision, refund_rule=result.refund.policy_rule,
            refund_amount_inr=result.refund.amount_inr, needs_human=result.needs_human,
            human_reasons=result.human_reasons, confidence=result.confidence.score, source=result.source,
            attempts=result.model_attempts, flags=result.flags,
            latency_ms=round((time.perf_counter() - started) * 1000, 1),
        )
        return result

    # ------------------------------------------------------------ step 1: assess

    async def _assess(self, ticket: Ticket) -> Assessment:
        injection_hits = injection.detect(f"{ticket.subject}\n{ticket.body}")
        model = await self._call_model(ticket)

        review_reasons: list[str] = []
        human_reasons: list[str] = []
        if injection_hits:
            review_reasons.append("ticket contains instructions aimed at the assistant")
            human_reasons.append("possible prompt injection; review before replying")
        if model.source == "fallback":
            review_reasons.append("model unavailable, classification is a keyword guess")
            human_reasons.append("model output unavailable; rules-only result")

        triage = model.triage
        outcome = policy.evaluate(ticket, triage.category, triage.customer_wants_refund, review_reasons)
        severity = max(triage.severity, outcome.severity_floor, key=lambda s: s.rank)

        confidence = score_confidence(triage, model.source, model.attempts, self.settings.low_confidence_threshold)
        if confidence.low:
            human_reasons.append(f"confidence {confidence.score:.2f} below {self.settings.low_confidence_threshold}")
        human_reasons.extend(outcome.human_reasons)

        trace = [f"source:{model.source}", f"attempts:{model.attempts}", *outcome.trace]
        if severity is not triage.severity:
            trace.append(f"severity:raised:{triage.severity}->{severity}")

        return Assessment(
            ticket=ticket,
            model=model,
            policy=outcome,
            severity=severity,
            confidence=confidence,
            human_reasons=human_reasons,
            flags=[*(f"prompt_injection:{h}" for h in injection_hits), *model.flags],
            trace=trace,
        )

    async def _call_model(self, ticket: Ticket) -> ModelOutcome:
        """Model triage, or the rules-only fallback. Never raises for model trouble."""
        if not self.breaker.allow():
            return self._shed(ticket, "circuit_open")
        try:
            await asyncio.wait_for(self._llm_slots.acquire(), timeout=self.settings.llm_queue_wait_s)
        except TimeoutError:
            self.breaker.release_trial()
            return self._shed(ticket, "overloaded")
        try:
            run = await run_model(self.provider, ticket)
        except ModelUnavailable as exc:
            self._record_unavailable(exc)
            flags = [f"degraded:{exc.reason}", *(f"model_error:{e}" for e in exc.errors)]
            return ModelOutcome(fallback.classify(ticket), "fallback", exc.attempts, flags)
        except BaseException:
            self.breaker.release_trial()
            raise
        finally:
            self._llm_slots.release()
        self.breaker.record_success()
        return ModelOutcome(run.triage, "model", run.attempts, [f"model_error:{e}" for e in run.errors])

    def _shed(self, ticket: Ticket, reason: str) -> ModelOutcome:
        log_event(log, "model.shed", logging.WARNING, ticket_id=ticket.id, status=reason)
        return ModelOutcome(fallback.classify(ticket), "fallback", 0, [f"degraded:{reason}"])

    def _record_unavailable(self, exc: ModelUnavailable) -> None:
        if exc.reason == "provider_error":
            self.breaker.record_failure()
        elif exc.reason == "fixture_missing":
            self.breaker.release_trial()
        else:  # provider answered, just badly: it is up
            self.breaker.record_success()

    # ------------------------------------------------------------ step 2: persist

    async def _persist(self, assessment: Assessment) -> TriageResult:
        response_json = await asyncio.to_thread(
            self.store.finalize,
            assessment.ticket.id,
            assessment.refund_reservation,
            partial(self._build_result, assessment),
        )
        return TriageResult.model_validate_json(response_json)

    @staticmethod
    def _build_result(a: Assessment, already_refunded: dict[str, str]) -> tuple[str, bool]:
        refund, human_reasons, trace = a.policy.refund, list(a.human_reasons), list(a.trace)
        actions = list(a.policy.actions)
        reservation = a.refund_reservation

        if already_refunded:
            refund = Refund(
                decision=RefundDecision.NONE, policy_rule="R-ALREADY-REFUNDED",
                reason="Payment already approved for refund under another ticket.",
            )
            human_reasons.append("refund already approved on another ticket")
            trace.append("refund:ledger-hit")
            actions = [x for x in actions if x != "issue_refund"]
        elif reservation:
            refund = refund.model_copy(
                update={"idempotency_key": "refund:" + "+".join(pid for pid, _ in reservation)}
            )

        triage = a.model.triage
        result = TriageResult(
            ticket_id=a.ticket.id,
            category=triage.category,
            severity=a.severity,
            language=triage.language,
            refund=refund,
            reply_draft=compose(triage.reply_draft, refund, triage.language),
            needs_human=bool(human_reasons),
            human_reasons=list(dict.fromkeys(human_reasons)),
            actions=actions,
            confidence=a.confidence,
            summary=triage.summary,
            flags=a.flags,
            source=a.model.source,
            model_attempts=a.model.attempts,
            trace=trace,
        )
        return result.model_dump_json(), bool(reservation) and not already_refunded
