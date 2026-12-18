"""Trend alerts: a weekly check that the report's scores are not sliding.

Each run already alerts when that one run fails a check. A slow slide passes
every single run and shows up only across weeks, so this graph looks across
them. It runs on Monday after the costs are filled in
(.github/workflows/fill-costs.yml), reads ``data/index.json`` from the
dashboard, and posts one Slack message when a score has been worse than usual
for the last ``RECENT`` reports.

For each watched score it takes the reports that produced a report and have the
score. "Usual" is the median of up to ``BASELINE`` reports before the last
``RECENT``, and needs at least ``BASELINE_MIN`` of them. A score alerts only when
every one of the last ``RECENT`` values is worse than usual and their average is
worse by at least the score's margin (an absolute 0.1 for scores from 0 to 1, a
quarter for cost and run time). One bad week never alerts, and neither does a
small wobble.

It reads only; it changes nothing the Monday run uses. It stops when the kill
switch is on, posts nothing when every score is steady, and repeats its message
each week while a slide lasts.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from statistics import mean, median
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.store.base import BaseStore

from throughline import control, delivery, publish
from throughline.teaser import site_url

RECENT = 3
BASELINE = 8
BASELINE_MIN = 3


@dataclass(frozen=True)
class Metric:
    key: str
    label: str
    higher_is_better: bool
    margin: float
    relative: bool = False
    money: bool = False
    unit: str = ""


METRICS = (
    Metric("source_quality", "Source quality", True, 0.1),
    Metric("claims_corroborated", "Claims backed by a second source", True, 0.1),
    Metric("groundedness", "Groundedness", True, 0.1),
    Metric("citation_integrity", "Citation integrity", True, 0.1),
    Metric("source_recency", "Source recency", True, 0.1),
    Metric("voice", "Voice", True, 0.1),
    Metric("cost", "Cost", False, 0.25, relative=True, money=True),
    Metric("duration_minutes", "Run time", False, 0.25, relative=True, unit=" min"),
)


@dataclass(frozen=True)
class Drift:
    metric: Metric
    dates: list[str]
    recent: list[float]
    usual: float
    baseline_weeks: int


def _log(message: str) -> None:
    print(f"[trends] {message}", flush=True)


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def value(run: dict, key: str) -> float | None:
    """One score from an index line. Cost is the filled-in trace cost, else the
    run's own estimate; run time is filled in from the trace."""
    scores = run.get("scores") or {}
    if key == "cost":
        found = _number(run.get("cost_usd"))
        return found if found is not None else _number(scores.get("run_cost_usd"))
    if key == "duration_minutes":
        return _number(run.get("duration_minutes"))
    return _number(scores.get(key))


def series(index: dict | None, key: str) -> list[tuple[str, float]]:
    """(date, value) for the reports that were produced and carry the score, oldest first."""
    runs = [
        r for r in (index or {}).get("runs", [])
        if isinstance(r, dict) and r.get("date")
        and _number((r.get("scores") or {}).get("report_produced")) == 1.0
    ]
    points = [(r["date"], value(r, key)) for r in sorted(runs, key=lambda r: r["date"])]
    return [(d, v) for d, v in points if v is not None]


def _worse(metric: Metric, a: float, b: float) -> bool:
    return a < b if metric.higher_is_better else a > b


def drift(metric: Metric, points: list[tuple[str, float]]) -> Drift | None:
    """A Drift when the last RECENT values are all worse than usual by the margin."""
    if len(points) < RECENT + BASELINE_MIN:
        return None
    recent = points[-RECENT:]
    baseline = [v for _, v in points[-RECENT - BASELINE:-RECENT]]
    usual = median(baseline)
    values = [v for _, v in recent]
    if not all(_worse(metric, v, usual) for v in values):
        return None
    gap = abs(mean(values) - usual)
    needed = metric.margin * abs(usual) if metric.relative else metric.margin
    if gap < needed or gap == 0:
        return None
    return Drift(metric, [d for d, _ in recent], values, usual, len(baseline))


def drifts(index: dict | None) -> list[Drift]:
    found = (drift(m, series(index, m.key)) for m in METRICS)
    return [d for d in found if d is not None]


def _fmt(metric: Metric, v: float) -> str:
    if metric.money:
        return f"${v:.2f}"
    if metric.unit:
        return f"{v:.1f}{metric.unit}"
    return f"{v:.2f}"


def alert_text(found: list[Drift]) -> str | None:
    """The Slack message, or None when every score is steady."""
    if not found:
        return None
    lines = [f"*Throughline trend alert.* These have been worse than usual for the last {RECENT} reports."]
    for d in found:
        m = d.metric
        recent = ", ".join(_fmt(m, v) for v in d.recent)
        lines.append(
            f"• {m.label}: {recent} ({d.dates[0]} to {d.dates[-1]}). Usual {_fmt(m, d.usual)}, "
            f"the median of the {d.baseline_weeks} reports before."
        )
    lines.append("Nothing was changed. The traces for those weeks show what moved.")
    url = site_url()
    if url:
        lines.append(f"Dashboard: {url}")
    return "\n".join(lines)


def read_index() -> dict | None:
    """``data/index.json`` from the dashboard branch, or None. Never raises."""
    token = os.environ.get("SITE_GITHUB_TOKEN", "").strip()
    repo = os.environ.get("SITE_REPO", "").strip()
    branch = os.environ.get("SITE_BRANCH", "site").strip() or "site"
    if not token or not repo:
        _log("skipped: no dashboard configured (set SITE_GITHUB_TOKEN and SITE_REPO)")
        return None
    try:
        index, _ = publish._read(repo, branch, publish.INDEX_PATH, token)
    except Exception as exc:  # noqa: BLE001 - a read fault ends the check quietly
        _log(f"could not read {publish.INDEX_PATH}: {type(exc).__name__}")
        return None
    return index


# --- the graph --------------------------------------------------------------------


class TrendsState(TypedDict, total=False):
    trends: str


async def trends(state: TrendsState, *, store: BaseStore) -> TrendsState:
    if await control.ais_paused(store):
        _log("paused, nothing checked")
        return {"trends": "paused"}
    index = read_index()
    if index is None:
        return {"trends": "no index"}
    found = drifts(index)
    if not found:
        _log("steady: no score worse than usual")
        return {"trends": "steady"}
    names = ", ".join(d.metric.label for d in found)
    posted = delivery.deliver_alert(alert_text(found) or "")
    _log(f"sliding: {names}; alert {'posted' if posted else 'not posted'}")
    return {"trends": f"sliding: {names}"}


_builder = StateGraph(TrendsState)
_builder.add_node("trends", trends)
_builder.add_edge(START, "trends")
_builder.add_edge("trends", END)
graph = _builder.compile(name="trends")
