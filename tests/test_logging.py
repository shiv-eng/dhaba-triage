"""Logs are clean: nothing that identifies a person or company reaches a log line."""

from __future__ import annotations

import io
import logging
import re

import pytest

from dhaba_triage.logging_setup import JsonFormatter, log_event, redact
from tests.conftest import load_raw_tickets


@pytest.fixture
def log_stream():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("dhaba_triage")
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    yield stream
    logger.removeHandler(handler)


def _sensitive_fragments(ticket: dict) -> list[str]:
    """Every 4+ word run from subject/body, plus anything that looks like an identifier."""
    text = f"{ticket['subject']}\n{ticket['body']}"
    words = re.findall(r"\S+", text)
    fragments = [" ".join(words[i : i + 4]) for i in range(0, max(len(words) - 3, 0))]
    return [*fragments, "Acme", "29ABCDE1234F1Z5", "redmi"]


def test_full_run_logs_contain_no_ticket_text(client, log_stream):
    for ticket in load_raw_tickets():
        assert client.post("/triage", json=ticket).status_code == 200
        client.post("/triage", json=ticket)  # replay path logs too
    logs = log_stream.getvalue()
    assert "triage.completed" in logs
    lowered = logs.lower()
    for ticket in load_raw_tickets():
        for fragment in _sensitive_fragments(ticket):
            assert fragment.lower() not in lowered, f"{ticket['id']} leaked: {fragment!r}"


def test_invalid_ticket_error_does_not_echo_input(client, log_stream):
    resp = client.post("/triage", json={"id": "T-9", "received_at": "nope", "body": "Acme 29ABCDE1234F1Z5"})
    assert resp.status_code == 422
    assert "Acme" not in resp.text and "Acme" not in log_stream.getvalue()


def test_fields_outside_the_allow_list_are_dropped(log_stream):
    log_event(logging.getLogger("dhaba_triage.test"), "x", ticket_id="T-1", body="secret body text")
    line = log_stream.getvalue()
    assert "secret body text" not in line
    assert '"dropped_fields": ["body"]' in line


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("gstin 29ABCDE1234F1Z5 ok", "gstin [GSTIN] ok"),
        ("mail me at a.b+c@example.co.in", "mail me at [EMAIL]"),
        ("call 9876543210 or +91 98765 43210", "call [PHONE] or [PHONE]"),
        ("call 98765 43210", "call [PHONE]"),  # passed through unredacted before the fix
        ("card 4111 1111 1111 1111", "card [NUMBER]"),
        ("upi rahul.k@okaxis", "upi [UPI]"),
        ("pan ABCDE1234F", "pan [PAN]"),
    ],
)
def test_redaction(raw, expected):
    assert redact(raw) == expected
