"""The kill switch: a paused run stops before any work and publishes nothing."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

from langchain.agents import create_agent
from langchain.agents.middleware import after_agent
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.store.memory import InMemoryStore

from throughline import agent, control


def _store(value=None) -> InMemoryStore:
    store = InMemoryStore()
    if value is not None:
        store.put(control.NAMESPACE, control.KEY, value)
    return store


class _Runtime:
    def __init__(self, store):
        self.store = store


class _BrokenStore:
    def get(self, *_a, **_k):
        raise RuntimeError("store unavailable")

    async def aget(self, *_a, **_k):
        raise RuntimeError("store unavailable")


# --- reading the flag --------------------------------------------------------


def test_only_an_explicit_true_pauses() -> None:
    assert control.paused_value({"paused": True})
    for value in (None, {}, {"paused": False}, {"paused": "yes"}, "paused", True):
        assert not control.paused_value(value)


def test_no_store_or_no_flag_means_the_run_goes_ahead() -> None:
    assert not control.is_paused(None)
    assert not control.is_paused(_store())
    assert not control.is_paused(_store(control.flag(False)))


def test_the_flag_pauses_the_run() -> None:
    assert control.is_paused(_store(control.flag(True, "away")))
    assert asyncio.run(control.ais_paused(_store(control.flag(True))))


def test_a_store_fault_lets_the_run_go_ahead() -> None:
    assert not control.is_paused(_BrokenStore())
    assert not asyncio.run(control.ais_paused(_BrokenStore()))


def test_the_flag_records_when_and_why() -> None:
    value = control.flag(True, "away over Christmas")
    assert value["paused"] is True
    assert value["reason"] == "away over Christmas"
    assert value["since"]
    assert "reason" not in control.flag(False)


# --- the middleware -----------------------------------------------------------


def test_the_middleware_ends_a_paused_run_and_marks_it() -> None:
    mw = control.KillSwitchMiddleware()
    update = mw.before_agent({"messages": []}, _Runtime(_store(control.flag(True))))
    assert update["jump_to"] == "end"
    assert control.was_paused(update)
    assert mw.before_agent({"messages": []}, _Runtime(_store())) is None
    update = asyncio.run(mw.abefore_agent({"messages": []}, _Runtime(_store(control.flag(True)))))
    assert update["jump_to"] == "end"


def test_a_normal_run_is_not_read_as_paused() -> None:
    assert not control.was_paused({"messages": []})
    assert not control.was_paused({"messages": [AIMessage(content="The report is done.")]})
    assert not control.was_paused(None)


def test_the_kill_switch_runs_first() -> None:
    graph = agent.build_agent(persistent_memory=True, review=False)
    nodes = list(graph.get_graph().nodes)
    before = [n for n in nodes if n.endswith(".before_agent")]
    ours = before.index("KillSwitchMiddleware.before_agent")
    for other in ("reset_search_outage_middleware", "reset_run_meter_middleware",
                  "SiteRatingsMiddleware"):
        assert ours < before.index(f"{other}.before_agent"), before


def test_a_paused_graph_never_calls_the_model_and_still_ends_cleanly() -> None:
    calls: list[str] = []
    model = GenericFakeChatModel(messages=iter([AIMessage(content="should not run")]))
    original = model._generate

    def counting(*a, **k):
        calls.append("model")
        return original(*a, **k)

    object.__setattr__(model, "_generate", counting)
    ended: list[bool] = []

    @after_agent
    def end_step(state, runtime):
        ended.append(control.was_paused(state))
        return None

    graph = create_agent(
        model=model,
        tools=[],
        middleware=[control.KillSwitchMiddleware(), end_step],
        store=_store(control.flag(True)),
    )
    result = graph.invoke({"messages": [HumanMessage(content="Build this week's report.")]})

    assert calls == [], "a paused run must not call the model"
    assert ended == [True], "the end-of-run step still runs and sees the pause"
    assert result["messages"][-1].content == control.SLACK_LINE


# --- the end-of-run step on a paused run -------------------------------------


def test_a_paused_run_posts_one_line_and_publishes_nothing(monkeypatch) -> None:
    sent: list[str] = []
    monkeypatch.setattr(agent, "deliver_alert", lambda text: sent.append(text) or True)

    def must_not(*_a, **_k):
        raise AssertionError("a paused run must not deliver, score, or publish")

    for name in ("deliver_report", "record_run_signals", "publish_run"):
        monkeypatch.setattr(agent, name, must_not)

    state = control.stop_update()
    update = agent.renumber_citations_middleware.after_agent(state, None)

    assert update is None
    assert sent == [control.SLACK_LINE]


def test_a_paused_run_keeps_no_site_ratings(monkeypatch) -> None:
    monkeypatch.setattr(
        agent.site_ratings, "save", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError)
    )
    assert agent.site_ratings_middleware.after_agent(control.stop_update(), None) is None


# --- the script ----------------------------------------------------------------


def _script():
    path = Path(__file__).resolve().parent.parent / "scripts" / "kill_switch.py"
    spec = importlib.util.spec_from_file_location("kill_switch", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeStoreClient:
    def __init__(self):
        self.items: dict = {}

    def put_item(self, namespace, key, value):
        self.items[(tuple(namespace), key)] = value

    def get_item(self, namespace, key):
        if (tuple(namespace), key) not in self.items:
            raise RuntimeError("404 Not Found")
        return {"value": self.items[(tuple(namespace), key)]}


class _FakeClient:
    def __init__(self):
        self.store = _FakeStoreClient()


def test_the_script_turns_it_on_and_off(monkeypatch, capsys) -> None:
    script = _script()
    client = _FakeClient()
    monkeypatch.setattr(script, "_client", lambda: client)

    script.main(["status"])
    assert capsys.readouterr().out.startswith("Running")

    script.main(["on", "--reason", "away"])
    out = capsys.readouterr().out
    assert out.startswith("Paused since") and "Reason: away" in out
    stored = client.store.items[(control.NAMESPACE, control.KEY)]
    assert control.paused_value(stored)

    script.main(["off"])
    assert capsys.readouterr().out.startswith("Running")
    assert not control.paused_value(client.store.items[(control.NAMESPACE, control.KEY)])
