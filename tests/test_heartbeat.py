"""The heartbeat: a watch list from the ledger, checked daily, quiet unless a storyline moves."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, timedelta

import pytest
from langgraph.store.memory import InMemoryStore

from throughline import control, scan_days, tools, watchlist, weekday_scan
from throughline.watchlist import HeartbeatCheck, StorylineCheck

TUE = date(2026, 12, 22)

LEDGER = """# Throughline Coverage Ledger

## Week of 2026-12-21
- Chip Export Rules [DEVELOPING] — Commerce weighs new limits; ruling due.
- Rare-Disease Diagnosis Trial [NEW] — Nature Medicine trial improved accuracy.

## Week of 2026-12-14
- Older Storyline [NEW] — From the week before.

## Week of 2026-12-21 (second edition)
- Chip Export Rules [DEVELOPING] — Duplicate in the second edition.
- Data Centre Financing [NEW] — A campus paused for lack of funding.

## Week of 2026-12-20
- No report [NO REPORT ISSUED] — Search was down.
"""


def _story(n: int) -> dict:
    return {"url": f"https://news.example/{n}", "title": f"Story {n}: Commerce acts", "snippet": "", "reputable": True}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    tools.reset_search_outage()
    monkeypatch.setattr(tools, "_today", lambda: datetime(TUE.year, TUE.month, TUE.day, 6, tzinfo=UTC))
    yield
    tools.reset_search_outage()


# --- the list -------------------------------------------------------------------


def test_the_newest_week_is_read_whatever_its_place_in_the_file() -> None:
    week, storylines = watchlist.latest_week(LEDGER)
    assert week == "2026-12-21"
    assert [s["storyline"] for s in storylines] == [
        "Chip Export Rules",
        "Rare-Disease Diagnosis Trial",
        "Data Centre Financing",
    ]


def test_a_new_week_starts_the_list_again_keeping_follow_ups() -> None:
    old = {
        "week": "2026-12-14",
        "items": [
            {"id": "a", "storyline": "A", "summary": "", "status": "watching", "check_after": "2026-12-30", "notes": []},
            {"id": "b", "storyline": "B", "summary": "", "status": "watching", "check_after": None, "notes": []},
            {"id": "c", "storyline": "C", "summary": "", "status": "ended", "check_after": "2026-12-30", "notes": []},
        ],
    }
    wl, changed = watchlist.refresh(old, LEDGER, TUE)
    assert changed and wl["week"] == "2026-12-21"
    ids = [i["id"] for i in wl["items"]]
    assert "a" in ids and "b" not in ids and "c" not in ids
    assert len(ids) == 4

    again, changed = watchlist.refresh(wl, LEDGER, TUE)
    assert not changed and again is wl


def test_no_ledger_means_no_list() -> None:
    wl, changed = watchlist.refresh(None, "", TUE)
    assert not changed and wl["week"] is None


# --- applying a check ------------------------------------------------------------


def _list() -> dict:
    wl, _ = watchlist.refresh(None, LEDGER, TUE)
    return wl


def test_a_change_needs_a_real_story_and_links_to_it() -> None:
    wl = _list()
    stories = [_story(1), _story(2)]
    result = HeartbeatCheck(
        checks=[
            StorylineCheck(id="chip-export-rules", changed=True, note="Commerce issued the rule.", source=2, shared_name="Commerce"),
            StorylineCheck(id="rare-disease-diagnosis-trial", changed=True, note="Made up.", source=9, shared_name="Commerce"),
            StorylineCheck(id="data-centre-financing", changed=True, note="", source=1, shared_name="Commerce"),
            StorylineCheck(id="not-on-the-list", changed=True, note="x", source=1, shared_name="Commerce"),
        ]
    )
    changes = watchlist.apply(wl, result, stories, TUE)
    assert [c["storyline"] for c in changes] == ["Chip Export Rules"]
    assert changes[0]["url"] == "https://news.example/2"
    item = next(i for i in wl["items"] if i["id"] == "chip-export-rules")
    assert item["notes"][-1]["text"] == "Commerce issued the rule."


def test_check_back_dates_and_endings() -> None:
    wl = _list()
    result = HeartbeatCheck(
        checks=[
            StorylineCheck(id="chip-export-rules", changed=False, check_after=TUE + timedelta(days=5)),
            StorylineCheck(id="rare-disease-diagnosis-trial", changed=False, check_after=TUE + timedelta(days=90)),
            StorylineCheck(id="data-centre-financing", changed=False, ended=True),
        ]
    )
    assert watchlist.apply(wl, result, [], TUE) == []
    items = {i["id"]: i for i in wl["items"]}
    assert items["chip-export-rules"]["check_after"] == "2026-12-27"
    assert items["rare-disease-diagnosis-trial"]["check_after"] is None, "too far ahead"
    assert items["data-centre-financing"]["status"] == "ended"
    assert watchlist.due_today(wl, date(2026, 12, 27))[0]["id"] == "chip-export-rules"


def test_a_due_check_back_is_cleared_once_checked() -> None:
    wl = _list()
    wl["items"][0]["check_after"] = TUE.isoformat()
    watchlist.apply(wl, HeartbeatCheck(checks=[]), [], TUE)
    assert wl["items"][0]["check_after"] is None


def test_notes_are_capped() -> None:
    wl = _list()
    for n in range(watchlist.NOTES_KEPT + 3):
        result = HeartbeatCheck(checks=[StorylineCheck(id="chip-export-rules", changed=True, note=f"n{n}", source=1, shared_name="Commerce")])
        watchlist.apply(wl, result, [_story(1)], TUE)
    assert len(wl["items"][0]["notes"]) == watchlist.NOTES_KEPT


def test_the_slack_post_names_each_storyline_with_its_link() -> None:
    text = watchlist.slack_text([{"storyline": "Chip Export Rules", "text": "Rule issued.", "url": "https://x.example/1"}])
    assert text.startswith("Mid-week:")
    assert "Chip Export Rules: Rule issued. https://x.example/1" in text


# --- the heartbeat step ----------------------------------------------------------


class _FakeModel:
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, []

    async def ainvoke(self, messages):
        self.calls.append(messages)
        if self.error:
            raise self.error
        return self.result


def _store(stories=None) -> InMemoryStore:
    store = InMemoryStore()
    store.put(watchlist.LEDGER_NAMESPACE, watchlist.LEDGER_KEY, {"content": LEDGER})
    store.put(scan_days.NAMESPACE, TUE.isoformat(), scan_days.day_value(TUE, stories or [_story(1), _story(2)], 7, 0))
    return store


@pytest.fixture
def sent(monkeypatch):
    out = {"slack": [], "site": []}
    monkeypatch.setattr(weekday_scan.delivery, "deliver_alert", lambda t, posted=None: out["slack"].append(t) or True)
    monkeypatch.setattr(weekday_scan.publish, "publish_watching", lambda p: out["site"].append(p) or "published")
    return out


def _beat(store, model):
    weekday_scan._check_model = lambda: model
    return asyncio.run(weekday_scan.heartbeat({"saved": 2, "note": "saved"}, store=store))


@pytest.fixture(autouse=True)
def _restore_model():
    original = weekday_scan._check_model
    yield
    weekday_scan._check_model = original


def test_a_moved_storyline_posts_once_and_updates_the_dashboard(sent) -> None:
    store = _store()
    model = _FakeModel(HeartbeatCheck(checks=[StorylineCheck(id="chip-export-rules", changed=True, note="Rule issued.", source=1, shared_name="Commerce")]))
    out = _beat(store, model)
    assert out == {"heartbeat": "1 moved"}
    assert len(sent["slack"]) == 1 and "https://news.example/1" in sent["slack"][0]
    assert sent["site"][0]["week"] == "2026-12-21"
    saved = store.get(watchlist.NAMESPACE, watchlist.KEY).value
    assert saved["items"][0]["notes"][0]["text"] == "Rule issued."
    assert "Story 1" in model.calls[0][1][1], "the day's stories are in the prompt"


def test_a_quiet_day_posts_nothing(sent) -> None:
    store = _store()
    _beat(store, _FakeModel(HeartbeatCheck(checks=[])))  # first day: the list is new, so the dashboard updates
    sent["slack"].clear()
    sent["site"].clear()
    out = _beat(store, _FakeModel(HeartbeatCheck(checks=[StorylineCheck(id="chip-export-rules", changed=False)])))
    assert out == {"heartbeat": "quiet"}
    assert sent == {"slack": [], "site": []}


def test_a_failed_check_keeps_the_list_and_posts_nothing_to_slack(sent) -> None:
    store = _store()
    out = _beat(store, _FakeModel(error=RuntimeError("401")))
    assert sent["slack"] == []
    assert store.get(watchlist.NAMESPACE, watchlist.KEY).value["week"] == "2026-12-21"
    assert out["heartbeat"] == "0 moved"


def test_paused_or_nothing_scanned_skips_the_heartbeat(sent) -> None:
    store = _store()
    model = _FakeModel(HeartbeatCheck(checks=[]))
    weekday_scan._check_model = lambda: model
    for state in ({"saved": 0, "note": "paused"}, {"saved": 0, "note": "search refused"}):
        out = asyncio.run(weekday_scan.heartbeat(state, store=store))
        assert out["heartbeat"].startswith("skipped")
    assert model.calls == [] and sent == {"slack": [], "site": []}


def test_a_check_back_date_runs_one_extra_search(monkeypatch, sent) -> None:
    store = _store()
    wl, _ = watchlist.refresh(None, LEDGER, TUE)
    wl["items"][0]["check_after"] = TUE.isoformat()
    store.put(watchlist.NAMESPACE, watchlist.KEY, wl)
    asked: list[tuple] = []

    def search(q, max_results, days=7):
        asked.append((q, days))
        return {"results": [{"url": "https://follow.example/1", "title": "Follow-up: Commerce rules", "content": ""}]}

    monkeypatch.setattr(tools, "_search", search)
    model = _FakeModel(HeartbeatCheck(checks=[StorylineCheck(id="chip-export-rules", changed=True, note="Ruled.", source=3, shared_name="Commerce")]))
    _beat(store, model)
    assert asked == [("Chip Export Rules", 3)]
    assert "https://follow.example/1" in sent["slack"][0]


def test_the_whole_graph_scans_then_beats(monkeypatch, sent) -> None:
    monkeypatch.setattr(tools, "_search", lambda q, max_results, days=7: {"results": [{"url": f"https://n.example/{q[:5]}", "title": q, "content": ""}]})
    store = InMemoryStore()
    store.put(watchlist.LEDGER_NAMESPACE, watchlist.LEDGER_KEY, {"content": LEDGER})
    weekday_scan._check_model = lambda: _FakeModel(HeartbeatCheck(checks=[]))
    out = asyncio.run(weekday_scan.graph.builder.compile(store=store).ainvoke({}))
    assert out["saved"] > 0 and out["heartbeat"] == "0 moved"
    assert store.get(watchlist.NAMESPACE, watchlist.KEY).value["week"] == "2026-12-21"


def test_paused_graph_does_nothing(monkeypatch, sent) -> None:
    monkeypatch.setattr(tools, "_search", lambda *a, **k: (_ for _ in ()).throw(AssertionError))
    store = InMemoryStore()
    store.put(control.NAMESPACE, control.KEY, control.flag(True))
    out = asyncio.run(weekday_scan.graph.builder.compile(store=store).ainvoke({}))
    assert out["note"] == "paused" and out["heartbeat"].startswith("skipped")
    assert sent == {"slack": [], "site": []}


def _commerce_item() -> dict:
    return {"id": "x", "storyline": "Chip Export Rules", "summary": "Commerce weighs new limits on SB 27 chips."}


def test_a_shared_name_must_be_in_both_the_storyline_and_the_story() -> None:
    item = _commerce_item()
    story = {"title": "Commerce issues the chip rule", "snippet": ""}
    assert watchlist.names_match("Commerce", item, story)
    assert watchlist.names_match("commerce", item, story)
    assert not watchlist.names_match("Commerce", item, {"title": "House Democrats unveil AI Bill of Rights", "snippet": ""})
    assert not watchlist.names_match("Democrats", item, {"title": "House Democrats act", "snippet": ""})


def test_a_general_word_is_not_a_name() -> None:
    item = {"storyline": "Microsoft and California Move to Cap AI", "summary": "California SB 27 would cap AI compute."}
    story = {"title": "US House Democrats unveil AI Bill of Rights", "snippet": "AI compute in Congress"}
    for word in ("AI", "compute", "Bill", "", "SB"):
        assert not watchlist.names_match(word, item, story)
    assert watchlist.names_match("SB 27", item, {"title": "SB 27 vote set", "snippet": ""})
    assert not watchlist.names_match("SB 2", item, {"title": "SB 27 vote set", "snippet": ""})


def test_a_change_without_a_matching_name_is_dropped() -> None:
    wl = {"week": "2026-12-14", "items": [dict(_commerce_item(), status="watching", added="2026-12-14", check_after=None, notes=[])]}
    stories = [{"url": "https://news.example/1", "title": "House Democrats unveil AI Bill of Rights", "snippet": ""}]
    result = HeartbeatCheck(checks=[StorylineCheck(id="x", changed=True, note="A bill.", source=1, shared_name="AI")])
    assert watchlist.apply(wl, result, stories, TUE) == []
    assert wl["items"][0]["notes"] == []


ANTHROPIC = {
    "id": "anthropic-43k-agent-internal-workforce",
    "storyline": "Anthropic 43K-Agent Internal Workforce",
    "summary": "Anthropic's Dec 15 report: 43,000 internal agents vs 5,300 employees (8:1); "
    "99% of channel messages involve agents (up from 97% human in March); agent-to-agent "
    "traffic 88% (up from 3%).",
}


def _one(item: dict) -> dict:
    return {"week": "2026-12-18", "items": [dict(item, status="watching", added="2026-12-19", check_after=None, notes=[])]}


def test_a_re_report_of_the_storylines_own_figures_is_not_a_move() -> None:
    # The false move posted on 19 Dec 2026, as the check returned it.
    wl = _one(ANTHROPIC)
    stories = [{"url": "https://futurism.com/x", "title": "Anthropic Has Deployed a Huge Number of AI Agents", "snippet": "Anthropic now runs 43,000 agents."}]
    note = "Anthropic's internal deployment of 43,000 AI agents confirmed with an 8:1 ratio to human workers."
    result = HeartbeatCheck(checks=[StorylineCheck(id=ANTHROPIC["id"], changed=True, note=note, source=1, shared_name="Anthropic")])
    assert watchlist.apply(wl, result, stories, TUE) == []
    assert wl["items"][0]["notes"] == []


def test_a_new_figure_is_still_a_move() -> None:
    wl = _one(ANTHROPIC)
    stories = [{"url": "https://news.example/1", "title": "Anthropic cuts its agent fleet", "snippet": "Anthropic now runs 12,000 agents."}]
    note = "Anthropic cut its internal agents from 43,000 to 12,000."
    result = HeartbeatCheck(checks=[StorylineCheck(id=ANTHROPIC["id"], changed=True, note=note, source=1, shared_name="Anthropic")])
    assert len(watchlist.apply(wl, result, stories, TUE)) == 1


def test_figures_in_names_and_earlier_notes() -> None:
    item = _commerce_item()
    # SB 27 is part of the name, so a figure-free development is left to the check.
    assert not watchlist.restates_known_figures("The Senate passed SB 27.", "SB 27", item)
    assert not watchlist.restates_known_figures("Commerce issued the rule.", "Commerce", item)
    # A figure already noted earlier in the week is not new either.
    noted = dict(item, notes=[{"text": "Commerce set a 30% limit."}])
    assert watchlist.restates_known_figures("Commerce confirmed the 30% limit.", "Commerce", noted)
    assert not watchlist.restates_known_figures("Commerce raised the limit to 40%.", "Commerce", noted)
    # The storyline's own title figures (43K) are names, not news.
    assert watchlist.restates_known_figures("Anthropic still runs 43,000 agents.", "Anthropic", ANTHROPIC)
