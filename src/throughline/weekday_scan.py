"""The weekday scan and heartbeat: Tuesday to Saturday, after each day's news.

A search-only graph, deployed beside the weekly one, with two steps.

1. **Scan.** Run the Monday scan's searches over the past day and save the
   results in the Store for the Monday scan to mix in (see ``scan_days``).
   One search per scan seed, no model call.
2. **Heartbeat.** Check the watch list (see ``watchlist``) against the day's
   stories with one small model call. When a storyline has moved, post one short
   note to Slack and update "What we're watching" on the dashboard. On a quiet
   day it posts nothing.

Neither step writes a report or touches the weekly run's memory. Both stop when
the kill switch is on. When search is refused the scan saves nothing and the
heartbeat has nothing to check, so Monday simply has one day fewer.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.store.base import BaseStore

from throughline import control, delivery, publish, ratings, scan_days, tools, watchlist


class ScanDayState(TypedDict, total=False):
    saved: int
    note: str
    heartbeat: str


def _items(entries: list[dict]) -> list[dict]:
    return [e for e in entries if "failed" not in e]


async def scan_day(state: ScanDayState, *, store: BaseStore) -> ScanDayState:
    if await control.ais_paused(store):
        print("[weekday-scan] paused, nothing scanned", flush=True)
        return {"saved": 0, "note": "paused"}

    tools.reset_search_outage()
    seeds = list(tools._SCAN_SEEDS)
    entries, stop = await asyncio.to_thread(tools.scan_entries, seeds, 1)
    if stop:
        print(f"[weekday-scan] search refused, nothing saved: {tools.search_outage()}", flush=True)
        return {"saved": 0, "note": "search refused"}

    today = tools._today().date()
    items = _items(entries)
    failed = len(entries) - len(items)
    await store.aput(
        scan_days.NAMESPACE,
        today.isoformat(),
        scan_days.day_value(today, items, searched=len(seeds), failed=failed),
    )
    listed = await store.asearch(scan_days.NAMESPACE, limit=100)
    for key in scan_days.too_old(listed, today):
        await store.adelete(scan_days.NAMESPACE, key)
    print(f"[weekday-scan] saved {len(items)} items for {today} ({failed} searches failed)", flush=True)
    return {"saved": len(items), "note": f"saved {today}"}


# --- heartbeat ---------------------------------------------------------------------


def _check_model():
    """The small model, asked for a structured check. A function so tests can swap it."""
    from throughline.models import model

    return model.with_structured_output(watchlist.HeartbeatCheck)


async def _check(wl: dict, stories: list[dict], today) -> watchlist.HeartbeatCheck:
    messages = [
        ("system", watchlist.instructions()),
        ("user", watchlist.check_prompt(wl, stories, today)),
    ]
    return await _check_model().ainvoke(messages)


async def _follow_up_stories(wl: dict, stories: list[dict], today) -> list[dict]:
    """One extra search for each storyline whose check-back date has come."""
    seen = {s["url"] for s in stories}
    extra: list[dict] = []
    for item in watchlist.due_today(wl, today):
        entries, stop = await asyncio.to_thread(tools.scan_entries, [item["storyline"]], 3)
        if stop:
            break
        for e in _items(entries):
            if e["url"] not in seen:
                seen.add(e["url"])
                extra.append(e)
    return extra


async def heartbeat(state: ScanDayState, *, store: BaseStore) -> ScanDayState:
    if state.get("note") == "paused" or not state.get("saved"):
        return {"heartbeat": "skipped: nothing scanned"}

    today = tools._today().date()
    day = await store.aget(scan_days.NAMESPACE, today.isoformat())
    stories = list((day.value or {}).get("items") or []) if day else []
    current = await store.aget(watchlist.NAMESPACE, watchlist.KEY)
    ledger = await store.aget(watchlist.LEDGER_NAMESPACE, watchlist.LEDGER_KEY)
    before = json.dumps(current.value if current else None, sort_keys=True, default=str)
    wl, _refreshed = watchlist.refresh(
        current.value if current else None,
        watchlist.ledger_text(ledger.value if ledger else None),
        today,
    )
    if not wl.get("week"):
        return {"heartbeat": "skipped: no storylines in the ledger yet"}

    changes: list[dict] = []
    if watchlist.watching(wl):
        stories += await _follow_up_stories(wl, stories, today)
        try:
            result = await _check(wl, stories, today)
            changes = watchlist.apply(wl, result, stories, today)
        except Exception as exc:  # noqa: BLE001 - a failed check must not lose the list
            print(f"[heartbeat] check failed, list kept: {type(exc).__name__}: {exc}", flush=True)

    if json.dumps(wl, sort_keys=True, default=str) == before:
        print("[heartbeat] nothing changed", flush=True)
        return {"heartbeat": "quiet"}

    updated = datetime.now(UTC).isoformat()
    wl["updated"] = updated
    await store.aput(watchlist.NAMESPACE, watchlist.KEY, wl)
    if changes:
        posted: list[str] = []
        await asyncio.to_thread(delivery.deliver_alert, watchlist.slack_text(changes), posted)
        await ratings.aremember(store, posted, "mid-week note")
    await asyncio.to_thread(publish.publish_watching, watchlist.site_payload(wl, updated))
    print(f"[heartbeat] {len(changes)} storyline(s) moved", flush=True)
    return {"heartbeat": f"{len(changes)} moved"}


graph = (
    StateGraph(ScanDayState)
    .add_node("scan_day", scan_day)
    .add_node("heartbeat", heartbeat)
    .add_edge(START, "scan_day")
    .add_edge("scan_day", "heartbeat")
    .add_edge("heartbeat", END)
    .compile(name="weekday_scan")
)
