"""Reader ratings from Slack reactions: which reactions count, and what they write."""

from __future__ import annotations

import json
import time
import types

import pytest
from langgraph.store.memory import InMemoryStore
from starlette.testclient import TestClient
from test_ask import SECRET, _sign

from throughline import ask, delivery, ratings

CHANNEL = "C0TEST"
BOT = "UBOT"
TRACE = "01a296f8-94ad-7e90-9cff-9b44a88138a7"
RECORD = {"trace_id": TRACE, "project_id": "proj-1", "kind": "weekly report", "date": "2026-12-21"}


def _reaction(reaction="+1", *, removed=False, user="UREADER", channel=CHANNEL, item_user=BOT, kind="message"):
    return {
        "type": "event_callback",
        "event_id": "Ev1",
        "event": {
            "type": "reaction_removed" if removed else "reaction_added",
            "user": user,
            "reaction": reaction,
            "item_user": item_user,
            "item": {"type": kind, "channel": channel, "ts": "1797800000.000100"},
        },
    }


# --- which reactions count ---------------------------------------------------------


def test_thumbs_up_and_down_score_one_and_zero_whatever_the_skin_tone() -> None:
    assert ratings.score("+1") == ratings.score("thumbsup") == ratings.score("+1::skin-tone-3") == 1
    assert ratings.score("-1") == ratings.score("thumbsdown::skin-tone-5") == 0
    assert ratings.score("tada") is None and ratings.score(None) is None


def test_only_thumbs_on_messages_in_the_channel_by_someone_else_count() -> None:
    got = ratings.rating_from_event(_reaction(), CHANNEL)
    assert got == {
        "ts": "1797800000.000100",
        "user": "UREADER",
        "score": 1,
        "reaction": "+1",
        "removed": False,
    }
    assert ratings.rating_from_event(_reaction("-1", removed=True), CHANNEL)["removed"] is True
    assert ratings.rating_from_event(_reaction("eyes"), CHANNEL) is None
    assert ratings.rating_from_event(_reaction(channel="COTHER"), CHANNEL) is None
    assert ratings.rating_from_event(_reaction(kind="file"), CHANNEL) is None
    assert ratings.rating_from_event(_reaction(user=BOT), CHANNEL) is None  # the bot on its own post
    assert ratings.rating_from_event(_reaction(), "") is None
    assert ratings.rating_from_event({"type": "url_verification"}, CHANNEL) is None


def test_a_reader_has_one_rating_per_run_and_their_id_is_not_kept() -> None:
    assert ratings.feedback_id(TRACE, "UREADER") == ratings.feedback_id(TRACE, "UREADER")
    assert ratings.feedback_id(TRACE, "UREADER") != ratings.feedback_id(TRACE, "UOTHER")
    assert "UREADER" not in ratings.reader("UREADER") and len(ratings.reader("UREADER")) == 12


# --- what a rating writes ----------------------------------------------------------


class FakeClient:
    def __init__(self):
        self.feedback: dict[str, dict] = {}
        self.calls: list[str] = []

    def create_feedback(self, *, feedback_id, **kwargs):
        # Like LangSmith: a second create with the same id is accepted and ignored.
        self.calls.append("create")
        self.feedback.setdefault(feedback_id, kwargs)

    def update_feedback(self, feedback_id, **kwargs):
        self.calls.append("update")
        self.feedback[feedback_id].update(kwargs)

    def read_feedback(self, feedback_id):
        if feedback_id not in self.feedback:
            raise LookupError("404")
        return types.SimpleNamespace(score=self.feedback[feedback_id]["score"])

    def delete_feedback(self, feedback_id):
        self.calls.append("delete")
        del self.feedback[feedback_id]


def _rating(reaction="+1", removed=False):
    return ratings.rating_from_event(_reaction(reaction, removed=removed), CHANNEL)


def test_a_thumbs_up_rates_the_run_with_its_project() -> None:
    client = FakeClient()
    assert ratings.apply(_rating(), RECORD, client) == "rated"
    (fb,) = client.feedback.values()
    assert fb["key"] == "reader_rating" and fb["score"] == 1
    assert fb["run_id"] == fb["trace_id"] == TRACE and fb["session_id"] == "proj-1"
    assert fb["source_info"]["source"] == "slack_reaction"


def test_switching_to_thumbs_down_changes_the_rating_instead_of_adding_one() -> None:
    client = FakeClient()
    ratings.apply(_rating("+1"), RECORD, client)
    assert ratings.apply(_rating("-1"), RECORD, client) == "changed"
    assert len(client.feedback) == 1 and next(iter(client.feedback.values()))["score"] == 0
    assert ratings.apply(_rating("-1"), RECORD, client) == "unchanged"
    assert client.calls == ["create", "update"]


def test_removing_the_reaction_removes_the_rating_unless_it_was_changed_since() -> None:
    client = FakeClient()
    ratings.apply(_rating("+1"), RECORD, client)
    ratings.apply(_rating("-1"), RECORD, client)
    assert ratings.apply(_rating("+1", removed=True), RECORD, client).startswith("kept")
    assert ratings.apply(_rating("-1", removed=True), RECORD, client) == "removed"
    assert client.feedback == {}
    assert ratings.apply(_rating("-1", removed=True), RECORD, client) == "nothing to remove"


def test_any_other_write_error_is_raised() -> None:
    class Down(FakeClient):
        def create_feedback(self, **kwargs):
            raise ConnectionError("LangSmith unreachable")

    with pytest.raises(ConnectionError):
        ratings.apply(_rating(), RECORD, Down())


# --- saving the posts --------------------------------------------------------------


def test_each_posted_message_is_saved_with_the_run(monkeypatch) -> None:
    store = InMemoryStore()
    monkeypatch.setattr(ratings, "post_record", lambda kind, today=None: {**RECORD, "kind": kind})
    assert ratings.remember(store, ["1.1", "1.2"], "weekly report") == 2
    assert store.get(ratings.NAMESPACE, "1.2").value["trace_id"] == TRACE
    assert ratings.remember(None, ["1.3"], "weekly report") == 0
    assert ratings.remember(store, [], "weekly report") == 0


def test_an_untraced_run_saves_nothing() -> None:
    store = InMemoryStore()
    assert ratings.remember(store, ["1.1"], "weekly report") == 0
    assert store.search(ratings.NAMESPACE) == []


def test_delivery_reports_every_message_it_posted(monkeypatch) -> None:
    sent = iter(range(1, 20))
    monkeypatch.setattr(delivery, "_post_message", lambda token, payload: {"ok": True, "ts": f"1.{next(sent)}"})
    posted: list[str] = []
    assert delivery._deliver_via_bot("xoxb-t", CHANNEL, "# Report\n\nBody text.", posted)
    assert posted[0] == "1.1" and len(posted) >= 2  # the summary, then its thread replies
    alert: list[str] = []
    assert delivery._alert_via_bot("xoxb-t", CHANNEL, "A storyline moved.", alert)
    assert len(alert) == 1


# --- the route ----------------------------------------------------------------------


def test_the_route_hands_a_signed_reaction_to_the_rating(monkeypatch) -> None:
    monkeypatch.setenv("SLACK_SIGNING_SECRET", SECRET)
    monkeypatch.setenv("SLACK_CHANNEL_ID", CHANNEL)
    handled: list[dict] = []
    started: list[dict] = []

    async def fake_handle(rating):
        handled.append(rating)

    async def fake_start(a):
        started.append(a)

    monkeypatch.setattr(ratings, "handle", fake_handle)
    monkeypatch.setattr(ask, "_start_run", fake_start)
    body = json.dumps(_reaction("-1")).encode()
    ts = str(int(time.time()))
    reply = TestClient(ask.app).post(
        "/slack/events",
        content=body,
        headers={"x-slack-request-timestamp": ts, "x-slack-signature": _sign(body, ts)},
    )
    assert reply.status_code == 200
    assert [h["score"] for h in handled] == [0] and started == []
