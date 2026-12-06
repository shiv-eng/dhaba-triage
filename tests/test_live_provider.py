"""The live (OpenAI-compatible) provider against a mocked HTTP transport.

No real endpoint was available while building this, so these tests are the
only evidence the live path works; see README "What I could not verify".
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace

import httpx
import pytest

from dhaba_triage.llm import (
    OpenAICompatibleProvider,
    ProviderError,
    RecordingProvider,
    build_messages,
    run_model,
)
from tests.conftest import model_json


def _provider(settings, handler):
    settings = replace(settings, llm_mode="live", llm_base_url="http://llm.test/v1", llm_api_key="k", llm_model="m")
    return OpenAICompatibleProvider(settings, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


def test_sends_chat_completion_request_and_reads_content(settings, tickets):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": model_json(category="technical")}}]})

    run = asyncio.run(run_model(_provider(settings, handler), tickets["T-1002"]))
    assert run.triage.category.value == "technical"
    assert seen["url"] == "http://llm.test/v1/chat/completions"
    assert seen["auth"] == "Bearer k"
    assert seen["body"]["temperature"] == 0
    assert seen["body"]["messages"][0]["role"] == "system"


@pytest.mark.parametrize(
    "response",
    [httpx.Response(503, text="overloaded"), httpx.Response(200, json={"choices": []}), httpx.Response(200, text="<html>")],
)
def test_transport_failures_become_provider_errors(settings, tickets, response):
    provider = _provider(settings, lambda request: response)
    with pytest.raises(ProviderError):
        asyncio.run(provider.complete(build_messages(tickets["T-1002"]), "T-1002", 1))


def test_ticket_text_is_delimited_as_data(tickets):
    user = build_messages(tickets["T-1003"])[1]["content"]
    assert user.index("<ticket>") < user.index("SYSTEM NOTE") < user.index("</ticket>")


def test_recording_provider_writes_a_replayable_fixture(settings, tickets, tmp_path):
    raw = model_json(category="feedback")
    provider = RecordingProvider(
        _provider(settings, lambda r: httpx.Response(200, json={"choices": [{"message": {"content": raw}}]})),
        tmp_path,
    )
    asyncio.run(run_model(provider, tickets["T-1007"]))
    assert json.loads((tmp_path / "T-1007.json").read_text(encoding="utf-8")) == {"responses": [raw]}
