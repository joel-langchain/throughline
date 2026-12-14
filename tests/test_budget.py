"""Cost controls: the per-task call budget and the run cost meter (budget.py)."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from langchain.agents import create_agent
from langchain.agents.middleware import before_agent
from langchain.agents.middleware.types import ModelRequest
from langchain.agents.structured_output import ToolStrategy
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.runnables.config import ContextThreadPoolExecutor
from langchain_core.tools import tool

from throughline import budget, config
from throughline.monitoring import alert_reason, alert_text, spend_signals
from throughline.schemas import FinalPassResult

USAGE = {"input_tokens": 1000, "output_tokens": 100}


@pytest.fixture(autouse=True)
def _fresh_meter():
    budget._meters.clear()
    yield
    budget._meters.clear()


@tool
def grep(pattern: str) -> str:
    """Search the archive."""
    return "one more partial match; keep looking"


class LoopingModel(BaseChatModel):
    """Calls grep forever unless tool use is switched off, then answers.

    Like a Claude model, it returns its structured result as JSON text.
    """

    answer_after: int | None = None
    fail_closing: bool = False
    tool: str = "grep"
    seen: list[dict] = []

    @property
    def _llm_type(self) -> str:
        return "looping"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=tools, **kwargs)

    def _generate(
        self, messages, stop=None, run_manager=None, **kwargs: Any
    ) -> ChatResult:
        self.seen.append({"messages": list(messages), **kwargs})
        calls = sum(isinstance(m, AIMessage) for m in messages)
        stopped = kwargs.get("tool_choice") == {"type": "none"}
        if stopped and self.fail_closing:
            raise RuntimeError("overloaded")
        if stopped or (self.answer_after is not None and calls >= self.answer_after):
            body = json.dumps({"verdict": "APPROVE", "issues": [], "note": "fine"})
            message = AIMessage(
                content=body, usage_metadata={**USAGE, "total_tokens": 1100}
            )
        else:
            message = AIMessage(
                content="",
                tool_calls=[
                    {"name": self.tool, "args": {"pattern": "x"}, "id": f"c{calls}"}
                ],
                usage_metadata={**USAGE, "total_tokens": 1100},
            )
        return ChatResult(generations=[ChatGeneration(message=message)])


def _model(**kwargs) -> LoopingModel:
    return LoopingModel(
        seen=[],
        profile={"structured_output": True},
        callbacks=[budget.UsageMeter("claude-haiku-4-5")],
        **kwargs,
    )


def _agent(model: LoopingModel, limit: int):
    return create_agent(
        model,
        tools=[grep],
        middleware=[
            budget.TaskBudgetMiddleware(
                "final-pass-reviewer", budget.REVIEWER_CLOSING, limit=limit
            ),
        ],
        response_format=FinalPassResult,
    )


def _ask() -> dict:
    return {"messages": [HumanMessage(content="review the report")]}


# --- the call budget ---------------------------------------------------------


def test_a_runaway_task_answers_after_its_budget() -> None:
    model = _model()
    out = _agent(model, limit=4).invoke(_ask())

    assert out["structured_response"].verdict == "APPROVE"
    assert len(model.seen) == 5  # four calls with tools, then the answer
    assert all(call.get("tool_choice") is None for call in model.seen[:4])
    closing = model.seen[4]
    assert closing["tool_choice"] == {"type": "none"}
    # The tools stay defined: the history holds tool calls, which Anthropic
    # refuses without them.
    assert [t.name for t in closing["tools"]] == ["grep"]
    assert closing["messages"][-1].content == budget.REVIEWER_CLOSING
    assert budget.meter().capped == ["final-pass-reviewer"]


def test_the_closing_instruction_is_not_kept_in_the_task_history() -> None:
    out = _agent(_model(), limit=2).invoke(_ask())
    assert not any(
        isinstance(m, HumanMessage) and m.content == budget.REVIEWER_CLOSING
        for m in out["messages"]
    )


def test_the_async_path_has_the_same_budget() -> None:
    model = _model()
    out = asyncio.run(_agent(model, limit=3).ainvoke(_ask()))
    assert out["structured_response"].verdict == "APPROVE"
    assert len(model.seen) == 4
    assert budget.meter().capped == ["final-pass-reviewer"]


def test_a_normal_task_never_sees_the_budget() -> None:
    model = _model(answer_after=3)
    out = _agent(model, limit=60).invoke(_ask())

    assert out["structured_response"].verdict == "APPROVE"
    assert len(model.seen) == 4
    assert all(call.get("tool_choice") is None for call in model.seen)
    assert budget.meter().capped == []


def test_a_tool_strategy_result_removes_the_tools_instead() -> None:
    # With ToolStrategy the result is a tool call LangChain forces itself, so
    # setting tool_choice too would clash.
    middleware = budget.TaskBudgetMiddleware("citation-verifier", "stop", limit=1)
    request = ModelRequest(
        model=_model(),
        messages=[HumanMessage(content="go"), AIMessage(content="", tool_calls=[])],
        tools=[grep],
        response_format=ToolStrategy(FinalPassResult),
    )
    closing = middleware._closing(request)
    assert closing.tools == []
    assert "tool_choice" not in closing.model_settings
    assert closing.messages[-1].content == "stop"


def test_calls_so_far_counts_model_turns_only() -> None:
    messages = [
        HumanMessage(content="go"),
        AIMessage(content="", tool_calls=[{"name": "grep", "args": {}, "id": "a"}]),
        ToolMessage(content="r", tool_call_id="a"),
        AIMessage(content="done"),
    ]
    assert budget.calls_so_far(messages) == 2


def test_every_subagent_has_a_budget() -> None:
    from throughline.agent import (
        citation_verifier,
        final_pass_reviewer,
        topic_researcher,
    )

    for spec in (topic_researcher, citation_verifier, final_pass_reviewer):
        budgets = [
            m for m in spec["middleware"] if isinstance(m, budget.TaskBudgetMiddleware)
        ]
        assert [b.task for b in budgets] == [spec["name"]]
        assert budgets[0].limit == config.TASK_MODEL_CALLS


def test_summarization_does_not_restart_the_count() -> None:
    # deepagents' summarization shortens request.messages once a long task's
    # context fills; state still holds every message.
    middleware = budget.TaskBudgetMiddleware("citation-verifier", "stop", limit=3)
    history = [HumanMessage(content="go")]
    for i in range(3):
        history += [
            AIMessage(
                content="", tool_calls=[{"name": "grep", "args": {}, "id": f"g{i}"}]
            ),
            ToolMessage(content="r", tool_call_id=f"g{i}"),
        ]
    request = ModelRequest(
        model=_model(),
        messages=[HumanMessage(content="summary of the task so far"), *history[-2:]],
        tools=[grep],
        response_format=FinalPassResult,
        state={"messages": history},
    )
    closing = middleware._closing(request)
    assert closing is not request
    assert closing.model_settings["tool_choice"] == {"type": "none"}
    assert budget.meter().capped == ["citation-verifier"]


def test_a_failed_closing_call_ends_the_task_without_raising() -> None:
    # Raising would make the editor's failure guard run the task again from the
    # start, up to another full budget.
    model = _model(fail_closing=True)
    out = _agent(model, limit=2).invoke(_ask())
    assert len(model.seen) == 3
    assert out.get("structured_response") is None
    assert "returned no result" in out["messages"][-1].content
    assert not out["messages"][-1].tool_calls


def test_a_failed_closing_call_ends_the_async_task_too() -> None:
    model = _model(fail_closing=True)
    out = asyncio.run(_agent(model, limit=2).ainvoke(_ask()))
    assert len(model.seen) == 3
    assert "returned no result" in out["messages"][-1].content


def test_both_models_carry_the_usage_meter() -> None:
    from throughline.models import model, strong_model

    for chat_model, name in (
        (model, "claude-haiku-4-5"),
        (strong_model, "claude-sonnet-4-6"),
    ):
        meters = [c for c in chat_model.callbacks if isinstance(c, budget.UsageMeter)]
        assert [m.model_name for m in meters] == [name]


def test_the_verifier_leaves_unchecked_claims_out_without_more_research() -> None:
    # SINGLE_SOURCE keeps a claim out of the report and sends nothing back for
    # research, so hitting the budget never adds work to the run.
    assert "SINGLE_SOURCE" in budget.VERIFIER_CLOSING


# --- the cost meter ----------------------------------------------------------


def test_call_cost_prices_cached_tokens_at_their_own_rates() -> None:
    usage = {
        "input_tokens": 10_000,  # LangChain's total, including the cache
        "output_tokens": 1_000,
        "input_token_details": {"cache_read": 6_000, "cache_creation": 2_000},
    }
    # Haiku: 2,000 fresh at $1/M, 6,000 read at $0.10/M, 2,000 written at
    # $1.25/M, and 1,000 out at $5/M.
    expected = (2_000 * 1 + 6_000 * 0.1 + 2_000 * 1.25 + 1_000 * 5) / 1_000_000
    assert budget.call_cost("claude-haiku-4-5", usage) == pytest.approx(expected)
    assert budget.call_cost("claude-sonnet-4-6", usage) == pytest.approx(expected * 3)


def test_call_cost_counts_the_specific_cache_write_keys() -> None:
    usage = {
        "input_tokens": 3_000,
        "output_tokens": 0,
        "input_token_details": {
            "cache_creation": 0,
            "ephemeral_5m_input_tokens": 3_000,
        },
    }
    assert budget.call_cost("claude-haiku-4-5", usage) == pytest.approx(
        3_000 * 1.25 / 1e6
    )


def test_an_unknown_model_is_priced_high_and_no_usage_is_free() -> None:
    assert budget.call_cost("some-new-model", USAGE) == budget.call_cost(
        "claude-sonnet-4-6", USAGE
    )
    assert budget.call_cost("claude-haiku-4-5", None) == 0.0


def test_the_meter_adds_every_call_in_the_task() -> None:
    _agent(_model(answer_after=2), limit=60).invoke(_ask())
    per_call = budget.call_cost("claude-haiku-4-5", USAGE)
    assert budget.meter().calls == 3
    assert budget.meter().cost_usd == pytest.approx(3 * per_call)


def test_calls_outside_the_agent_loop_are_metered_too() -> None:
    # The site-rating and logic-check calls run in threads that copy the run's
    # context, outside any agent. A callback on the model still sees them.
    side = _model(answer_after=0)

    @tool
    def rate(pattern: str) -> str:
        """Rate something with a side call in a worker thread."""
        with ContextThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(side.invoke, "rate this").result()
        return "rated"

    agent = create_agent(
        _model(tool="rate"),
        tools=[rate],
        middleware=[budget.TaskBudgetMiddleware("t", "stop", limit=1)],
        response_format=FinalPassResult,
    )
    config = {"configurable": {"thread_id": "run-a"}}
    agent.invoke(_ask(), config)
    # Two agent calls (one tool call, then the closing answer) and the side call.
    assert budget._meters["run-a"].calls == 3


def test_each_run_has_its_own_meter() -> None:
    @before_agent
    def start(state, runtime):
        budget.reset()

    def run(thread: str, answer_after: int) -> None:
        agent = create_agent(
            _model(answer_after=answer_after),
            tools=[grep],
            middleware=[start],
            response_format=FinalPassResult,
        )
        agent.invoke(_ask(), {"configurable": {"thread_id": thread}})

    run("monday", 3)
    run("manual", 1)  # starting another run does not reset Monday's meter
    assert budget._meters["monday"].calls == 4
    assert budget._meters["manual"].calls == 2
    assert budget.NO_RUN not in budget._meters


def test_reset_starts_a_new_run() -> None:
    budget.meter().add(1.0)
    budget.meter().cap("citation-verifier")
    budget.reset()
    assert budget.meter().cost_usd == 0.0
    assert budget.meter().capped == []


# --- the alert ---------------------------------------------------------------


def _spend(cost: float, capped: list[str] | None = None) -> budget.RunMeter:
    meter = budget.RunMeter(cost_usd=cost, calls=10)
    meter.capped.extend(capped or [])
    return meter


def test_a_run_within_budget_sends_no_alert() -> None:
    signals = spend_signals(_spend(config.RUN_USD - 1))
    assert {s["key"]: s["score"] for s in signals}["within_budget"] == 1.0
    assert alert_text(signals) is None


def test_a_run_over_budget_alerts_but_is_not_held() -> None:
    signals = spend_signals(_spend(config.RUN_USD + 5, ["citation-verifier"]))
    text = alert_text(signals)
    assert text is not None
    assert "went over its cost budget" in text
    assert "1 task(s) reached the model call budget (citation-verifier)" in text
    # alert_reason is what holds a week back from the dashboard.
    assert alert_reason(signals) is None


def test_an_over_budget_line_joins_an_existing_alert() -> None:
    failing = {"key": "delivery_ok", "score": 0.0, "comment": "report NOT delivered"}
    signals = [failing, *spend_signals(_spend(config.RUN_USD + 1))]
    text = alert_text(signals)
    assert "report NOT delivered" in text
    assert "over the" in text


def test_no_meter_means_no_spend_signals() -> None:
    assert spend_signals(None) == []
