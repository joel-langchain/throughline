"""Memory upkeep ("dreaming"): a weekly tidy of the coverage ledger.

The Monday editor reads ``/memories/coverage.md`` first and keeps it in context
for the whole run, and it adds a section each week without removing any. So the
ledger only grows, and its weeks drift out of date order. This graph runs once a
week (Saturday, after the weekday scan) and tidies it:

1. **Order.** Sections for the same week are merged and weeks are sorted by date.
2. **Keep the recent weeks as written.** The newest ``RECENT_WEEKS`` weeks stay
   line for line, since the editor uses them to tell NEW from DEVELOPING.
3. **Fold the older weeks.** One model call groups the older lines into
   storylines, one line each, with the weeks it ran and its latest state. When a
   later line updates or contradicts an earlier one, only the later fact is kept.
   A storyline with no line for ``ENDED_AFTER_WEEKS`` weeks is marked ended.
4. **Run checks.** A short section, rebuilt each time from the dashboard index,
   the weeks' traces, and reader ratings, says what the checks and readers found
   on the last reports (``run_checks``). No model call. If those cannot be read,
   the section already there is kept.

Before it writes, the old ledger is saved in the Store (the last ``BACKUPS_KEPT``
are kept), and the new one is checked: every recent line must still be there,
word for word, and every older line must land in exactly one storyline, whose
weeks are then worked out from its lines. Every number in a storyline's state
must appear in its own lines, so a fact cannot move between storylines. A refused answer is asked for once
more. Names and states are capped in length. If a check fails, or the model call does, the ledger is left as
it was. It stops when the kill switch is on, posts
nothing, and never touches the report, the dashboard, or the watch list.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.store.base import BaseStore
from pydantic import BaseModel, Field

from throughline import control, run_checks, trends

NAMESPACE = ("throughline", "memories")
KEY = "/coverage.md"
BACKUP_NAMESPACE = ("throughline", "memory_backups")
BACKUPS_KEPT = 8
RECENT_WEEKS = 6
ENDED_AFTER_WEEKS = 8
MAX_STORYLINES = 30
NAME_CHARS = 80
STATE_CHARS = 280
DEFAULT_TITLE = "# Throughline Coverage Ledger"
STORYLINES_HEADING = "## Storylines before"
STORYLINES_INTRO = (
    "Earlier weeks, one line per storyline: the weeks it ran and where it stood. "
    "OPEN can come back as DEVELOPING. ENDED has concluded."
)

_WEEK = re.compile(r"^##\s+Week of\s+(\d{4}-\d{2}-\d{2})")
_STORYLINE = re.compile(
    r"^- (?P<name>.+?) \[(?P<status>OPEN|ENDED)\] — weeks (?P<first>\d{4}-\d{2}-\d{2}) "
    r"to (?P<last>\d{4}-\d{2}-\d{2})\. (?P<state>.*)$"
)
_NO_REPORT = "[NO REPORT ISSUED]"
_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")


def _log(message: str) -> None:
    print(f"[dream] {message}", flush=True)


# --- reading and writing the ledger ----------------------------------------------


@dataclass
class Ledger:
    title: str = DEFAULT_TITLE
    storylines: list[dict] = field(default_factory=list)
    weeks: dict[date, list[str]] = field(default_factory=dict)
    other: list[str] = field(default_factory=list)
    run_checks: list[str] = field(default_factory=list)


def ledger_text(value: object) -> str:
    content = (value or {}).get("content") if isinstance(value, dict) else None
    if isinstance(content, list):
        return "\n".join(content)
    return content or ""


def parse(text: str) -> Ledger:
    """Split the ledger into its title, storylines, weeks, and anything else.

    Sections that share a week's date (a "second edition") are merged. A section
    this module does not know is kept, word for word, in ``other``.
    """
    ledger = Ledger()
    section: str | None = None
    current: list[str] | None = None
    for raw in text.splitlines():
        line = raw.rstrip()
        if line.startswith("# ") and section is None:
            ledger.title = line
            continue
        if line.startswith("## "):
            week = _WEEK.match(line)
            if week:
                section = "week"
                current = ledger.weeks.setdefault(date.fromisoformat(week.group(1)), [])
            elif line.startswith(STORYLINES_HEADING):
                section, current = "storylines", None
            elif line.startswith(run_checks.HEADING):
                section, current = "run_checks", None
                ledger.run_checks = [line]
            else:
                section, current = "other", None
                ledger.other.append(line)
            continue
        if section == "week" and current is not None and line.startswith("- "):
            if line not in current:
                current.append(line)
        elif section == "storylines":
            match = _STORYLINE.match(line)
            if match:
                ledger.storylines.append(
                    {
                        "name": match["name"],
                        "ended": match["status"] == "ENDED",
                        "first_week": date.fromisoformat(match["first"]),
                        "last_week": date.fromisoformat(match["last"]),
                        "state": match["state"],
                    }
                )
        elif section == "run_checks" and line:
            ledger.run_checks.append(line)
        elif section == "other" and line:
            ledger.other.append(line)
    return ledger


def storyline_line(s: dict) -> str:
    status = "ENDED" if s["ended"] else "OPEN"
    return (
        f"- {s['name']} [{status}] — weeks {s['first_week'].isoformat()} to "
        f"{s['last_week'].isoformat()}. {s['state']}"
    )


def render(ledger: Ledger) -> str:
    parts = [ledger.title]
    if ledger.storylines and ledger.weeks:
        since = min(ledger.weeks).isoformat()
        parts.append(
            "\n".join(
                [f"{STORYLINES_HEADING} {since}", STORYLINES_INTRO]
                + [storyline_line(s) for s in ledger.storylines]
            )
        )
    if ledger.run_checks:
        parts.append("\n".join(ledger.run_checks))
    for day in sorted(ledger.weeks):
        parts.append("\n".join([f"## Week of {day.isoformat()}", *ledger.weeks[day]]))
    if ledger.other:
        parts.append("\n".join(ledger.other))
    return "\n\n".join(parts) + "\n"


# --- folding the older weeks ------------------------------------------------------


class Storyline(BaseModel):
    name: str = Field(description="A short, stable name for the storyline, at most 8 words.")
    items: list[str] = Field(description="The ids of every line in this storyline, such as L3 or S1.")
    state: str = Field(
        description="One sentence: where the storyline stood at its latest line, "
        "using only facts from the lines."
    )
    ended: bool = Field(
        description="True only when the lines say it has concluded and nothing more is expected."
    )
    continues: bool = Field(
        description="True when one of the newer weeks' topics is about this same storyline."
    )


class Fold(BaseModel):
    storylines: list[Storyline]


INSTRUCTIONS = """You keep the memory of a weekly AI news report tidy.

You get numbered items: dated one-line summaries from older weeks of the report
(L1, L2, ...) and possibly storylines already folded from even older weeks (S1,
S2, ...). Group the items into storylines and write one entry per storyline.

Rules:
- Every item goes in exactly one storyline. No item is left out and no item is
  used twice. Before you answer, check this.
- A storyline follows the same company, product, model, bill, court case, or
  event over time. Group items about it even when the name changes from week to
  week. Items on the same broad topic about different things are different
  storylines. Do not make two storylines about the same thing.
- An S item is an earlier storyline. Put it with the L items that continue it,
  or on its own.
- name: short and stable, at most 8 words. An S item's name can be kept.
- state: one sentence of at most 40 words, where it stood at its latest item.
  When a later item updates or contradicts an earlier one, keep only the later
  fact. Use only facts from this storyline's own items, never from items you
  put in another storyline. Add nothing.
- ended: true only when the items say it concluded and nothing more is expected
  (a bill signed into law, a product cancelled for good, a case settled). A
  release, a launch, or a delay does not end a storyline.
- continues: true when one of the newer weeks' topics, listed for context, is
  about the same storyline. Do not make storylines from the newer topics."""


@dataclass
class Item:
    id: str
    first: date
    last: date
    text: str


def fold_items(ledger: Ledger, old: list[date]) -> list[Item]:
    """The numbered items the model groups: earlier storylines, then older lines."""
    items = [
        Item(f"S{n}", s["first_week"], s["last_week"], storyline_line(s)[2:])
        for n, s in enumerate(ledger.storylines, 1)
    ]
    lines = [(day, line) for day in old for line in ledger.weeks[day] if _NO_REPORT not in line]
    items += [Item(f"L{n}", day, day, line[2:]) for n, (day, line) in enumerate(lines, 1)]
    return items


def fold_prompt(items: list[Item], ledger: Ledger, recent: list[date]) -> str:
    def dated(i: Item) -> str:
        when = i.first.isoformat() if i.first == i.last else f"{i.first} to {i.last}"
        return f"{i.id} [{when}] {i.text}"

    names = [re.split(r" \[| — ", line[2:], maxsplit=1)[0] for d in recent for line in ledger.weeks[d]]
    return (
        "Items:\n"
        + "\n".join(dated(i) for i in items)
        + "\n\nNewer weeks' topics (context only):\n"
        + "\n".join(f"- {n}" for n in names if n)
    )


def _clean(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def numbers(text: str) -> set[str]:
    """The numbers in a text, with thousands commas removed ("1,946" is "1946")."""
    return {n.replace(",", "") for n in _NUMBER.findall(text)}


def checked_storylines(fold: Fold, items: list[Item], latest: date) -> list[dict]:
    """The model's storylines, checked and capped; raises if they are unusable.

    Each storyline's weeks come from its items, not from the model. An item used
    twice stays with the first storyline that uses it; an item left out, or an
    unknown id, is refused. Every number in a storyline's state must appear in
    that storyline's own items, so a fact cannot move from one storyline to another.
    """
    by_id = {i.id: i for i in items}
    used: set[str] = set()
    out = []
    borrowed: list[str] = []
    cutoff = latest - timedelta(weeks=ENDED_AFTER_WEEKS)
    for s in fold.storylines:
        unknown = [i for i in s.items if i not in by_id]
        if unknown:
            raise ValueError(f"unknown item ids {unknown[:3]}")
        mine = [by_id[i] for i in dict.fromkeys(s.items) if i not in used]
        used.update(i.id for i in mine)
        if not mine:
            continue
        latest_item = max(mine, key=lambda i: i.last)
        stray = numbers(s.state) - set().union(*(numbers(i.text) for i in mine))
        if stray:
            borrowed.append(f"{s.name!r} ({', '.join(sorted(stray)[:4])})")
        name = _clean(s.name or latest_item.text.split(" [")[0], NAME_CHARS)
        name = name.replace("[", "(").replace("]", ")")
        state = _clean(s.state or latest_item.text, STATE_CHARS)
        last = latest_item.last
        out.append(
            {
                "name": name,
                "first_week": min(i.first for i in mine),
                "last_week": last,
                "state": state,
                "ended": not s.continues and (bool(s.ended) or last < cutoff),
            }
        )
    missing = [i.id for i in items if i.id not in used]
    if missing:
        raise ValueError(f"{len(missing)} item(s) not placed, such as {', '.join(missing[:3])}")
    if borrowed:
        raise ValueError(
            "a state uses numbers that are not in that storyline's own items: "
            + "; ".join(borrowed[:3])
        )
    # Over the cap, drop ended storylines first, then the ones seen longest ago.
    out.sort(key=lambda s: (not s["ended"], s["last_week"]), reverse=True)
    out = out[:MAX_STORYLINES]
    out.sort(key=lambda s: (s["ended"], -s["last_week"].toordinal()))
    return out


def check(new_text: str, ledger: Ledger, recent: list[date]) -> None:
    """Raise unless the new ledger keeps every recent week and line, word for word."""
    new_lines = set(new_text.splitlines())
    for day in recent:
        if f"## Week of {day.isoformat()}" not in new_lines:
            raise ValueError(f"week {day} is missing")
        for line in ledger.weeks[day]:
            if line not in new_lines:
                raise ValueError(f"a line from week {day} is missing")


def _fold_model():
    from throughline import models

    return models.strong_model.with_structured_output(Fold)


async def _fold(items: list[Item], ledger: Ledger, recent: list[date]) -> list[dict]:
    """Ask once, and once more with the reason if the answer is refused."""
    messages = [
        {"role": "system", "content": INSTRUCTIONS},
        {"role": "user", "content": fold_prompt(items, ledger, recent)},
    ]
    for attempt in range(2):
        result = await _fold_model().ainvoke(messages)
        try:
            return checked_storylines(result, items, recent[-1])
        except ValueError as exc:
            if attempt:
                raise
            _log(f"fold refused, asking again: {exc}")
            messages += [
                {"role": "assistant", "content": result.model_dump_json()},
                {
                    "role": "user",
                    "content": f"That answer was refused: {exc}. Put every item in exactly "
                    "one storyline, write each state only from that storyline's own items, "
                    "and answer again in full.",
                },
            ]
    raise AssertionError("unreachable")


async def atidy(text: str, checks: list[str] | None = None) -> tuple[str, str]:
    """The tidied ledger and a one-line summary. Raises if it cannot be checked.

    ``checks`` replaces the Run checks section; None keeps the one there.
    """
    ledger = parse(text)
    if checks is not None:
        ledger.run_checks = checks
    days = sorted(ledger.weeks)
    if not days:
        return text, "no weeks in the ledger"
    recent = days[-RECENT_WEEKS:]
    old = days[: -RECENT_WEEKS] if len(days) > RECENT_WEEKS else []
    if old:
        items = fold_items(ledger, old)
        ledger.storylines = await _fold(items, ledger, recent) if items else ledger.storylines
        for day in old:
            del ledger.weeks[day]
    new = render(ledger)
    check(new, parse(text), recent)
    if not old:
        return new, "weeks merged and sorted" if new != text else "nothing to tidy"
    ended = sum(s["ended"] for s in ledger.storylines)
    return new, (
        f"{len(old)} older week(s) folded into {len(ledger.storylines)} storylines "
        f"({ended} ended); {len(text.splitlines())} lines to {len(new.splitlines())}"
    )


# --- the graph --------------------------------------------------------------------


class DreamState(TypedDict, total=False):
    dream: str


async def _backup(store: BaseStore, value: dict, now: datetime) -> None:
    await store.aput(BACKUP_NAMESPACE, now.strftime("%Y-%m-%dT%H%M%SZ"), {"key": KEY, **value})
    items = await store.asearch(BACKUP_NAMESPACE, limit=100)
    for item in sorted(items, key=lambda i: i.key, reverse=True)[BACKUPS_KEPT:]:
        await store.adelete(BACKUP_NAMESPACE, item.key)


def _read_checks() -> list[str] | None:
    """The Run checks section from the dashboard and LangSmith, or None. Never raises."""
    try:
        return run_checks.read_section(trends.read_index())
    except Exception as exc:  # noqa: BLE001 - the tidy goes ahead without it
        _log(f"run checks not read: {type(exc).__name__}")
        return None


async def dream(state: DreamState, *, store: BaseStore) -> DreamState:
    if await control.ais_paused(store):
        _log("paused, ledger unchanged")
        return {"dream": "paused"}
    item = await store.aget(NAMESPACE, KEY)
    if item is None:
        _log("no ledger yet")
        return {"dream": "no ledger yet"}
    text = ledger_text(item.value)
    checks = await asyncio.to_thread(_read_checks)
    try:
        new, summary = await atidy(text, checks)
    except Exception as exc:  # noqa: BLE001 - a failed tidy keeps the old ledger
        _log(f"tidy failed, ledger unchanged: {exc.__class__.__name__}: {exc}")
        return {"dream": f"failed: {exc.__class__.__name__}; ledger unchanged"}
    if new == text:
        _log(summary)
        return {"dream": summary}
    now = datetime.now(UTC)
    await _backup(store, dict(item.value), now)
    await store.aput(NAMESPACE, KEY, {**item.value, "content": new, "modified_at": now.isoformat()})
    _log(summary)
    return {"dream": summary}


_builder = StateGraph(DreamState)
_builder.add_node("dream", dream)
_builder.add_edge(START, "dream")
_builder.add_edge("dream", END)
graph = _builder.compile(name="dream")
