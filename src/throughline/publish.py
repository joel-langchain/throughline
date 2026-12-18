"""Publish each finished run to the public dashboard (optional, best-effort).

The dashboard is a static site on the repo's ``site`` branch, served by GitHub
Pages. It is read-only by construction: visitors read files the weekly run wrote,
and nothing on the page can start a run. This module is the only writer. After a
run it adds ``data/runs/<date>.json`` (the report, a plain-text teaser to
share, its topics, the run's scores, and the links readers rate it with) and updates ``data/index.json`` (one summary line per week).

A run whose alert fired is not published. It is recorded as held, with the reason
and no report, so a broken or doubtful week never goes public unreviewed and a
lost week still shows up as lost rather than silently missing.

Cost, cost by stage, and duration are not known until a run has ended, and a run
publishes before its own trace ends. So they are filled in from the LangSmith
traces of earlier weeks: by a scheduled job a few hours after the Monday run
(``fill_pending_costs``, run by .github/workflows/fill-costs.yml), and by each
run for any week the job missed. Cost here is model calls only; search is billed
by its own plan and is not in the trace.

Configured by ``SITE_GITHUB_TOKEN`` (a token that can write this repo's contents)
and ``SITE_REPO`` (``owner/name``), with ``SITE_BRANCH`` defaulting to ``site``.
Neither set → no-op.

Readers rate a published week on the dashboard. The run mints two LangSmith
feedback links on its own trace, ``reader_rating`` (a score, 1 useful or 0 not)
and ``reader_comment`` (free text), so a reader's rating lands on the trace beside
the automatic scores. The links need no key and only add feedback under those
two keys to that one trace. They last ten years; a week whose links cannot be
minted is published without them. Uses only the standard library for GitHub, never raises, and
logs a secret-free ``[publish] ...`` line.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from throughline.teaser import site_url, teaser

logger = logging.getLogger("throughline.publish")

_API = "https://api.github.com"
INDEX_PATH = "data/index.json"
# How far back to look for a week's trace. Weeks normally fill the same day, or
# a week late if the scheduled job missed them.
_LOOKBACK_DAYS = 60
# Reader feedback: the keys a reader's rating and comment land under on the trace,
# and how long the links work (as long as a week stays on the dashboard).
FEEDBACK_KEYS = {"rating": "reader_rating", "comment": "reader_comment"}
_FEEDBACK_DAYS = 3650
_TITLE = re.compile(r"^#\s+(.+)$", re.MULTILINE)
_TOPIC = re.compile(r"^##\s+(.+?)\s*(?:\((new|developing)\))?\s*$", re.MULTILINE | re.IGNORECASE)


def _log(message: str) -> None:
    logger.info(message)
    print(f"[publish] {message}", flush=True)


# --- what gets published ----------------------------------------------------


def topics(report: str) -> list[dict]:
    """The report's topic headings with their new/developing tag, Sources excluded."""
    found = []
    for name, status in _TOPIC.findall(report):
        if name.strip().lower().startswith("sources"):
            continue
        found.append({"name": name.strip(), "status": status.lower() or None})
    return found


def run_record(
    report: str,
    signals: list[dict],
    *,
    day: str,
    trace_id: str | None,
    held_reason: str | None = None,
    feedback: dict | None = None,
) -> dict:
    """One week's entry. Pure, so the shape is testable without GitHub.

    A held week carries the reason instead of the report, so nothing doubtful is
    published, but the scores still show what happened.
    """
    title = _TITLE.search(report)
    return {
        "date": day,
        "title": title.group(1).strip() if title else None,
        "published": held_reason is None,
        "held_reason": held_reason,
        "topics": topics(report) if held_reason is None else [],
        "scores": {s["key"]: s["score"] for s in signals},
        "trace_id": trace_id,
        "cost_usd": None,
        "cost_by_stage": None,
        "duration_minutes": None,
        "report": report if held_reason is None else None,
        "teaser": teaser(report, site_url(), day) if held_reason is None else None,
        "feedback": feedback if held_reason is None else None,
    }


def summary(record: dict) -> dict:
    """The index line for a week: everything except the report, teaser, and links."""
    return {k: v for k, v in record.items() if k not in ("report", "teaser", "feedback")}


def merge_index(index: dict | None, record: dict) -> dict:
    """Add or replace this week's line, newest first."""
    runs = [r for r in (index or {}).get("runs", []) if r.get("date") != record["date"]]
    runs.append(summary(record))
    runs.sort(key=lambda r: r.get("date") or "", reverse=True)
    return {"updated": datetime.now(UTC).isoformat(timespec="seconds"), "runs": runs}


def stage_costs(task_runs: list[dict], llm_runs: list[dict]) -> dict[str, float]:
    """Model cost per stage of one run, from its trace.

    Each subagent runs inside an editor ``task`` call, so a model call belongs to
    the subagent whose task call is among its ancestors; anything else is the
    editor's own work (scanning, clustering, writing). Keys are the subagent
    names, plus ``editor``. The logic check runs under its own ``logic-check``
    run, which may sit under the editor or under the reviewer's task call, so it
    is matched first and counted as ``logic-check`` wherever it ran.
    """
    stage_of = {
        str(t["id"]): (
            "logic-check"
            if t.get("name") == "logic-check"
            else (t.get("inputs") or {}).get("subagent_type") or "other"
        )
        for t in task_runs
    }
    totals: dict[str, float] = {}
    for call in llm_runs:
        ancestors = [str(p) for p in (call.get("parent_run_ids") or [])]
        stages = [stage_of[p] for p in ancestors if p in stage_of]
        stage = "logic-check" if "logic-check" in stages else next(iter(stages), "editor")
        totals[stage] = totals.get(stage, 0.0) + float(call.get("total_cost") or 0)
    return {stage: round(cost, 2) for stage, cost in totals.items()}


def fill_costs(index: dict, read_run, read_stages=None) -> int:
    """Fill cost, cost by stage, and duration for earlier weeks from their traces.

    ``read_run(trace_id)`` returns an object with ``total_cost``, ``start_time``,
    and ``end_time``; ``read_stages(trace_id)`` returns ``stage_costs`` for it.
    Best-effort per week; returns how many weeks were filled.
    """
    filled = 0
    for entry in index.get("runs", []):
        if entry.get("cost_usd") is not None or not entry.get("trace_id"):
            continue
        try:
            run = read_run(entry["trace_id"])
        except Exception:  # noqa: BLE001 - one unreadable trace must not stop the rest
            continue
        if run is None or getattr(run, "end_time", None) is None:
            continue  # still running: this is the current week
        cost = getattr(run, "total_cost", None)
        entry["cost_usd"] = round(float(cost), 2) if cost is not None else None
        entry["duration_minutes"] = round(
            (run.end_time - run.start_time).total_seconds() / 60, 1
        )
        if read_stages is not None:
            try:
                stages = read_stages(entry["trace_id"])
            except Exception:  # noqa: BLE001 - the split is a nice-to-have
                stages = None
            # Some traces carry cost only on the run total, not on each model
            # call. A split that doesn't add up to the total would mislead, so
            # it is left out.
            if stages and entry["cost_usd"] and sum(stages.values()) >= 0.9 * entry["cost_usd"]:
                entry["cost_by_stage"] = stages
        filled += 1
    return filled


# --- GitHub contents API ------------------------------------------------------


def _request(method: str, url: str, token: str, body: dict | None = None) -> dict | None:
    """One GitHub API call. Returns the parsed body, or None on a 404."""
    request = urllib.request.Request(
        url,
        method=method,
        data=json.dumps(body).encode("utf-8") if body is not None else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def _read(repo: str, branch: str, path: str, token: str) -> tuple[dict | None, str | None]:
    """A JSON file on the branch, and its blob sha (needed to update it)."""
    found = _request("GET", f"{_API}/repos/{repo}/contents/{path}?ref={branch}", token)
    if not found:
        return None, None
    return json.loads(base64.b64decode(found["content"]).decode("utf-8")), found["sha"]


def _write(repo: str, branch: str, path: str, token: str, data: dict, sha: str | None, message: str) -> None:
    body = {
        "message": message,
        "branch": branch,
        "content": base64.b64encode(
            json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
        ).decode("ascii"),
    }
    if sha:
        body["sha"] = sha
    _request("PUT", f"{_API}/repos/{repo}/contents/{path}", token, body)


def pending_traces(index: dict) -> list[str]:
    """Trace ids of the weeks whose cost is not filled in yet."""
    return [
        e["trace_id"]
        for e in index.get("runs", [])
        if e.get("cost_usd") is None and e.get("trace_id")
    ]


def _mint_feedback_links(trace_id: str) -> list[str]:
    """One LangSmith feedback link per key in ``FEEDBACK_KEYS``, on this trace."""
    from langsmith import Client

    tokens = Client(timeout_ms=10_000).create_presigned_feedback_tokens(
        trace_id, list(FEEDBACK_KEYS.values()), expiration=timedelta(days=_FEEDBACK_DAYS)
    )
    return [t.url for t in tokens]


def feedback_links(trace_id: str | None) -> dict | None:
    """``{"rating": url, "comment": url}`` for readers to rate this week, or None.

    None without a trace or when LangSmith cannot mint the links: the week is then
    published without them, and the dashboard shows no rating buttons.
    """
    if not trace_id:
        return None
    try:
        urls = _mint_feedback_links(trace_id)
    except Exception:  # noqa: BLE001 - reader feedback is optional
        return None
    if len(urls) != len(FEEDBACK_KEYS) or not all(urls):
        return None
    return dict(zip(FEEDBACK_KEYS, urls, strict=True))


def _tracing_project() -> str | None:
    """The tracing project this run writes to. Every week traces to the same one."""
    try:
        from langsmith.run_helpers import get_current_run_tree

        tree = get_current_run_tree()
    except Exception:  # noqa: BLE001 - tracing is optional
        return None
    return getattr(tree, "session_name", None) or None


async def _fetch_traces(trace_ids: list[str], project_name: str) -> dict[str, tuple]:
    """``{trace_id: (run, stages)}`` for each trace found, read from LangSmith.

    ``run`` has ``total_cost`` (the whole trace), ``start_time``, and ``end_time``.
    ``stages`` is ``stage_costs`` for a finished trace, else None. Uses the
    project-scoped trace API that replaces ``read_run`` and ``list_runs``; a single
    run's cost there no longer includes its children, so the total comes from the
    trace's aggregates.
    """
    from langsmith import Client

    client = Client()
    project_id = str((await client.aread_project(project_name=project_name)).id)
    now = datetime.now(UTC)
    found: dict[str, tuple] = {}
    for trace_id in trace_ids:
        try:
            trace = None
            async for trace in client.traces.query(
                project_id=project_id,
                trace_ids=[trace_id],
                min_start_time=now - timedelta(days=_LOOKBACK_DAYS),
                max_start_time=now,
                selects=["START_TIME", "END_TIME", "TOTAL_COST"],
            ):
                break
            if trace is None:
                continue
            root = trace.root_run
            run = SimpleNamespace(
                total_cost=getattr(trace.trace_aggregates, "total_cost", None),
                start_time=root.start_time,
                end_time=root.end_time,
            )
            stages = None
            if run.end_time is not None:
                tasks = await client.traces.list_runs(
                    trace_id, project_id=project_id,
                    filter='or(eq(name, "task"), eq(name, "logic-check"))',
                    selects=["ID", "NAME", "INPUTS"],
                )
                calls = await client.traces.list_runs(
                    trace_id, project_id=project_id, filter='eq(run_type, "llm")',
                    selects=["PARENT_RUN_IDS", "TOTAL_COST"],
                )
                stages = stage_costs(
                    [{"id": t.id, "name": t.name, "inputs": t.inputs} for t in tasks.items],
                    [{"parent_run_ids": c.parent_run_ids, "total_cost": c.total_cost}
                     for c in calls.items],
                )
            found[trace_id] = (run, stages)
        except Exception:  # noqa: BLE001 - one unreadable trace must not stop the rest
            continue
    return found


def _langsmith_reader(trace_ids: list[str], project: str | None = None):
    """``(read_run, read_stages)`` for these traces, or None when they can't be read.

    ``project`` is the tracing project's name; inside a run it defaults to the
    run's own. The LangSmith calls are async and this runs at the end of the
    graph, possibly inside a running event loop, so they run together on a worker
    thread with its own loop.
    """
    project = project or _tracing_project()
    if not trace_ids or not project:
        return None
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            found = pool.submit(asyncio.run, _fetch_traces(trace_ids, project)).result(timeout=120)
    except Exception:  # noqa: BLE001 - cost backfill is optional
        return None

    def read_run(trace_id: str):
        return found[trace_id][0]

    def read_stages(trace_id: str):
        return found[trace_id][1]

    return read_run, read_stages


def publish_run(
    report: str,
    signals: list[dict],
    *,
    trace_id: str | None,
    held_reason: str | None = None,
    today: str | None = None,
) -> str:
    """Publish this run to the dashboard. Returns what happened; never raises.

    "published", "held" (the alert fired, so only the reason is recorded),
    "skipped" (not configured), or "failed" (see the [publish] log).
    """
    token = os.environ.get("SITE_GITHUB_TOKEN", "").strip()
    repo = os.environ.get("SITE_REPO", "").strip()
    branch = os.environ.get("SITE_BRANCH", "site").strip() or "site"
    if not token or not repo:
        _log("skipped: no dashboard configured (set SITE_GITHUB_TOKEN and SITE_REPO)")
        return "skipped"

    day = today or datetime.now(UTC).date().isoformat()
    feedback = None if held_reason else feedback_links(trace_id)
    record = run_record(report, signals, day=day, trace_id=trace_id, held_reason=held_reason,
                        feedback=feedback)
    outcome = "held" if held_reason else "published"
    try:
        _, run_sha = _read(repo, branch, f"data/runs/{day}.json", token)
        _write(repo, branch, f"data/runs/{day}.json", token, record, run_sha,
               f"data: {outcome} run {day}")
        index, index_sha = _read(repo, branch, INDEX_PATH, token)
        index = merge_index(index, record)
        pending = pending_traces(index)
        readers = _langsmith_reader(pending)
        filled = fill_costs(index, *readers) if readers is not None else 0
        _write(repo, branch, INDEX_PATH, token, index, index_sha, f"data: index for {day}")
    except Exception as exc:  # noqa: BLE001 - publishing must not cost the run
        _log(f"failed: {type(exc).__name__} writing to {repo}@{branch}")
        return "failed"
    links = "" if held_reason else f" {'with' if feedback else 'without'} reader feedback links"
    _log(f"{outcome}: {day} to {repo}@{branch}{links}; cost filled for {filled} of "
         f"{len(pending)} week(s) still missing it")
    return outcome


# --- the watch list (heartbeat) ---------------------------------------------------

WATCHING_PATH = "data/watching.json"


def publish_watching(payload: dict) -> str:
    """Write the heartbeat's watch list to the dashboard. Returns what happened; never raises.

    Only ``data/watching.json`` changes. "published", "skipped" (not configured),
    or "failed" (see the [publish] log).
    """
    token = os.environ.get("SITE_GITHUB_TOKEN", "").strip()
    repo = os.environ.get("SITE_REPO", "").strip()
    branch = os.environ.get("SITE_BRANCH", "site").strip() or "site"
    if not token or not repo:
        _log("skipped: no dashboard configured (set SITE_GITHUB_TOKEN and SITE_REPO)")
        return "skipped"
    try:
        _, sha = _read(repo, branch, WATCHING_PATH, token)
        _write(repo, branch, WATCHING_PATH, token, payload, sha,
               f"data: watch list {payload.get('updated', '')[:10]}")
    except Exception as exc:  # noqa: BLE001 - the dashboard must not cost the heartbeat
        _log(f"failed: {type(exc).__name__} writing the watch list to {repo}@{branch}")
        return "failed"
    _log(f"published: watch list to {repo}@{branch}")
    return "published"


# --- the same-day fill (scheduled job) -------------------------------------------


def fill_pending_costs(project: str) -> str:
    """Fill cost and run time for the weeks still missing them. Returns what it did.

    Run by a scheduled job a few hours after the Monday run, once that run's trace
    has ended, so the latest week shows its cost and run time the same day rather
    than when the next run publishes. It changes only ``data/index.json`` on the
    site branch, and only the weeks still missing a cost. A trace that has not
    ended yet is left for the next attempt.

    Unlike ``publish_run`` this raises when it is not configured, when GitHub
    fails, or when the traces cannot be read, so the job fails where it is seen.
    """
    token = os.environ.get("SITE_GITHUB_TOKEN", "").strip()
    repo = os.environ.get("SITE_REPO", "").strip()
    branch = os.environ.get("SITE_BRANCH", "site").strip() or "site"
    if not token or not repo:
        raise RuntimeError("set SITE_GITHUB_TOKEN and SITE_REPO")
    index, sha = _read(repo, branch, INDEX_PATH, token)
    if not index:
        return f"nothing to fill: no {INDEX_PATH} on {repo}@{branch}"
    pending = pending_traces(index)
    if not pending:
        return "nothing to fill: every week has its cost"
    readers = _langsmith_reader(pending, project)
    if readers is None:
        raise RuntimeError(f"could not read traces from the tracing project {project!r}")
    filled = fill_costs(index, *readers)
    if filled:
        index["updated"] = datetime.now(UTC).isoformat(timespec="seconds")
        _write(repo, branch, INDEX_PATH, token, index, sha, "data: cost and run time")
    return f"cost filled for {filled} of {len(pending)} week(s) missing it"


def main() -> int:
    """``python -m throughline.publish``: the scheduled same-day fill."""
    project = os.environ.get("LANGSMITH_PROJECT", "").strip()
    if not project:
        _log("failed: set LANGSMITH_PROJECT to the tracing project's name")
        return 1
    try:
        _log(fill_pending_costs(project))
    except Exception as exc:  # noqa: BLE001 - report it and fail the job
        _log(f"failed: {type(exc).__name__}: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
