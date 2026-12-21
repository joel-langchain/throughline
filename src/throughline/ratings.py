"""Reader ratings from Slack reactions: 👍 or 👎 on a post becomes a rating on its run.

The rating links on the dashboard went unused for eighteen weeks, so a reader
can now rate where they already read Throughline. A 👍 on the weekly post (its
summary or any reply in its thread) or on a mid-week note writes
``reader_rating`` 1 on that run's trace; a 👎 writes 0. Removing the reaction
removes the rating. Run checks and, later, an Engine goal read the same key.

* **Which run a post belongs to.** When Throughline posts, it saves each
  message's Slack timestamp in the Store with the run's trace and project
  (``remember``). A reaction names the message by that timestamp, so the route
  looks it up there. A message Throughline did not save, such as an alert, is
  not rated.
* **One rating per reader per run.** The feedback id is derived from the trace
  and the reader, so changing a reaction changes the rating instead of adding a
  second one, and a 👍 on the summary and another in the thread count once.
* **What is kept.** The rating, the emoji, and a short hash of the reader's Slack
  id, not the id itself.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import date

NAMESPACE = ("throughline", "slack_posts")
RATING_KEY = "reader_rating"
EVENTS = ("reaction_added", "reaction_removed")

_UP = {"+1", "thumbsup"}
_DOWN = {"-1", "thumbsdown"}
_IDS = uuid.UUID("6f1c2a7e-4b8d-4c55-9e0e-3a1d7b2f9c41")


def _log(message: str) -> None:
    print(f"[ratings] {message}", flush=True)


def score(reaction: str | None) -> int | None:
    """1 for a thumbs up, 0 for a thumbs down, None for any other emoji."""
    name = (reaction or "").split("::", 1)[0]
    if name in _UP:
        return 1
    if name in _DOWN:
        return 0
    return None


def reader(user: str) -> str:
    """A short, stable hash of a Slack user id, so the id itself is not stored."""
    return hashlib.sha256(user.encode()).hexdigest()[:12]


def feedback_id(trace_id: str, user: str) -> str:
    """One rating per reader per run, whichever of the run's messages they react to."""
    return str(uuid.uuid5(_IDS, f"{trace_id}:{user}"))


# --- when Throughline posts -------------------------------------------------------


def post_record(kind: str, today: date | None = None) -> dict | None:
    """The current run's trace and project, to save with each message it posts.

    None when the run is not traced, since a rating then has nowhere to go.
    """
    from throughline import monitoring

    tree = monitoring._current_tree()
    trace_id = monitoring._current_run_id()
    if tree is None or trace_id is None:
        return None
    try:
        from langsmith import Client

        project_id = str(monitoring._trace_project(Client(), tree)["session_id"])
    except Exception as exc:  # noqa: BLE001 - a missing record only costs ratings
        _log(f"no project for the post: {type(exc).__name__}")
        return None
    return {
        "trace_id": trace_id,
        "project_id": project_id,
        "kind": kind,
        "date": (today or date.today()).isoformat(),
    }


def remember(store, posted: list[str], kind: str, today: date | None = None) -> int:
    """Save each posted message's timestamp with this run's trace. Returns how many."""
    record = post_record(kind, today) if store is not None and posted else None
    if record is None:
        return 0
    saved = 0
    for ts in posted:
        try:
            store.put(NAMESPACE, ts, record)
            saved += 1
        except Exception as exc:  # noqa: BLE001
            _log(f"could not save post {ts}: {type(exc).__name__}")
    return saved


async def aremember(store, posted: list[str], kind: str, today: date | None = None) -> int:
    import asyncio

    record = await asyncio.to_thread(post_record, kind, today) if store is not None and posted else None
    if record is None:
        return 0
    saved = 0
    for ts in posted:
        try:
            await store.aput(NAMESPACE, ts, record)
            saved += 1
        except Exception as exc:  # noqa: BLE001
            _log(f"could not save post {ts}: {type(exc).__name__}")
    return saved


# --- when a reader reacts -----------------------------------------------------------


def rating_from_event(payload: dict, channel: str) -> dict | None:
    """A 👍 or 👎 added to or removed from a message in ``channel``, else None."""
    if payload.get("type") != "event_callback":
        return None
    event = payload.get("event") or {}
    if event.get("type") not in EVENTS:
        return None
    item = event.get("item") or {}
    if item.get("type") != "message" or not channel or item.get("channel") != channel:
        return None
    user = event.get("user") or ""
    value = score(event.get("reaction"))
    if value is None or not user or not item.get("ts") or user == event.get("item_user"):
        return None
    return {
        "ts": item["ts"],
        "user": user,
        "score": value,
        "reaction": event.get("reaction"),
        "removed": event["type"] == "reaction_removed",
    }


def apply(rating: dict, record: dict, client=None) -> str:
    """Write, change, or remove the reader's rating on the post's run. Returns what it did."""
    if client is None:
        from langsmith import Client

        client = Client()
    trace_id = record["trace_id"]
    fid = feedback_id(trace_id, rating["user"])
    # Read first: creating feedback with an id that exists is accepted and ignored,
    # so a changed reaction must be an update.
    try:
        current = client.read_feedback(fid)
    except Exception:  # noqa: BLE001 - not rated yet
        current = None
    if rating["removed"]:
        if current is None:
            return "nothing to remove"
        if current.score != rating["score"]:
            return "kept: the reader's rating is now the other reaction"
        client.delete_feedback(fid)
        return "removed"
    fields = {
        "score": rating["score"],
        "comment": f"Slack reaction :{rating['reaction']}: on the {record.get('kind', 'post')}",
    }
    if current is not None:
        if current.score == rating["score"]:
            return "unchanged"
        client.update_feedback(fid, **fields)
        return "changed"
    client.create_feedback(
        run_id=trace_id,
        trace_id=trace_id,
        key=RATING_KEY,
        session_id=record["project_id"],
        feedback_id=fid,
        source_info={"source": "slack_reaction", "reader": reader(rating["user"])},
        **fields,
    )
    return "rated"


async def handle(rating: dict) -> None:
    """Find the post's run in the Store and apply the rating. Never raises."""
    import asyncio

    from langgraph_sdk import get_client

    try:
        item = await get_client(url=None).store.get_item(list(NAMESPACE), rating["ts"])
    except Exception as exc:  # noqa: BLE001 - a message never saved answers 404
        if "404" in str(exc):
            _log("reaction on a message Throughline did not save, ignored")
        else:
            _log(f"could not look up the post: {type(exc).__name__}")
        return
    record = (item or {}).get("value") if isinstance(item, dict) else None
    if not record:
        _log("reaction on a message Throughline did not save, ignored")
        return
    try:
        outcome = await asyncio.to_thread(apply, rating, record)
    except Exception as exc:  # noqa: BLE001
        _log(f"could not write the rating: {type(exc).__name__}: {exc}")
        return
    _log(f"{outcome}: {rating['reaction']} on the {record.get('kind', 'post')}")
