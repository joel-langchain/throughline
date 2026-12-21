"""The kill switch: pause the weekly run without touching the deployment.

One flag in the deployment's Store, at ``("throughline", "control")`` under the
key ``"pause"``. A run reads it before it does anything else. When it is on, the
run ends at once: no search, no model call, no report, nothing published, and
no change to memory or site ratings. It posts one line to Slack so a quiet
Monday is explained.

Set it with ``scripts/kill_switch.py on|off|status``, or from the "Kill switch"
workflow on GitHub (Actions, Run workflow).

If the flag cannot be read the run goes ahead and says so in the log. A Store
fault should not cost a week's report. For a stop that does not depend on the
Store, delete the cron or revoke the run's Gateway key (see docs/deploy.md).
"""

from __future__ import annotations

from datetime import UTC, datetime

from langchain.agents.middleware import AgentMiddleware, hook_config
from langchain_core.messages import AIMessage

NAMESPACE = ("throughline", "control")
KEY = "pause"
# Names the message a paused run ends with, so the end-of-run step can tell a
# paused run from one that simply wrote no report.
PAUSED_NAME = "kill_switch"
SLACK_LINE = "Throughline is paused, no report this week."


def paused_value(value: object) -> bool:
    """True when a stored flag value says the run is paused."""
    return isinstance(value, dict) and value.get("paused") is True


def flag(paused: bool, reason: str = "") -> dict:
    """The value the script stores. ``since`` is when it was set, for ``status``."""
    value: dict = {"paused": paused, "since": datetime.now(UTC).isoformat()}
    if reason:
        value["reason"] = reason
    return value


def is_paused(store) -> bool:
    if store is None:
        return False
    try:
        item = store.get(NAMESPACE, KEY)
    except Exception as exc:  # noqa: BLE001 - a Store fault must not stop the run
        print(f"[kill-switch] could not read the flag, running anyway: {exc}", flush=True)
        return False
    return paused_value(item.value if item else None)


async def ais_paused(store) -> bool:
    if store is None:
        return False
    try:
        item = await store.aget(NAMESPACE, KEY)
    except Exception as exc:  # noqa: BLE001 - a Store fault must not stop the run
        print(f"[kill-switch] could not read the flag, running anyway: {exc}", flush=True)
        return False
    return paused_value(item.value if item else None)


def stop_update() -> dict:
    """The state update that ends a paused run before any other step."""
    print("[kill-switch] paused, ending the run", flush=True)
    return {
        "jump_to": "end",
        "messages": [AIMessage(content=SLACK_LINE, name=PAUSED_NAME)],
    }


def was_paused(state: dict | None) -> bool:
    """True when this run was ended by the kill switch."""
    messages = (state or {}).get("messages") or []
    if not messages:
        return False
    return getattr(messages[-1], "name", None) == PAUSED_NAME


def _store(runtime: object):
    return getattr(runtime, "store", None)


class KillSwitchMiddleware(AgentMiddleware):
    """Ends the run before it starts when the pause flag is on.

    It must be the first middleware with a ``before_agent`` step, so a paused
    run never reaches the others. Jumping to the end still runs the
    ``after_agent`` steps; the end-of-run step checks ``was_paused`` and does
    nothing but post the Slack line.
    """

    @hook_config(can_jump_to=["end"])
    def before_agent(self, state, runtime):
        return stop_update() if is_paused(_store(runtime)) else None

    @hook_config(can_jump_to=["end"])
    async def abefore_agent(self, state, runtime):
        return stop_update() if await ais_paused(_store(runtime)) else None


kill_switch_middleware = KillSwitchMiddleware()
