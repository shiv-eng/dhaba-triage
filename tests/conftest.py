from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from dhaba_triage.app import create_app
from dhaba_triage.config import PROJECT_ROOT, Settings
from dhaba_triage.models import Ticket
from dhaba_triage.service import TriageService
from dhaba_triage.store import Store

TICKETS_PATH = PROJECT_ROOT / "data" / "dhaba_tickets.json"


def load_raw_tickets() -> list[dict]:
    return json.loads(TICKETS_PATH.read_text(encoding="utf-8"))["tickets"]


@pytest.fixture
def raw_tickets() -> dict[str, dict]:
    return {t["id"]: t for t in load_raw_tickets()}


@pytest.fixture
def tickets(raw_tickets) -> dict[str, Ticket]:
    return {tid: Ticket.model_validate(t) for tid, t in raw_tickets.items()}


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return replace(Settings(), llm_mode="fixture", db_path=tmp_path / "test.sqlite3")


@pytest.fixture
def store(settings) -> Store:
    return Store(settings.db_path)


class ScriptedProvider:
    """Returns the given raw strings in order, one per attempt."""

    name = "scripted"

    def __init__(self, *responses: str):
        self.responses = list(responses)
        self.calls = 0

    async def complete(self, messages, ticket_id, attempt):
        self.calls += 1
        return self.responses[attempt - 1]


def model_json(**overrides) -> str:
    base = {
        "category": "other", "severity": "low", "language": "en", "customer_wants_refund": False,
        "summary": "s", "reply_draft": "Thanks for writing in.", "confidence": 0.9, "ambiguity_note": None,
    }
    base.update(overrides)
    return json.dumps(base)


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as c:
        yield c


def client_with(settings: Settings, provider) -> TestClient:
    service = TriageService(settings, provider=provider, store=Store(settings.db_path))
    return TestClient(create_app(settings, service=service))
