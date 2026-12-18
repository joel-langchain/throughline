"""The weekday scan: Tuesday to Saturday, save the past day's stories.

A search-only graph, deployed beside the weekly one. It runs the Monday scan's
searches over the past day and saves the results in the Store for the Monday
scan to mix in (see ``scan_days``). It calls no model, writes no report, posts
nothing to Slack, and publishes nothing. Each run costs one search per scan
seed.

It stops when the kill switch is on, and when search is refused it saves
nothing and says so in the log. Monday then simply has one day fewer.
"""

from __future__ import annotations

import asyncio
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.store.base import BaseStore

from throughline import control, scan_days, tools


class ScanDayState(TypedDict, total=False):
    saved: int
    note: str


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


graph = (
    StateGraph(ScanDayState)
    .add_node("scan_day", scan_day)
    .add_edge(START, "scan_day")
    .add_edge("scan_day", END)
    .compile(name="weekday_scan")
)
