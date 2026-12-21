"""Score every production run and attach the scores to its trace.

Nobody watches the Monday run. Whatever it produces has already been delivered by
the time anyone looks, so the run has to say how it went — not just that it
finished. A run that finishes is not the same as a run that worked: it can lose
half its searches, skip every topic, publish an uncited report, or quietly stop
archiving sources, and still exit "successfully".

So each finished run scores itself and writes the scores to its own LangSmith
trace as feedback. Two families:

* **Report quality** — the reference-free scorers the golden set already uses
  offline (`throughline.scoring`). The same functions grade the frozen golden set
  in CI and the live report here, so a CI regression and a production regression
  are directly comparable.
* **Run health** — what the report alone cannot show: whether a report was
  produced at all, how many topics survived, whether searches failed, whether
  sources were archived, what the verifier flagged, and whether delivery landed.

Everything is derived from the finished run's state, so there is no extra model
call beyond the optional voice judge. Scoring is best-effort and never raises:
a monitoring failure must not cost the report.

Reading the scores: in LangSmith, the tracing project's runs carry these as
feedback keys, chartable over time. The ones worth acting on are
`report_produced`, `search_available`, `source_archive_ok`, `citation_integrity`,
and `delivery_ok`; the counts (`search_failures`, `subagent_failures`,
`verification_flags`) are worth watching for anything above zero, and
`claims_corroborated` is the share of checked claims with a primary source or two
independent ones.

Scores on a trace are passive: three runs recorded `report_produced = 0` and
nobody looked. So `alert_text` turns a failing signal into a short Slack message
for the run to post itself.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date

from throughline.config import MEMORY_PREFIX
from throughline.quarantine import FAILURES_DIR, RESEARCH_ROOT, SOURCES_DIR
from throughline.schemas import PUBLISHABLE
from throughline.scoring import (
    score_citation_integrity,
    score_dedup,
    score_groundedness,
    score_press_release_path,
    score_source_quality,
    score_source_recency,
    score_voice,
)

logger = logging.getLogger("throughline.monitoring")

COVERAGE_PATH = MEMORY_PREFIX + "coverage.md"
# "Produced" means a report exists and has the shape of one: a title and at least
# one topic section. It deliberately does NOT mean "substantial" — a genuinely
# quiet week is allowed to be short, and thinness is what topic_count and
# source_count are for. The length floor only rules out a stub, e.g. a heading
# above an apology, which would otherwise score well on every quality dimension
# precisely because there is nothing there to be wrong.
_MIN_REPORT_CHARS = 200
_TITLE = re.compile(r"^#\s+\S", re.MULTILINE)
_TOPIC_HEADING = re.compile(r"^##\s+(?!Sources\b)(.+)$", re.MULTILINE)
_URL = re.compile(r"https?://[^\s)\]]+")


class Signal(dict):
    """One feedback entry: {"key", "score", "comment"}."""

    def __init__(self, key: str, score: float, comment: str):
        super().__init__(key=key, score=float(score), comment=comment)


# --- reading the finished run ----------------------------------------------


def _file_text(files: dict | None, path: str) -> str:
    entry = (files or {}).get(path)
    if not entry:
        return ""
    body = entry.get("content", "") if isinstance(entry, dict) else entry
    return "\n".join(body) if isinstance(body, list) else (body or "")


def _count_archive(files: dict | None, directory: str) -> int:
    """How many archived search files sit under any topic's `directory`."""
    marker = f"/{directory}/"
    return sum(
        1
        for path in (files or {})
        if path.startswith(f"{RESEARCH_ROOT}/") and marker in path
    )


def _task_results(messages: list | None) -> tuple[list[dict], int]:
    """Parsed subagent replies, plus the number of delegations that failed.

    Subagents reply with typed JSON now (see `schemas.py`), so a verdict can be
    read rather than inferred from prose. Anything that does not parse is counted
    as a failed delegation rather than silently ignored.
    """
    parsed: list[dict] = []
    failures = 0
    for message in messages or []:
        name = message.get("name") if isinstance(message, dict) else getattr(message, "name", None)
        kind = message.get("type") if isinstance(message, dict) else getattr(message, "type", None)
        if kind != "tool" or name != "task":
            continue
        status = (
            message.get("status") if isinstance(message, dict) else getattr(message, "status", None)
        )
        content = (
            message.get("content") if isinstance(message, dict) else getattr(message, "content", "")
        )
        if not isinstance(content, str):
            content = str(content)
        if status == "error":
            failures += 1
            continue
        try:
            obj = json.loads(content)
        except json.JSONDecodeError:
            failures += 1
            continue
        if isinstance(obj, dict):
            parsed.append(obj)
        else:
            failures += 1
    return parsed, failures


def _last_checks(results: list[dict]) -> dict[str, list[dict]]:
    """The verifier's claim grades from its LAST check of each topic.

    A flagged topic is re-researched and checked again, so only the final check
    describes what the editor had to work with. Verifier replies are the ones
    carrying `claims`; later replies replace earlier ones for the same topic.
    """
    last: dict[str, list[dict]] = {}
    for result in results:
        claims = result.get("claims")
        if isinstance(claims, list):
            last[str(result.get("topic", ""))] = [c for c in claims if isinstance(c, dict)]
    return last


# --- the signals ------------------------------------------------------------


def _corroboration_signal(results: list[dict]) -> Signal | None:
    """Share of checked claims backed by a primary source or two independent ones.

    Measured per claim, not per site, so it cannot be raised by trusting more
    websites. It is the state at each topic's last check, before the editor drops
    what still failed, so it describes how well the research held up. None when
    no claims were checked, rather than a misleading score.
    """
    claims = [c for checks in _last_checks(results).values() for c in checks]
    if not claims:
        return None
    levels = [str(c.get("support", "")).upper() for c in claims]
    backed = sum(level in PUBLISHABLE for level in levels)
    single = levels.count("SINGLE_SOURCE")
    unsupported = levels.count("UNSUPPORTED")
    return Signal(
        "claims_corroborated",
        round(backed / len(claims), 3),
        f"{backed} of {len(claims)} checked claim(s) backed by a primary source or "
        f"two independent sources; {single} single-source, {unsupported} unsupported "
        "at the last check",
    )



def report_signals(report: str, coverage: str) -> list[Signal]:
    """Quality of the finished report, via the golden set's own evaluators."""
    if not report.strip():
        return []
    checks = (
        ("source_quality", score_source_quality(report)),
        ("press_release_path", score_press_release_path(report)),
        ("source_recency", score_source_recency(report)),
        ("groundedness", score_groundedness(report)),
        ("citation_integrity", score_citation_integrity(report)),
        ("voice", score_voice(report)),
        ("dedup", score_dedup(report, coverage)),
    )
    return [Signal(key, score, comment) for key, (score, comment) in checks]


def health_signals(
    files: dict | None,
    messages: list | None,
    delivered: bool | None,
    *,
    search_outage: str | None = None,
) -> list[Signal]:
    """What the report cannot tell you: did the machinery actually work?"""
    report = _file_text(files, "/output/report.md")
    archived = _count_archive(files, SOURCES_DIR)
    failed_searches = _count_archive(files, FAILURES_DIR)
    results, subagent_failures = _task_results(messages)

    topics = len(_TOPIC_HEADING.findall(report))
    sources = len({u.rstrip(".,);]") for u in _URL.findall(report)})
    produced = (
        len(report.strip()) >= _MIN_REPORT_CHARS
        and bool(_TITLE.search(report))
        and topics >= 1
    )

    verdicts = [str(r.get("verdict", "")).upper() for r in results]
    kept = verdicts.count("KEEP")
    skipped = verdicts.count("SKIP")
    flags = verdicts.count("FLAG")
    revise = verdicts.count("REVISE")

    signals = [
        Signal(
            "report_produced",
            1.0 if produced else 0.0,
            f"{len(report)} chars, {topics} topic section(s)"
            if produced
            else f"no usable report ({len(report)} chars, {topics} topic section(s))",
        ),
        Signal("topic_count", topics, f"{topics} topic section(s) in the report"),
        Signal("source_count", sources, f"{sources} distinct source(s) cited"),
        Signal(
            "search_available",
            0.0 if search_outage else 1.0,
            f"search refused for the rest of the run ({search_outage})"
            if search_outage
            else "search available for the whole run",
        ),
        # Zero archived sources WHILE research happened means the quarantine
        # stopped working and the verifier has been checking nothing. Zero with no
        # research at all is just a run that did none, and zero because every
        # search failed is a search problem (the quarantine archived the
        # failures, so it was working). The comment has to tell these apart: an
        # alarming line on a healthy archive sends someone chasing a problem
        # that isn't there.
        Signal(
            "source_archive_ok",
            0.0 if (results and archived == 0 and failed_searches == 0) else 1.0,
            f"{archived} search result(s) archived"
            if archived
            else (
                "nothing archived because every search failed"
                if failed_searches
                else "NO sources archived — the verifier had no evidence to check"
                if results
                else "no research in this run, so nothing to archive"
            ),
        ),
        Signal(
            "search_failures",
            failed_searches,
            f"{failed_searches} search(es) failed and were not archived as evidence"
            if failed_searches
            else "no failed searches",
        ),
        Signal(
            "subagent_failures",
            subagent_failures,
            f"{subagent_failures} delegation(s) failed or returned unreadable output"
            if subagent_failures
            else "every delegation returned a readable result",
        ),
        Signal(
            "topics_kept",
            kept,
            f"{kept} kept, {skipped} skipped by the quality gate",
        ),
        Signal(
            "verification_flags",
            flags,
            f"{flags} topic(s) flagged for unsupported claims"
            if flags
            else "no citation flags",
        ),
        Signal(
            "final_pass_revisions",
            revise,
            f"final-pass reviewer asked for revision {revise} time(s)"
            if revise
            else "final pass approved without revision",
        ),
    ]
    corroboration = _corroboration_signal(results)
    if corroboration is not None:
        signals.append(corroboration)
    if delivered is not None:
        signals.append(
            Signal(
                "delivery_ok",
                1.0 if delivered else 0.0,
                "report delivered" if delivered else "report NOT delivered (see [delivery] log)",
            )
        )
    return signals


def spend_signals(spend: object | None) -> list[Signal]:
    """What the run cost and whether it stayed in budget (see budget.py)."""
    if spend is None:
        return []
    from throughline.config import RUN_USD

    cost = float(getattr(spend, "cost_usd", 0.0))
    calls = int(getattr(spend, "calls", 0))
    capped = list(getattr(spend, "capped", []))
    blocked = str(getattr(spend, "blocked", "") or "")
    return [
        Signal(
            "gateway_open",
            0.0 if blocked else 1.0,
            f"the LLM Gateway stopped the run's model calls ({blocked})"
            if blocked
            else "no model call was blocked by the LLM Gateway",
        ),
        Signal("run_cost_usd", round(cost, 2), f"${cost:.2f} over {calls} model call(s)"),
        Signal(
            "within_budget",
            0.0 if cost > RUN_USD else 1.0,
            f"run cost ${cost:.2f}, over the ${RUN_USD:.2f} budget"
            if cost > RUN_USD
            else f"run cost ${cost:.2f}, within the ${RUN_USD:.2f} budget",
        ),
        Signal(
            "tasks_capped",
            len(capped),
            f"{len(capped)} task(s) reached the model call budget ({', '.join(capped)})"
            if capped
            else "no task reached the model call budget",
        ),
    ]


def run_signals(
    state: dict | None,
    report: str,
    *,
    delivered: bool | None = None,
    search_outage: str | None = None,
    spend: object | None = None,
) -> list[Signal]:
    """Every signal for one finished run."""
    state = state or {}
    files = state.get("files")
    coverage = _file_text(files, COVERAGE_PATH)
    return [
        *health_signals(files, state.get("messages"), delivered, search_outage=search_outage),
        *report_signals(report, coverage),
        *spend_signals(spend),
    ]


# --- telling someone --------------------------------------------------------

# The signals that mean the week did not land, or landed broken. The rest are
# counts worth charting, not reasons to interrupt anyone.
ALERT_KEYS = (
    "report_produced",
    "search_available",
    "source_archive_ok",
    "citation_integrity",
    "delivery_ok",
    "gateway_open",
)
# Counts that help explain an alert when they are above zero.
_CONTEXT_KEYS = ("search_failures", "subagent_failures")
# Spend worth a person's look, but no reason to hold the report back: the report
# is fine, the cost is what went wrong. So these alert without holding the week.
_SPEND_KEY = "within_budget"
_SPEND_CONTEXT_KEYS = ("tasks_capped",)


def alert_reason(signals: list[Signal]) -> str | None:
    """What went wrong, in plain lines, or None when nothing needs a person.

    Pure, so it is testable without Slack. Built from the signals' own comments,
    so the alert, the dashboard's held-week note, and the trace cannot disagree
    about what happened.
    """
    by_key = {s["key"]: s for s in signals}
    failing = [by_key[k] for k in ALERT_KEYS if k in by_key and by_key[k]["score"] < 1.0]
    if not failing:
        return None
    produced = "report_produced" in by_key and by_key["report_produced"]["score"] >= 1.0
    lines = [
        "This week's run needs a look." if produced else "No report this week.",
        *(f"• {s['comment']}" for s in failing),
        *(
            f"• {by_key[k]['comment']}"
            for k in _CONTEXT_KEYS
            if k in by_key and by_key[k]["score"] > 0
        ),
    ]
    return "\n".join(lines)


def spend_reason(signals: list[Signal]) -> str | None:
    """Plain lines when the run went over its cost budget, else None."""
    by_key = {s["key"]: s for s in signals}
    over = by_key.get(_SPEND_KEY)
    if over is None or over["score"] >= 1.0:
        return None
    return "\n".join(
        [
            f"• {over['comment']}",
            *(
                f"• {by_key[k]['comment']}"
                for k in _SPEND_CONTEXT_KEYS
                if k in by_key and by_key[k]["score"] > 0
            ),
        ]
    )


def alert_text(signals: list[Signal], today: date | None = None) -> str | None:
    """A short Slack message when the run needs a person to look, else None.

    Two reasons to look: something on ``ALERT_KEYS`` failed (the week is held
    back), or the run went over its cost budget (the report still publishes).
    """
    reason = alert_reason(signals)
    spend = spend_reason(signals)
    if reason is None and spend is None:
        return None
    if reason is None:
        reason = "This week's run went over its cost budget.\n" + spend
    elif spend is not None:
        reason = f"{reason}\n{spend}"
    return "\n".join(
        [
            f"*Throughline run alert · {(today or date.today()).isoformat()}*",
            reason,
            "The full scores are on this run's trace.",
        ]
    )


# --- attaching them to the trace -------------------------------------------


def _current_tree():
    """The current run tree, or None when the run is not being traced."""
    try:
        from langsmith.run_helpers import get_current_run_tree

        return get_current_run_tree()
    except Exception:  # noqa: BLE001 - tracing is optional, never fatal
        return None


def _current_run_id() -> str | None:
    """The trace's root run id, or None when the run is not being traced."""
    tree = _current_tree()
    if tree is None:
        return None
    return str(getattr(tree, "trace_id", None) or getattr(tree, "id", "")) or None


def _trace_project(client, tree) -> dict:
    """The trace's project, as feedback must name it.

    Run-level feedback now requires `session_id`, the id of the project that owns
    the run (docs.langchain.com/langsmith/smithdb-sdk-migration-feedback). It is
    the tree's project id when set, else the id of the project it is traced to.
    """
    if getattr(tree, "session_id", None):
        return {"session_id": tree.session_id}
    from langsmith import utils

    name = getattr(tree, "session_name", None) or utils.get_tracer_project()
    return {"session_id": client.read_project(project_name=name).id}


def record(
    state: dict | None,
    report: str,
    *,
    delivered: bool | None = None,
    search_outage: str | None = None,
    spend: object | None = None,
) -> list[Signal]:
    """Score the run and attach the scores to its trace. Never raises.

    Returns the signals so a caller (or a test) can see them even when there is
    no trace to write to, and logs a one-line summary either way so a local run
    and a deployed run are both readable from their logs.
    """
    try:
        signals = run_signals(
            state, report, delivered=delivered, search_outage=search_outage, spend=spend
        )
    except Exception as exc:  # noqa: BLE001 - monitoring must not cost the report
        logger.warning("scoring failed: %s", exc)
        print(f"[monitoring] scoring failed: {type(exc).__name__}: {exc}", flush=True)
        return []

    summary = ", ".join(f"{s['key']}={s['score']:g}" for s in signals)
    print(f"[monitoring] {summary}", flush=True)

    tree = _current_tree()
    run_id = _current_run_id()
    if run_id is None:
        return signals
    try:
        from langsmith import Client

        client = Client()
        project = _trace_project(client, tree)
        for signal in signals:
            client.create_feedback(
                run_id=run_id,
                trace_id=run_id,
                key=signal["key"],
                score=signal["score"],
                comment=signal["comment"],
                **project,
            )
    except Exception as exc:  # noqa: BLE001 - a trace write must not fail the run
        logger.warning("could not attach feedback: %s", exc)
        print(f"[monitoring] could not attach feedback: {type(exc).__name__}", flush=True)
    return signals
