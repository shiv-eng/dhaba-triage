"""Structured JSON logs that cannot carry ticket text.

Two layers:
1. Allow-list. ``log_event`` only emits keys in ``SAFE_FIELDS``; anything else
   is dropped and its name recorded under ``dropped_fields``. Ticket subject,
   body, reply text and raw model output are simply not loggable.
2. Redaction. Every string value that does pass, and the formatted message,
   is scrubbed for GSTINs, emails, phone numbers, card/account numbers and UPI
   handles as defence in depth (e.g. an exception message quoting input).
"""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import UTC, datetime
from typing import Any

SAFE_FIELDS = frozenset({
    "event", "ticket_id", "request_id", "category", "severity", "language", "refund_decision",
    "refund_rule", "refund_amount_inr", "needs_human", "human_reasons", "confidence", "source",
    "attempt", "attempts", "error_type", "error_count", "flags", "latency_ms", "mode", "status",
    "idempotent_replay", "provider", "output_chars", "path", "method", "status_code", "trace",
})

_REDACTIONS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b\d{2}[A-Z]{5}\d{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b", re.I), "[GSTIN]"),
    (re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b"), "[PAN]"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "[EMAIL]"),
    (re.compile(r"\b[\w.-]{2,}@[a-z]{2,}\b", re.I), "[UPI]"),
    # Phone before the generic number rule, which would otherwise eat "+91 98765 43210".
    (re.compile(r"(?<![\d+])(?:\+?91[ -]?)?[6-9]\d{4}[ -]?\d{5}(?!\d)"), "[PHONE]"),
    (re.compile(r"\b(?:\d[ -]?){12,19}\b"), "[NUMBER]"),
]


def redact(text: str) -> str:
    for pattern, token in _REDACTIONS:
        text = pattern.sub(token, text)
    return text


def _scrub(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, list | tuple):
        return [_scrub(v) for v in value]
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    return value


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": redact(record.getMessage()),
        }
        payload.update(getattr(record, "fields", {}))
        if record.exc_info:
            # Type only: exception messages can quote input.
            payload["exc_type"] = record.exc_info[0].__name__ if record.exc_info[0] else None
        return json.dumps(payload, ensure_ascii=False, default=str)


def configure(level: int = logging.INFO) -> None:
    root = logging.getLogger("dhaba_triage")
    if any(isinstance(h.formatter, JsonFormatter) for h in root.handlers):
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
    root.setLevel(level)
    root.propagate = True


def log_event(logger: logging.Logger, event: str, level: int = logging.INFO, **fields: Any) -> None:
    safe = {k: _scrub(v) for k, v in fields.items() if k in SAFE_FIELDS}
    dropped = sorted(set(fields) - SAFE_FIELDS)
    if dropped:
        safe["dropped_fields"] = dropped
    logger.log(level, event, extra={"fields": {"event": event, **safe}})
