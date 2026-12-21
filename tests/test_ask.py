"""Asks from Slack: a signed mention in the channel starts one short research run."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from datetime import date

import pytest
from langchain_core.messages import AIMessage
from langgraph.store.memory import InMemoryStore
from starlette.testclient import TestClient

from throughline import ask, control

SECRET = "test-signing-secret"
CHANNEL = "C0TEST"


def _sign(body: bytes, ts: str, secret: str = SECRET) -> str:
    return "v0=" + hmac.new(secret.encode(), b"v0:" + ts.encode() + b":" + body, hashlib.sha256).hexdigest()


def _mention(text="<@U0BOT> what is the latest on the EU AI Act?", **event) -> dict:
    return {
        "type": "event_callback",
        "event_id": "Ev1",
        "event": {"type": "app_mention", "channel": CHANNEL, "ts": "111.1", "text": text, **event},
    }


# --- the signature ----------------------------------------------------------------


def test_a_signature_must_match_and_be_recent() -> None:
    body, now = b'{"a":1}', time.time()
    ts = str(int(now))
    assert ask.signature_ok(SECRET, ts, body, _sign(body, ts), now)
    assert not ask.signature_ok(SECRET, ts, body, _sign(body, ts, "other"), now)
    assert not ask.signature_ok(SECRET, ts, b'{"a":2}', _sign(body, ts), now)
    old = str(int(now) - 301)
    assert not ask.signature_ok(SECRET, old, body, _sign(body, old), now)
    assert not ask.signature_ok("", ts, body, _sign(body, ts, ""), now)
    assert not ask.signature_ok(SECRET, None, body, _sign(body, ts), now)
    assert not ask.signature_ok(SECRET, "soon", body, _sign(body, "soon"), now)


# --- which events count -----------------------------------------------------------


def test_a_mention_in_the_channel_becomes_an_ask() -> None:
    assert ask.ask_from_event(_mention(), CHANNEL) == {
        "question": "what is the latest on the EU AI Act?",
        "channel": CHANNEL,
        "thread_ts": "111.1",
        "event_id": "Ev1",
    }
    # A mention inside a thread is answered in that thread.
    assert ask.ask_from_event(_mention(thread_ts="100.0"), CHANNEL)["thread_ts"] == "100.0"


def test_other_events_are_ignored() -> None:
    assert ask.ask_from_event(_mention(channel="C0OTHER"), CHANNEL) is None
    assert ask.ask_from_event(_mention(bot_id="B1"), CHANNEL) is None
    assert ask.ask_from_event(_mention(subtype="message_changed"), CHANNEL) is None
    assert ask.ask_from_event({**_mention(), "type": "url_verification"}, CHANNEL) is None
    assert ask.ask_from_event(_mention(), "") is None
    message = _mention()
    message["event"]["type"] = "message"
    assert ask.ask_from_event(message, CHANNEL) is None


def test_the_question_loses_mentions_and_is_capped() -> None:
    assert ask.question_text("<@U1>  hi\n<@U2> there") == "hi there"
    assert len(ask.question_text("x" * 2000)) == ask.MAX_QUESTION_CHARS


# --- the route --------------------------------------------------------------------


@pytest.fixture
def route(monkeypatch):
    monkeypatch.setenv("SLACK_SIGNING_SECRET", SECRET)
    monkeypatch.setenv("SLACK_CHANNEL_ID", CHANNEL)
    started: list[dict] = []

    async def fake_start(a):
        started.append(a)

    monkeypatch.setattr(ask, "_start_run", fake_start)
    return TestClient(ask.app), started


def _post(client, payload: dict, *, secret=SECRET, retry=False, age=0):
    body = json.dumps(payload).encode()
    ts = str(int(time.time()) - age)
    headers = {"x-slack-request-timestamp": ts, "x-slack-signature": _sign(body, ts, secret)}
    if retry:
        headers["x-slack-retry-num"] = "1"
    return client.post("/slack/events", content=body, headers=headers)


def test_the_route_answers_slacks_url_check(route) -> None:
    client, started = route
    reply = _post(client, {"type": "url_verification", "challenge": "abc"})
    assert reply.status_code == 200 and reply.json() == {"challenge": "abc"}
    assert started == []


def test_the_route_starts_one_run_per_signed_mention(route) -> None:
    client, started = route
    assert _post(client, _mention()).status_code == 200
    assert [s["question"] for s in started] == ["what is the latest on the EU AI Act?"]
    assert _post(client, _mention(), retry=True).status_code == 200  # Slack's retry: dropped
    assert len(started) == 1


def test_the_route_refuses_unsigned_or_stale_requests(route) -> None:
    client, started = route
    assert _post(client, _mention(), secret="wrong").status_code == 401
    assert _post(client, _mention(), age=600).status_code == 401
    assert client.post("/slack/events", content=b"{}").status_code == 401
    assert started == []


def test_without_a_signing_secret_nothing_gets_in(route, monkeypatch) -> None:
    client, started = route
    monkeypatch.delenv("SLACK_SIGNING_SECRET")
    assert _post(client, _mention()).status_code == 401
    assert started == []


# --- the run ----------------------------------------------------------------------


class _FakeAgent:
    def __init__(self, text="The Act was delayed to 2027 [1].\n[1] A story https://news.example/1"):
        self.text = text
        self.calls: list = []

    async def ainvoke(self, payload):
        self.calls.append(payload)
        return {"messages": [AIMessage(content=self.text)]}


@pytest.fixture
def run(monkeypatch):
    replies: list[str] = []
    monkeypatch.setattr(ask, "_reply", lambda channel, ts, text: replies.append(text) or True)
    agent = _FakeAgent()
    seen: dict = {}

    def fake_agent(memory, today):
        seen["memory"] = memory
        return agent

    monkeypatch.setattr(ask, "_agent", fake_agent)
    store = InMemoryStore()
    graph = ask.graph.builder.compile(store=store)

    def go(**state):
        state = {"question": "EU AI Act?", "channel": CHANNEL, "thread_ts": "1.1", "event_id": "Ev1", **state}
        return asyncio.run(graph.ainvoke(state))["ask"]

    return go, replies, agent, store, seen


def test_an_ask_is_acknowledged_then_answered_in_the_thread(run) -> None:
    go, replies, agent, store, _ = run
    assert go() == "answered"
    assert replies[0].startswith("Looking into it")
    assert "delayed to 2027 [1]" in replies[1]
    assert agent.calls[0]["messages"][0]["content"] == "EU AI Act?"


def test_the_same_event_runs_once(run) -> None:
    go, replies, agent, *_ = run
    assert go() == "answered"
    assert go() == "duplicate"
    assert len(agent.calls) == 1


def test_a_day_allows_a_few_asks(run) -> None:
    go, replies, agent, *_ = run
    for n in range(ask.MAX_ASKS_PER_DAY):
        assert go(event_id=f"Ev{n}") == "answered"
    assert go(event_id="Ev-extra") == "limit"
    assert "limit" in replies[-1]
    assert len(agent.calls) == ask.MAX_ASKS_PER_DAY


def test_paused_means_no_research(run) -> None:
    go, replies, agent, store, _ = run
    store.put(control.NAMESPACE, control.KEY, control.flag(True, "test"))
    assert go() == "paused"
    assert agent.calls == [] and "paused" in replies[0]


def test_an_empty_question_gets_help_not_a_run(run) -> None:
    go, replies, agent, *_ = run
    assert go(question="  ") == "empty"
    assert agent.calls == []


def test_a_failed_run_still_replies(run, monkeypatch) -> None:
    go, replies, agent, *_ = run

    async def boom(payload):
        raise RuntimeError("model down")

    agent.ainvoke = boom
    assert go() == "no answer"
    assert replies[-1] == "I could not put an answer together this time."


def test_the_agent_sees_the_ledgers_storylines_and_latest_weeks(run) -> None:
    go, _, _, store, seen = run
    ledger = (
        "# Throughline Coverage Ledger\n\n## Storylines before 2026-11-01\nIntro.\n"
        "- EU AI Act [OPEN] — weeks 2026-09-01 to 2026-10-20. Delay proposed.\n\n"
        "## Week of 2026-12-07\n- Old [NEW] — old.\n\n## Week of 2026-12-14\n- Mid [NEW] — mid.\n\n"
        "## Week of 2026-12-21\n- New [NEW] — new.\n"
    )
    store.put(("throughline", "memories"), "/coverage.md", {"content": ledger})
    go()
    assert "EU AI Act [OPEN]" in seen["memory"]
    assert "Week of 2026-12-21" in seen["memory"] and "Week of 2026-12-14" in seen["memory"]
    assert "Old [NEW]" not in seen["memory"]


def test_the_answer_is_the_last_message_text() -> None:
    assert ask.answer_text({"messages": [AIMessage(content=[{"type": "text", "text": "Hi [1]"}])]}) == "Hi [1]"
    assert ask.answer_text({}) == ""


def test_the_agent_builds(monkeypatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    assert ask._agent("(no earlier coverage)", date(2026, 12, 22)) is not None
