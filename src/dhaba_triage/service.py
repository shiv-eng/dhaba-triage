"""Orchestration: idempotency -> model (or fallback) -> policy -> ledger -> result."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time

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
    Ticket,
    TriageResult,
)
from .replies import compose
from .store import Store

log = logging.getLogger("dhaba_triage.service")

RETRY_PENALTY = 0.15
AMBIGUITY_CAP = 0.55
FALLBACK_CONFIDENCE = 0.3


class IdempotencyConflict(Exception):
    """Same ticket id, different content."""


class TriageInProgress(Exception):
    """Same ticket id is being processed by another request right now."""


def input_hash(ticket: Ticket) -> str:
    canonical = json.dumps(ticket.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


class TriageService:
    def __init__(
        self,
        settings: Settings,
        provider: Provider | None = None,
        store: Store | None = None,
        breaker: CircuitBreaker | None = None,
    ):
        self.settings = settings
        self.provider = provider or make_provider(settings)
        self.store = store or Store(settings.db_path)
        self.breaker = breaker or CircuitBreaker(
            failure_threshold=settings.breaker_failure_threshold,
            window_s=settings.breaker_window_s,
            cooldown_s=settings.breaker_cooldown_s,
        )
        self._llm_slots = asyncio.Semaphore(settings.max_concurrent_llm)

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
            result = await self._triage_new(ticket)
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

    async def _get_triage(self, ticket: Ticket) -> tuple[ModelTriage, str, int, list[str]]:
        """Returns (triage, source, attempts, flags). Never raises for model trouble."""
        if not self.breaker.allow():
            log_event(log, "model.shed", logging.WARNING, ticket_id=ticket.id, status="circuit_open")
            return fallback.classify(ticket), "fallback", 0, ["degraded:circuit_open"]
        try:
            await asyncio.wait_for(self._llm_slots.acquire(), timeout=self.settings.llm_queue_wait_s)
        except TimeoutError:
            self.breaker.release_trial()
            log_event(log, "model.shed", logging.WARNING, ticket_id=ticket.id, status="overloaded")
            return fallback.classify(ticket), "fallback", 0, ["degraded:overloaded"]
        try:
            run = await run_model(self.provider, ticket)
        except ModelUnavailable as exc:
            if exc.reason == "provider_error":
                self.breaker.record_failure()
            elif exc.reason == "fixture_missing":
                self.breaker.release_trial()
            else:  # provider answered, just badly: it is up
                self.breaker.record_success()
            flags = [f"degraded:{exc.reason}", *(f"model_error:{e}" for e in exc.errors)]
            return fallback.classify(ticket), "fallback", exc.attempts, flags
        except BaseException:
            self.breaker.release_trial()
            raise
        finally:
            self._llm_slots.release()
        self.breaker.record_success()
        flags = [f"model_error:{e}" for e in run.errors]
        return run.triage, "model", run.attempts, flags

    async def _triage_new(self, ticket: Ticket) -> TriageResult:
        injection_hits = injection.detect(f"{ticket.subject}\n{ticket.body}")
        triage, source, attempts, flags = await self._get_triage(ticket)
        flags = [*(f"prompt_injection:{h}" for h in injection_hits), *flags]

        review_reasons: list[str] = []
        human_reasons: list[str] = []
        if injection_hits:
            review_reasons.append("ticket contains instructions aimed at the assistant")
            human_reasons.append("possible prompt injection; review before replying")
        if source == "fallback":
            review_reasons.append("model unavailable, classification is a keyword guess")
            human_reasons.append("model output unavailable; rules-only result")

        outcome = policy.evaluate(ticket, triage.category, triage.customer_wants_refund, review_reasons)
        severity = max(triage.severity, outcome.severity_floor, key=lambda s: s.rank)

        confidence = self._confidence(triage, source, attempts)
        if confidence.low:
            human_reasons.append(f"confidence {confidence.score:.2f} below {self.settings.low_confidence_threshold}")
        human_reasons.extend(outcome.human_reasons)

        trace = [f"source:{source}", f"attempts:{attempts}", *outcome.trace]
        if severity is not triage.severity:
            trace.append(f"severity:raised:{triage.severity}->{severity}")

        refund = outcome.refund
        lines = [(p.payment_id, p.amount_inr) for p in refund.payments] if refund.decision is RefundDecision.APPROVED else []

        def build(already_refunded: dict[str, str]) -> tuple[str, bool]:
            final_refund, final_reasons, final_trace = refund, list(human_reasons), list(trace)
            if already_refunded:
                final_refund = Refund(
                    decision=RefundDecision.NONE, policy_rule="R-ALREADY-REFUNDED",
                    reason="Payment already approved for refund under another ticket.",
                )
                final_reasons.append("refund already approved on another ticket")
                final_trace.append("refund:ledger-hit")
            elif final_refund.decision is RefundDecision.APPROVED:
                final_refund = final_refund.model_copy(update={"idempotency_key": "refund:" + "+".join(pid for pid, _ in lines)})
            result = TriageResult(
                ticket_id=ticket.id,
                category=triage.category,
                severity=severity,
                language=triage.language,
                refund=final_refund,
                reply_draft=compose(triage.reply_draft, final_refund, triage.language),
                needs_human=bool(final_reasons),
                human_reasons=_dedupe(final_reasons),
                actions=[a for a in outcome.actions if not (already_refunded and a == "issue_refund")],
                confidence=confidence,
                summary=triage.summary,
                flags=flags,
                source=source,  # type: ignore[arg-type]
                model_attempts=attempts,
                trace=final_trace,
            )
            return result.model_dump_json(), bool(lines) and not already_refunded

        response_json = await asyncio.to_thread(self.store.finalize, ticket.id, lines, build)
        return TriageResult.model_validate_json(response_json)

    def _confidence(self, triage: ModelTriage, source: str, attempts: int) -> Confidence:
        threshold = self.settings.low_confidence_threshold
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


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))

