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

The meter is a callback on the two model objects in ``models``, so it sees
every call they make: the agents', and also the site-rating and logic-check
calls that run outside any agent. Each run has its own meter, keyed by the
run's id from the LangGraph config, so a manual run started during the Monday
run does not reset the Monday run's count.
"""

from __future__ import annotations

import logging
import threading
from collections import OrderedDict
from dataclasses import dataclass, field

from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ModelResponse
from langchain.agents.structured_output import ProviderStrategy, ToolStrategy
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.errors import GraphBubbleUp

from throughline.config import TASK_MODEL_CALLS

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
    blocked: str = ""
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def add(self, cost: float) -> None:
        with self.lock:
            self.cost_usd += cost
            self.calls += 1

    def cap(self, task: str) -> None:
        with self.lock:
            self.capped.append(task)

    def block(self, reason: str) -> None:
        with self.lock:
            self.blocked = self.blocked or reason


# One meter per run, keyed by the run's id. Kept to the most recent few, since
# a run's meter is only read when that run ends.
_meters: OrderedDict[str, RunMeter] = OrderedDict()
_meters_lock = threading.Lock()
_KEEP = 20
# Calls made outside any LangGraph run (scripts, tests) share this meter.
NO_RUN = "no-run"


def _run_key() -> str:
    """The current run's id, from the LangGraph config, or ``NO_RUN``.

    Subagents, and the site-rating and logic-check threads (which copy the
    context they start in), see the same config as the editor that started
    them, so every call in one run lands in one meter.
    """
    try:
        from langgraph.config import get_config

        config = get_config()
    except Exception:  # noqa: BLE001 - outside a run there is no config
        return NO_RUN
    configurable = config.get("configurable") or {}
    metadata = config.get("metadata") or {}
    key = (
        configurable.get("run_id")
        or metadata.get("run_id")
        or configurable.get("thread_id")
        or metadata.get("thread_id")
    )
    return str(key) if key else NO_RUN


def meter() -> RunMeter:
    """The current run's meter."""
    key = _run_key()
    with _meters_lock:
        found = _meters.get(key)
        if found is None:
            found = _meters[key] = RunMeter()
            while len(_meters) > _KEEP:
                _meters.popitem(last=False)
        return found


def reset() -> None:
    """Start the current run's meter at zero. Called by the editor when a run starts."""
    key = _run_key()
    with _meters_lock:
        _meters[key] = RunMeter()
        _meters.move_to_end(key)
        while len(_meters) > _KEEP:
            _meters.popitem(last=False)


class UsageMeter(BaseCallbackHandler):
    """Adds each call's cost to the current run's meter. Attached to a model object.

    ``run_inline`` makes LangChain call it in the caller's own context, async
    runs included, so ``_run_key`` sees the run's config.
    """

    run_inline = True

    def __init__(self, model_name: str):
        super().__init__()
        self.model_name = model_name

    def on_llm_end(self, response, **kwargs) -> None:
        try:
            for generations in response.generations:
                for generation in generations:
                    message = getattr(generation, "message", None)
                    if isinstance(message, AIMessage):
                        meter().add(call_cost(self.model_name, message.usage_metadata))
        except Exception as exc:  # noqa: BLE001 - metering must not cost the run
            logger.warning("could not meter a model call: %s", exc)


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


def _history(request) -> list:
    """The task's whole history.

    Counted from state, not from ``request.messages``: once a long task's
    context fills, deepagents' summarization (outside this middleware) replaces
    the request's messages with a summary and the latest turns, which would
    restart the count. State keeps every message.
    """
    state = getattr(request, "state", None) or {}
    return state.get("messages") or request.messages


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
        calls = calls_so_far(_history(request))
        if calls < self.limit:
            return request
        if calls == self.limit:
            meter().cap(self.task)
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

    def _gave_up(self, exc: Exception) -> ModelResponse:
        """End the task with a plain message when its closing call fails.

        Raising would fail the task, and the editor's failure guard would then
        run it again from the start, up to another full budget of calls. A
        message with no tool calls ends the task instead; the editor reads it
        as a delegation that returned no result.
        """
        print(
            f"[budget] {self.task} closing call failed: {type(exc).__name__}",
            flush=True,
        )
        return ModelResponse(
            result=[
                AIMessage(
                    content=(
                        f"This {self.task} task used its budget of model calls and "
                        f"its final answer failed ({type(exc).__name__}). It returned "
                        "no result. Do not run it again."
                    )
                )
            ]
        )

    def wrap_model_call(self, request, handler):
        closing = self._closing(request)
        if closing is request:
            return handler(request)
        try:
            return handler(closing)
        except GraphBubbleUp:
            raise
        except Exception as exc:  # noqa: BLE001 - see _gave_up
            return self._gave_up(exc)

    async def awrap_model_call(self, request, handler):
        closing = self._closing(request)
        if closing is request:
            return await handler(request)
        try:
            return await handler(closing)
        except GraphBubbleUp:
            raise
        except Exception as exc:  # noqa: BLE001 - see _gave_up
            return self._gave_up(exc)


_BUDGET_SPENT = "You have used this task's budget of model calls, so you cannot call any more tools."

RESEARCHER_CLOSING = f"{_BUDGET_SPENT} Stop searching and return your result now from what you have already found."
VERIFIER_CLOSING = (
    f"{_BUDGET_SPENT} Stop checking and return your result now from what you have already found. "
    "Grade every claim you have not finished checking as SINGLE_SOURCE, with the note "
    '"not checked: the checking budget ran out". Do not grade a claim UNSUPPORTED '
    "unless you found that its source says something different."
)
REVIEWER_CLOSING = f"{_BUDGET_SPENT} Stop checking and give your verdict now from what you have already read."


# --- the hard cap: LLM Gateway policies --------------------------------------
#
# The limits above are counted inside the agent. The hard limit is a spend
# policy on the deployment's own Gateway key, enforced by the LLM Gateway before
# a call reaches the provider. A blocked call answers 402 (spend) or 429 (rate),
# with "request blocked by gateway policies: <policy>" in the body. Left alone,
# that error would end the editor before its end-of-run step, so the week would
# fail with no Slack alert. The middleware below turns it into a plain answer,
# which ends the agent; the end-of-run step then alerts with the policy's name.

_GATEWAY_BLOCK = "request blocked by gateway policies"


def gateway_block(exc: BaseException) -> str | None:
    """The Gateway's reason when ``exc`` is a policy block, else None."""
    status = getattr(exc, "status_code", None)
    text = str(exc)
    if status not in (402, 429) or _GATEWAY_BLOCK not in text:
        return None
    found = text[text.index(_GATEWAY_BLOCK) :]
    return found.split('"', 1)[0].split("'", 1)[0].strip()[:200]


class GatewayBlockMiddleware(AgentMiddleware):
    """Ends an agent with a plain message when the LLM Gateway blocks its call.

    Records the block on the run's meter, so the run's scores and its Slack alert
    name the policy. Any other error is raised as before.
    """

    @property
    def name(self) -> str:
        return "GatewayBlock"

    def _stopped(self, reason: str) -> ModelResponse:
        meter().block(reason)
        print(f"[budget] LLM Gateway blocked a model call: {reason}", flush=True)
        return ModelResponse(
            result=[
                AIMessage(
                    content=(
                        f"Stopped: the LLM Gateway blocked model calls ({reason}). "
                        "Every further call will be blocked too. Do not delegate or "
                        "call any tool; end the run now."
                    )
                )
            ]
        )

    def wrap_model_call(self, request, handler):
        try:
            return handler(request)
        except GraphBubbleUp:
            raise
        except Exception as exc:
            reason = gateway_block(exc)
            if reason is None:
                raise
            return self._stopped(reason)

    async def awrap_model_call(self, request, handler):
        try:
            return await handler(request)
        except GraphBubbleUp:
            raise
        except Exception as exc:
            reason = gateway_block(exc)
            if reason is None:
                raise
            return self._stopped(reason)


gateway_block_middleware = GatewayBlockMiddleware()
