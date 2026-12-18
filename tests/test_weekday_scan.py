"""The weekday scan saves each day's stories; Monday mixes them in at the same size."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta

import pytest
from langgraph.store.memory import InMemoryStore
from tavily.errors import ForbiddenError

from throughline import control, scan_days, tools, weekday_scan

MONDAY = date(2026, 12, 28)


def _item(url: str) -> dict:
    return {"url": url, "title": url, "snippet": "", "reputable": False}


def _results(seed: str, n: int = 3, prefix: str = "") -> dict:
    return {
        "results": [
            {"url": f"https://news.example/{prefix}{seed[:8]}-{i}", "title": f"{seed} {i}", "content": ""}
            for i in range(n)
        ]
    }


@pytest.fixture(autouse=True)
def _no_outage():
    tools.reset_search_outage()
    yield
    tools.reset_search_outage()


def _at(monkeypatch, day: date) -> None:
    monkeypatch.setattr(tools, "_today", lambda: datetime(day.year, day.month, day.day, 5, tzinfo=UTC))


# --- the merge ------------------------------------------------------------------


def test_no_saved_days_leaves_the_list_as_it_was() -> None:
    own = [_item("a"), _item("b")]
    assert scan_days.merge(own, []) is own
    assert scan_days.merge(own, [[], []]) is own


def test_the_merge_keeps_mondays_count_and_takes_days_in_turn() -> None:
    own = [_item(f"m{i}") for i in range(5)]
    days = [[_item("sat1"), _item("sat2")], [_item("fri1"), _item("m0")], [_item("thu1")]]
    merged = [i["url"] for i in scan_days.merge(own, days)]
    assert len(merged) == 5, "never longer than Monday's own scan"
    assert merged == ["m0", "sat1", "fri1", "thu1", "m1"]
    assert len(set(merged)) == len(merged)


def test_the_merge_skips_urls_already_taken() -> None:
    own = [_item("x"), _item("y"), _item("z")]
    merged = [i["url"] for i in scan_days.merge(own, [[_item("x"), _item("new")]])]
    assert merged == ["x", "new", "y"]


def test_only_the_past_week_is_read_newest_first() -> None:
    store = InMemoryStore()
    for back in (1, 3, 7, 8, 0):
        day = MONDAY - timedelta(days=back)
        store.put(scan_days.NAMESPACE, day.isoformat(), scan_days.day_value(day, [_item(f"d{back}")], 7, 0))
    store.put(scan_days.NAMESPACE, "not-a-date", {"items": [_item("junk")]})
    days = scan_days.saved_days(store, MONDAY)
    assert [d[0]["url"] for d in days] == ["d1", "d3", "d7"]
    assert asyncio.run(scan_days.asaved_days(store, MONDAY)) == days


def test_a_store_fault_reads_as_no_saved_days() -> None:
    class Broken:
        def search(self, *a, **k):
            raise RuntimeError("down")

        async def asearch(self, *a, **k):
            raise RuntimeError("down")

    assert scan_days.saved_days(Broken(), MONDAY) == []
    assert asyncio.run(scan_days.asaved_days(Broken(), MONDAY)) == []


# --- the Monday scan --------------------------------------------------------------


class _Runtime:
    def __init__(self, store):
        self.store = store


def test_the_tool_schema_the_model_sees_is_unchanged() -> None:
    assert tools.scan_ai_week.name == "scan_ai_week"
    assert json.dumps(tools.scan_ai_week.args) == json.dumps(
        {"extra_query": {"default": "", "title": "Extra Query", "type": "string"}}
    )
    assert tools.scan_ai_week.description.startswith(
        "Scan the week's AI writing to discover what people are talking about."
    )


def test_monday_mixes_in_saved_days_at_the_same_size(monkeypatch) -> None:
    monkeypatch.setattr(tools, "_search", lambda q, max_results, days=7: _results(q))
    _at(monkeypatch, MONDAY)
    plain = tools._scan_ai_week()
    count = int(plain.split("Found ")[1].split(" ")[0])

    store = InMemoryStore()
    sat = MONDAY - timedelta(days=2)
    store.put(
        scan_days.NAMESPACE,
        sat.isoformat(),
        scan_days.day_value(sat, [_item("https://saturday.example/story")], 7, 0),
    )
    mixed = tools._scan_ai_week(runtime=_Runtime(store))
    assert f"Found {count} recent items" in mixed, "the list is no longer than before"
    assert "https://saturday.example/story" in mixed
    assert asyncio.run(tools._ascan_ai_week(runtime=_Runtime(store))) == mixed


def test_monday_without_a_store_is_unchanged(monkeypatch) -> None:
    monkeypatch.setattr(tools, "_search", lambda q, max_results, days=7: _results(q))
    _at(monkeypatch, MONDAY)
    assert tools._scan_ai_week() == tools._scan_ai_week(runtime=_Runtime(InMemoryStore()))


# --- the weekday job ---------------------------------------------------------------


def _run(store) -> dict:
    return asyncio.run(weekday_scan.scan_day({}, store=store))


def test_the_weekday_job_saves_the_past_day(monkeypatch) -> None:
    asked: list[int] = []

    def search(q, max_results, days=7):
        asked.append(days)
        return _results(q, prefix="tue-")

    monkeypatch.setattr(tools, "_search", search)
    tue = MONDAY + timedelta(days=1)
    _at(monkeypatch, tue)
    store = InMemoryStore()
    old = tue - timedelta(days=scan_days.KEEP_DAYS + 1)
    store.put(scan_days.NAMESPACE, old.isoformat(), scan_days.day_value(old, [], 7, 0))

    out = _run(store)

    assert set(asked) == {1}, "each weekday scan covers the past day"
    saved = store.get(scan_days.NAMESPACE, tue.isoformat()).value
    assert out["saved"] == len(saved["items"]) > 0
    assert saved["searched"] == len(tools._SCAN_SEEDS)
    assert store.get(scan_days.NAMESPACE, old.isoformat()) is None, "old days are deleted"


def test_the_weekday_job_stops_when_paused(monkeypatch) -> None:
    def must_not(*_a, **_k):
        raise AssertionError("a paused weekday scan must not search")

    monkeypatch.setattr(tools, "_search", must_not)
    store = InMemoryStore()
    store.put(control.NAMESPACE, control.KEY, control.flag(True))
    assert _run(store) == {"saved": 0, "note": "paused"}
    assert store.search(scan_days.NAMESPACE) == []


def test_the_weekday_job_saves_nothing_when_search_is_refused(monkeypatch) -> None:
    class Client:
        def search(self, *a, **k):
            raise ForbiddenError("This request exceeds your plan's set usage limit.")

    monkeypatch.setattr(tools, "_client", lambda: Client())
    store = InMemoryStore()
    assert _run(store)["note"] == "search refused"
    assert store.search(scan_days.NAMESPACE) == []


def test_the_graph_runs_with_a_store(monkeypatch) -> None:
    monkeypatch.setattr(tools, "_search", lambda q, max_results, days=7: _results(q))
    store = InMemoryStore()
    compiled = weekday_scan.graph.builder.compile(store=store)
    out = asyncio.run(compiled.ainvoke({}))
    assert out["saved"] > 0
    assert len(store.search(scan_days.NAMESPACE)) == 1
