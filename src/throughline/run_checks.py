"""Run checks: what the last reports' checks and readers found, kept in memory.

The Saturday tidy (``dream``) writes a short "Run checks" section into the
coverage ledger, which the Monday editor reads first. It lists, for each of the
last ``WEEKS`` reports, what the automatic checks caught and how readers rated
it, and names any problem that came up in more than one of them. So what failed
before, or what readers did not find useful, shapes the next report, and not
only that week's score.

The section is built in code from three sources, with no model call:

* the dashboard index (``data/index.json``): each week's scores, among them the
  claims the verifier could not support and the researchers stopped by their
  call budget;
* each week's trace: what the logic check flagged, by kind;
* reader ratings on each week's trace (``reader_rating``, 1 useful or 0 not).

Only counts and fixed wording go in. Reader comments do not: anyone can leave
one, so they reach the editor only after review (``reader_notes``). A source
that cannot be read is left out of that week's line, never guessed.
"""

from __future__ import annotations

import asyncio
import os
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

WEEKS = 4
HEADING = "## Run checks"
INTRO = (
    "What the automatic checks and readers found on the last reports, newest first. "
    "Avoid repeating these problems."
)
RATING_KEY = "reader_rating"
LOOKBACK_DAYS = 60

# Logic check kinds (logic_check.Kind), as they read in a sentence.
KINDS = {
    "heading": ("heading that overstated its section", "headings that overstated their section"),
    "contradiction": ("contradiction between sentences", "contradictions between sentences"),
    "derived_figure": ("wrong derived figure", "wrong derived figures"),
}


def _log(message: str) -> None:
    print(f"[run-checks] {message}", flush=True)


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _join(parts: list[str]) -> str:
    if len(parts) <= 2:
        return " and ".join(parts)
    return ", ".join(parts[:-1]) + ", and " + parts[-1]


def _int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)


def recent_weeks(index: dict | None) -> list[dict]:
    """The last ``WEEKS`` runs in the index, newest first (one per date)."""
    runs = (index or {}).get("runs") or []
    by_date: dict[str, dict] = {}
    for run in runs:
        if run.get("date") and run["date"] not in by_date:
            by_date[run["date"]] = run
    return [by_date[d] for d in sorted(by_date, reverse=True)[:WEEKS]]


def week_line(run: dict, findings: Counter | None, ratings: list[float] | None) -> str:
    """One line for one week. ``None`` means that source could not be read."""
    day = run["date"]
    if not run.get("published", True) or run.get("held_reason"):
        return f"- {day}: no report was published (a run check failed)."
    scores = run.get("scores") or {}
    parts: list[str] = []
    if findings is not None:
        found = [_count(findings[k], *KINDS[k]) for k in KINDS if findings[k]]
        parts.append(f"the logic check flagged {_join(found)}" if found else "the logic check flagged nothing")
    unsupported = _int(scores.get("verification_flags"))
    if unsupported:
        parts.append(_count(unsupported, "claim the verifier could not support", "claims the verifier could not support"))
    capped = _int(scores.get("tasks_capped"))
    if capped:
        parts.append(_count(capped, "subagent stopped at its call budget", "subagents stopped at their call budget"))
    if ratings is not None:
        if ratings:
            useful = sum(1 for r in ratings if r >= 1)
            parts.append(f"readers: {useful} of {len(ratings)} rated it useful")
        else:
            parts.append("readers: no ratings")
    text = "; ".join(parts) if parts else "nothing recorded"
    return f"- {day}: {text[0].upper()}{text[1:]}."


def patterns(found: dict[str, Counter]) -> list[str]:
    """Logic-check kinds flagged in two or more of the weeks read."""
    weeks = len(found)
    out = []
    for kind, (_, many) in KINDS.items():
        hit = sum(1 for c in found.values() if c[kind])
        if hit >= 2:
            out.append(f"- In {hit} of the last {weeks} reports the logic check flagged {many}.")
    return out


def section(weeks: list[dict], findings: dict[str, Counter], ratings: dict[str, list[float]] | None) -> list[str]:
    """The section's lines, heading first; empty when there is nothing to say."""
    if not weeks:
        return []
    lines = [HEADING, INTRO]
    lines += patterns({w["date"]: findings[w["date"]] for w in weeks if w["date"] in findings})
    for w in weeks:
        trace = w.get("trace_id")
        week_ratings = None if ratings is None else ratings.get(trace, [])
        lines.append(week_line(w, findings.get(w["date"]), week_ratings))
    return lines


# --- reading LangSmith ------------------------------------------------------------


async def _logic_findings(weeks: list[dict], project: str) -> dict[str, Counter]:
    """``{date: Counter(kind)}`` for each week whose logic-check run was read."""
    from langsmith import Client

    client = Client()
    project_id = str((await client.aread_project(project_name=project)).id)
    now = datetime.now(UTC)
    out: dict[str, Counter] = {}
    for w in weeks:
        trace_id = w.get("trace_id")
        if not trace_id:
            continue
        try:
            runs = await client.traces.list_runs(
                trace_id,
                project_id=project_id,
                filter='eq(name, "logic-check")',
                selects=["ID", "OUTPUTS", "START_TIME"],
            )
        except Exception as exc:  # noqa: BLE001 - one unreadable trace must not stop the rest
            _log(f"could not read the trace for {w['date']}: {type(exc).__name__}")
            continue
        if not runs.items:
            # No logic check in this trace (before 14 Dec 2026, or another project).
            continue
        # The check can run again on a revised draft; the first run holds what the
        # editor's own draft got wrong.
        first = min(runs.items, key=lambda r: r.start_time or now)
        if first.start_time and first.start_time < now - timedelta(days=LOOKBACK_DAYS):
            continue
        counter: Counter = Counter()
        for finding in (first.outputs or {}).get("output") or []:
            if isinstance(finding, dict) and finding.get("kind") in KINDS:
                counter[finding["kind"]] += 1
        out[w["date"]] = counter
    return out


def _ratings(trace_ids: list[str]) -> dict[str, list[float]]:
    from langsmith import Client

    out: dict[str, list[float]] = {t: [] for t in trace_ids}
    for fb in Client().list_feedback(run_ids=trace_ids, feedback_key=[RATING_KEY]):
        if fb.score is not None:
            out.setdefault(str(fb.run_id), []).append(float(fb.score))
    return out


def _project() -> str | None:
    try:
        from langsmith.run_helpers import get_current_run_tree

        tree = get_current_run_tree()
    except Exception:  # noqa: BLE001 - tracing is optional
        tree = None
    return getattr(tree, "session_name", None) or os.environ.get("LANGSMITH_PROJECT") or None


def read_section(index: dict | None) -> list[str] | None:
    """The section's lines from the index and LangSmith; None if the index is unreadable.

    Never raises. A LangSmith source that cannot be read is left out of every
    week's line.
    """
    if index is None:
        return None
    weeks = recent_weeks(index)
    traces = [w["trace_id"] for w in weeks if w.get("trace_id")]
    findings: dict[str, Counter] = {}
    project = _project()
    if project and traces:
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                findings = pool.submit(asyncio.run, _logic_findings(weeks, project)).result(timeout=120)
        except Exception as exc:  # noqa: BLE001
            _log(f"logic check findings not read: {type(exc).__name__}")
    ratings: dict[str, list[float]] | None = None
    if traces:
        try:
            ratings = _ratings(traces)
        except Exception as exc:  # noqa: BLE001
            _log(f"reader ratings not read: {type(exc).__name__}")
    return section(weeks, findings, ratings)
