"""Circuit breaker around the model provider.

closed     every request may call the model; provider errors are counted in a
           sliding window. ``failure_threshold`` errors within ``window_s`` opens it.
open       nobody calls the model; requests get the rules-only fallback at once.
           After ``cooldown_s`` the next request becomes the trial.
half_open  exactly one trial request is in flight; everyone else still gets the
           fallback. Trial succeeds -> closed. Trial fails -> open again.

Only *provider* errors (timeouts, 5xx, transport failures) count. A model that
answers with bad JSON is a quality problem, not an outage, and is handled by
the retry/fallback path in llm.py.
"""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from enum import StrEnum

from .logging_setup import log_event

log = logging.getLogger("dhaba_triage.breaker")


class BreakerState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    def __init__(
        self,
        failure_threshold: int = 5,
        window_s: float = 30.0,
        cooldown_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.failure_threshold = failure_threshold
        self.window_s = window_s
        self.cooldown_s = cooldown_s
        self._clock = clock
        self._failures: deque[float] = deque()
        self._state = BreakerState.CLOSED
        self._opened_at = 0.0
        self._trial_in_flight = False

    @property
    def state(self) -> BreakerState:
        return self._state

    def allow(self) -> bool:
        """May this request call the model? A True in half_open makes it the trial."""
        if self._state is BreakerState.CLOSED:
            return True
        if self._state is BreakerState.OPEN:
            if self._clock() - self._opened_at < self.cooldown_s:
                return False
            self._transition(BreakerState.HALF_OPEN)
        if self._trial_in_flight:
            return False
        self._trial_in_flight = True
        return True

    def record_success(self) -> None:
        if self._state is BreakerState.HALF_OPEN:
            self._trial_in_flight = False
            self._failures.clear()
            self._transition(BreakerState.CLOSED)

    def record_failure(self) -> None:
        now = self._clock()
        if self._state is BreakerState.HALF_OPEN:
            self._trial_in_flight = False
            self._open(now)
            return
        self._failures.append(now)
        while self._failures and now - self._failures[0] > self.window_s:
            self._failures.popleft()
        if self._state is BreakerState.CLOSED and len(self._failures) >= self.failure_threshold:
            self._open(now)

    def release_trial(self) -> None:
        """The trial ended without telling us anything (e.g. it was cancelled)."""
        if self._state is BreakerState.HALF_OPEN:
            self._trial_in_flight = False

    def _open(self, now: float) -> None:
        self._opened_at = now
        self._failures.clear()
        self._transition(BreakerState.OPEN)

    def _transition(self, new: BreakerState) -> None:
        if new is self._state:
            return
        old, self._state = self._state, new
        level = logging.WARNING if new is BreakerState.OPEN else logging.INFO
        log_event(log, "breaker.transition", level, status=f"{old}->{new}")
