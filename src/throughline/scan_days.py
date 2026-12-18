"""Saved scan days: what the weekday scan keeps and how the Monday scan uses it.

The Monday scan is one snapshot, and search ranks what is recent and popular
that morning, so a story that peaked on Tuesday can be gone by Monday. The
weekday scan (``weekday_scan``) runs the same searches Tuesday to Saturday,
each over the past day, and keeps the results in the Store, one item per day
at ``("throughline", "scan_days")`` under the date.

On Monday the scan merges those days into its own results without making the
list longer: it keeps as many items as its own searches found, taking them in
turn from Monday's results and from each saved day, newest first, so every day
of the week is represented. With no saved days the list is exactly what the
Monday scan found on its own.
"""

from __future__ import annotations

from datetime import date, timedelta

NAMESPACE = ("throughline", "scan_days")
# The Monday run reads the days saved in the past week.
WINDOW_DAYS = 7
# Older days are deleted when a new one is saved.
KEEP_DAYS = 14
_LIST_LIMIT = 100


def day_value(day: date, items: list[dict], searched: int, failed: int) -> dict:
    return {"date": day.isoformat(), "items": items, "searched": searched, "failed": failed}


def _day_of(item) -> date | None:
    try:
        return date.fromisoformat(item.key)
    except (AttributeError, TypeError, ValueError):
        return None


def in_window(listed, today: date) -> list[list[dict]]:
    """The item lists of the days saved in the past week, newest first."""
    days = []
    for item in listed or []:
        day = _day_of(item)
        if day is None or not (today - timedelta(days=WINDOW_DAYS) <= day < today):
            continue
        items = (item.value or {}).get("items") or []
        days.append((day, [i for i in items if isinstance(i, dict) and i.get("url")]))
    return [items for _day, items in sorted(days, key=lambda d: d[0], reverse=True)]


def too_old(listed, today: date) -> list[str]:
    """Keys of saved days older than KEEP_DAYS."""
    cutoff = today - timedelta(days=KEEP_DAYS)
    return [item.key for item in listed or [] if (d := _day_of(item)) and d < cutoff]


def saved_days(store, today: date) -> list[list[dict]]:
    if store is None:
        return []
    try:
        listed = store.search(NAMESPACE, limit=_LIST_LIMIT)
    except Exception as exc:  # noqa: BLE001 - a Store fault leaves the scan as it was
        print(f"[scan-days] could not read saved days: {exc}", flush=True)
        return []
    return in_window(listed, today)


async def asaved_days(store, today: date) -> list[list[dict]]:
    if store is None:
        return []
    try:
        listed = await store.asearch(NAMESPACE, limit=_LIST_LIMIT)
    except Exception as exc:  # noqa: BLE001 - a Store fault leaves the scan as it was
        print(f"[scan-days] could not read saved days: {exc}", flush=True)
        return []
    return in_window(listed, today)


def merge(own: list[dict], days: list[list[dict]]) -> list[dict]:
    """Monday's own items with the saved days mixed in, at Monday's own count.

    Takes one item at a time from Monday's list and then from each saved day,
    newest first, skipping any URL already taken, until the list holds as many
    items as Monday found. Each list keeps its search order.
    """
    if not any(days):
        return own
    cap = len(own)
    queues = [list(own), *[list(d) for d in days]]
    taken: list[dict] = []
    seen: set[str] = set()
    while len(taken) < cap and any(queues):
        for queue in queues:
            while queue:
                item = queue.pop(0)
                if item["url"] not in seen:
                    seen.add(item["url"])
                    taken.append(item)
                    break
            if len(taken) >= cap:
                break
    return taken
