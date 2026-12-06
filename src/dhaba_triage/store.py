"""SQLite persistence for idempotency and the refund ledger.

Two guarantees, both enforced by primary keys rather than by application code:

* ``triage_results.ticket_id`` - one result per ticket id. A repeat returns the
  stored result; a repeat with *different* content is a conflict, not a re-run.
* ``refund_ledger.payment_id`` - a payment can be approved for refund once,
  across all tickets. Two tickets about the same charge cannot both refund it.

The ledger row is written in the same transaction as the result that approves
it, so there is never an approved refund without a stored decision or the
reverse.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol

SCHEMA = """
CREATE TABLE IF NOT EXISTS triage_results (
    ticket_id     TEXT PRIMARY KEY,
    input_hash    TEXT NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('processing', 'done')),
    response_json TEXT,
    claimed_at    REAL NOT NULL,
    completed_at  REAL
);
CREATE TABLE IF NOT EXISTS refund_ledger (
    payment_id   TEXT PRIMARY KEY,
    ticket_id    TEXT NOT NULL REFERENCES triage_results(ticket_id),
    amount_inr   INTEGER NOT NULL CHECK (amount_inr > 0),
    reserved_at  REAL NOT NULL
);
"""

STALE_CLAIM_S = 120.0

ClaimState = Literal["new", "done", "conflict", "in_progress"]


@dataclass
class Claim:
    state: ClaimState
    response_json: str | None = None


# (payment_id, amount_inr) pairs to reserve in the ledger
RefundReservation = list[tuple[str, int]]
# Given {payment_id: other_ticket_id} already in the ledger, returns
# (response_json, whether to reserve the refunds).
ResponseBuilder = Callable[[dict[str, str]], tuple[str, bool]]


class TriageStore(Protocol):
    """What the service needs from persistence. SQLite implements it here; a
    Postgres implementation needs the same two guarantees: one result per
    ticket id, one refund per payment id, and finalize() atomic."""

    def claim(self, ticket_id: str, input_hash: str) -> Claim: ...

    def release(self, ticket_id: str) -> None: ...

    def finalize(self, ticket_id: str, refunds: RefundReservation, build_response: ResponseBuilder) -> str: ...

    def ledger(self) -> list[tuple[str, str, int]]: ...


class SqliteStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        # One short-lived connection per operation: safe across threads, and
        # BEGIN IMMEDIATE takes the write lock up front so read-then-write
        # sequences cannot interleave between workers.
        conn = sqlite3.connect(self.path, timeout=5.0, isolation_level=None)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            yield conn
        finally:
            conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")

    def claim(self, ticket_id: str, input_hash: str) -> Claim:
        now = time.time()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT input_hash, status, response_json, claimed_at FROM triage_results WHERE ticket_id = ?",
                (ticket_id,),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO triage_results (ticket_id, input_hash, status, claimed_at) VALUES (?, ?, 'processing', ?)",
                    (ticket_id, input_hash, now),
                )
                return Claim("new")
            stored_hash, status, response_json, claimed_at = row
            if stored_hash != input_hash:
                return Claim("conflict")
            if status == "done":
                return Claim("done", response_json)
            if now - claimed_at > STALE_CLAIM_S:  # previous worker died mid-flight
                conn.execute("UPDATE triage_results SET claimed_at = ? WHERE ticket_id = ?", (now, ticket_id))
                return Claim("new")
            return Claim("in_progress")

    def release(self, ticket_id: str) -> None:
        with self._tx() as conn:
            conn.execute("DELETE FROM triage_results WHERE ticket_id = ? AND status = 'processing'", (ticket_id,))

    def finalize(self, ticket_id: str, refunds: RefundReservation, build_response: ResponseBuilder) -> str:
        """Atomically reserve refunds and store the response.

        ``build_response`` receives ``{payment_id: other_ticket_id}`` for any
        payment already in the ledger, and returns ``(response_json,
        reserve)``; ledger rows are inserted only when ``reserve`` is true.
        """
        now = time.time()
        with self._tx() as conn:
            already: dict[str, str] = {}
            for payment_id, _ in refunds:
                row = conn.execute("SELECT ticket_id FROM refund_ledger WHERE payment_id = ?", (payment_id,)).fetchone()
                if row:
                    already[payment_id] = row[0]
            response_json, reserve = build_response(already)
            if reserve:
                conn.executemany(
                    "INSERT INTO refund_ledger (payment_id, ticket_id, amount_inr, reserved_at) VALUES (?, ?, ?, ?)",
                    [(pid, ticket_id, amount, now) for pid, amount in refunds],
                )
            conn.execute(
                "UPDATE triage_results SET status = 'done', response_json = ?, completed_at = ? WHERE ticket_id = ?",
                (response_json, now, ticket_id),
            )
            return response_json

    def ledger(self) -> list[tuple[str, str, int]]:
        with self._conn() as conn:
            return conn.execute("SELECT payment_id, ticket_id, amount_inr FROM refund_ledger ORDER BY payment_id").fetchall()
