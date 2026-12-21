"""The hard cap: an LLM Gateway policy block ends the run with an alert, not a crash."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from anthropic import APIStatusError, RateLimitError
from langchain_core.messages import AIMessage

from throughline import budget, monitoring


def _error(status: int, message: str) -> APIStatusError:
    body = {"type": "error", "error": {"message": message}}
    response = httpx.Response(status, json=body, request=httpx.Request("POST", "https://gateway.example/v1/messages"))
    cls = RateLimitError if status == 429 else APIStatusError
    return cls(f"Error code: {status} - {body}", response=response, body=body)


BLOCKED = "request blocked by gateway policies: throughline-spend-cap"


def test_a_policy_block_is_recognised_with_its_policy_name() -> None:
    assert budget.gateway_block(_error(402, BLOCKED)) == BLOCKED
    assert budget.gateway_block(_error(429, BLOCKED)) == BLOCKED


def test_other_errors_are_not_blocks() -> None:
    assert budget.gateway_block(_error(429, "rate limited by provider")) is None
    assert budget.gateway_block(_error(500, BLOCKED)) is None
    assert budget.gateway_block(ValueError(BLOCKED)) is None


@pytest.fixture(autouse=True)
def _fresh_meter():
    budget.reset()
    yield
    budget.reset()


def _blocked_handler(request):
    raise _error(402, BLOCKED)


def test_a_blocked_call_ends_the_agent_and_is_recorded() -> None:
    response = budget.gateway_block_middleware.wrap_model_call(object(), _blocked_handler)
    message = response.result[0]
    assert isinstance(message, AIMessage) and not message.tool_calls
    assert "throughline-spend-cap" in message.content
    assert budget.meter().blocked == BLOCKED


def test_the_async_path_does_the_same() -> None:
    async def handler(request):
        raise _error(402, BLOCKED)

    response = asyncio.run(budget.gateway_block_middleware.awrap_model_call(object(), handler))
    assert "throughline-spend-cap" in response.result[0].content


def test_any_other_error_is_raised_as_before() -> None:
    def handler(request):
        raise _error(500, "server error")

    with pytest.raises(APIStatusError):
        budget.gateway_block_middleware.wrap_model_call(object(), handler)
    assert budget.meter().blocked == ""


def test_a_blocked_run_scores_and_alerts_with_the_policy() -> None:
    meter = budget.RunMeter()
    meter.block(BLOCKED)
    signals = monitoring.spend_signals(meter)
    open_ = next(s for s in signals if s["key"] == "gateway_open")
    assert open_["score"] == 0.0 and "throughline-spend-cap" in open_["comment"]
    signals.append({"key": "report_produced", "score": 0.0, "comment": "no report was produced"})
    text = monitoring.alert_text(signals)
    assert "No report this week." in text and "throughline-spend-cap" in text


def test_an_unblocked_run_does_not_alert_on_the_gateway() -> None:
    signals = monitoring.spend_signals(budget.RunMeter())
    assert next(s for s in signals if s["key"] == "gateway_open")["score"] == 1.0
    assert monitoring.alert_text(signals) is None
