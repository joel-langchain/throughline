"""Bound what one run can spend.

Measured on twelve past runs, a normal run costs $3 to $9.30 and takes 11 to 30
minutes. Most of that cost is not normal work. Every run since 20 Oct had one to
three subagent tasks stuck in a tool loop: a citation-verifier that greps the
archive 200 to 800 times for one topic, or a final-pass reviewer that does the
same to the finished report. On 14 Dec one verifier made 231 model calls and
cost $2.28 of the run's $3.24, while the run's other twelve tasks made 2 to 8
calls each.

Replayed on the nine runs since 20 Oct, a budget of 100 calls per task would
have capped 12 tasks, which made 105 to 694 calls, and cut the mean run cost
from $6.82 to $3.13. Every other task made at most 97 calls, most under 40.

Two controls:

* **A call budget per task.** Each subagent gets ``TASK_MODEL_CALLS`` model calls
  with tools. On the next call the tools are switched off (``tool_choice`` none,
  so the tool definitions and the prompt cache stay as they were) and the
  subagent is told to return its result from what it has already found. That
  call ends the task with its normal structured result. A normal task never
  reaches the budget, so it changes nothing for one.
* **A cost meter per run, with an alert.** Every model call's token usage is
  priced as it happens. When the run goes over ``RUN_USD`` the end-of-run Slack
  alert says so. Going over budget does not hold the report back: the report
  is fine, the spend is what needs a look.

The meter is process-wide, like the search-outage flag in ``tools``: the editor
resets it when a run starts, and every agent in the run adds to it.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.structured_output import ProviderStrategy, ToolStrategy
from langchain_core.messages import AIMessage, HumanMessage

from throughline.config import RUN_USD, TASK_MODEL_CALLS

logger = logging.getLogger("throughline.budget")

# US dollars per million tokens: (input, output). Cache reads cost a tenth of the
# input price and cache writes 1.25 times it.
PRICES: dict[str, tuple[float, float]] = {
    "claude-haiku-4-5": (1.0, 5.0),
    "claude-sonnet-4-6": (3.0, 15.0),
}
# An unknown model is priced as the dearest one, so the meter errs high.
_FALLBACK = max(PRICES.values())
CACHE_READ = 0.1
CACHE_WRITE = 1.25


def _price(model_name: str) -> tuple[float, float]:
    for name, price in PRICES.items():
        if model_name.startswith(name):
            return price
    return _FALLBACK


def call_cost(model_name: str, usage: dict | None) -> float:
    """The dollar cost of one model call from its ``usage_metadata``.

    Anthropic's ``input_tokens`` in LangChain already includes the cached
    tokens, so they are taken out and priced at their own rates.
    """
    if not usage:
        return 0.0
    price_in, price_out = _price(model_name)
    details = usage.get("input_token_details") or {}
    read = details.get("cache_read") or 0
    write = (details.get("cache_creation") or 0) + sum(
        details.get(k) or 0
        for k in ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")
    )
    fresh = max((usage.get("input_tokens") or 0) - read - write, 0)
    dollars = (
        fresh * price_in
        + read * price_in * CACHE_READ
        + write * price_in * CACHE_WRITE
        + (usage.get("output_tokens") or 0) * price_out
    )
    return dollars / 1_000_000


@dataclass
class RunMeter:
    """What the current run has spent, and which tasks hit their budget."""

    cost_usd: float = 0.0
    calls: int = 0
    capped: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, cost: float) -> None:
        with self.lock:
            self.cost_usd += cost
            self.calls += 1

    def cap(self, task: str) -> None:
        with self.lock:
            self.capped.append(task)

    @property
    def over_budget(self) -> bool:
        return self.cost_usd > RUN_USD


_meter = RunMeter()


def meter() -> RunMeter:
    return _meter


def reset() -> None:
    """Start a new run's meter. Called by the editor when a run starts."""
    global _meter
    _meter = RunMeter()


def _model_name(model: object) -> str:
    return str(getattr(model, "model", None) or getattr(model, "model_name", "") or "")


def _record(request, response) -> None:
    name = _model_name(request.model)
    for message in getattr(response, "result", None) or []:
        if isinstance(message, AIMessage):
            _meter.add(call_cost(name, message.usage_metadata))


class UsageMeterMiddleware(AgentMiddleware):
    """Adds every model call's cost to the run's meter. Never changes the call."""

    def wrap_model_call(self, request, handler):
        response = handler(request)
        try:
            _record(request, response)
        except Exception as exc:  # noqa: BLE001 - metering must not cost the run
            logger.warning("could not meter a model call: %s", exc)
        return response

    async def awrap_model_call(self, request, handler):
        response = await handler(request)
        try:
            _record(request, response)
        except Exception as exc:  # noqa: BLE001 - metering must not cost the run
            logger.warning("could not meter a model call: %s", exc)
        return response


def _answers_as_json(request) -> bool:
    """Whether the structured result comes back as JSON text, not as a tool call.

    Claude models do (``ProviderStrategy``). With ``ToolStrategy`` the result is
    itself a tool call that LangChain forces with its own ``tool_choice``, so
    the closing call must remove the agent's tools instead.
    """
    fmt = request.response_format
    if fmt is None or isinstance(fmt, ProviderStrategy):
        return True
    if isinstance(fmt, ToolStrategy):
        return False
    profile = getattr(request.model, "profile", None) or {}
    return bool(profile.get("structured_output"))


def calls_so_far(messages: list) -> int:
    """How many model calls this task has made: one AI message per call."""
    return sum(1 for m in messages if isinstance(m, AIMessage))


class TaskBudgetMiddleware(AgentMiddleware):
    """Ends a subagent's tool loop after ``limit`` model calls.

    The call after the budget runs with ``tool_choice`` none and a closing
    instruction added as the last user turn, so the model answers with its
    structured result instead of calling another tool. The tools stay defined
    because the history holds tool calls, which Anthropic refuses without them,
    and keeping the request's front unchanged keeps the prompt cache warm.
    """

    def __init__(self, task: str, instruction: str, limit: int | None = None):
        super().__init__()
        self.task = task
        self.instruction = instruction
        self.limit = TASK_MODEL_CALLS if limit is None else limit

    @property
    def name(self) -> str:
        return f"TaskBudget[{self.task}]"

    def _closing(self, request):
        if calls_so_far(request.messages) < self.limit:
            return request
        if calls_so_far(request.messages) == self.limit:
            _meter.cap(self.task)
            print(
                f"[budget] {self.task} reached {self.limit} model calls; answering now",
                flush=True,
            )
        messages = [*request.messages, HumanMessage(content=self.instruction)]
        if _answers_as_json(request):
            return request.override(
                messages=messages,
                model_settings={
                    **request.model_settings,
                    "tool_choice": {"type": "none"},
                },
            )
        return request.override(messages=messages, tools=[])

    def wrap_model_call(self, request, handler):
        return handler(self._closing(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._closing(request))


_BUDGET_SPENT = "You have used this task's budget of model calls, so you cannot call any more tools."

RESEARCHER_CLOSING = f"{_BUDGET_SPENT} Stop searching and return your result now from what you have already found."
VERIFIER_CLOSING = (
    f"{_BUDGET_SPENT} Stop checking and return your result now from what you have already found. "
    "Grade every claim you have not finished checking as SINGLE_SOURCE, with the note "
    '"not checked: the checking budget ran out". Do not grade a claim UNSUPPORTED '
    "unless you found that its source says something different."
)
REVIEWER_CLOSING = f"{_BUDGET_SPENT} Stop checking and give your verdict now from what you have already read."
