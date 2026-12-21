"""Run checks: what the last reports' checks and readers found, kept in the ledger."""

from __future__ import annotations

import asyncio
from collections import Counter

from langgraph.store.memory import InMemoryStore

from throughline import dream, run_checks


def _run(day: str, trace: str, **scores) -> dict:
    return {"date": day, "published": True, "held_reason": None, "trace_id": trace, "scores": scores}


INDEX = {
    "runs": [
        _run("2026-12-21", "t21", verification_flags=1.0, tasks_capped=1.0),
        _run("2026-12-18", "t18", verification_flags=0.0, tasks_capped=0.0),
        {"date": "2026-12-14", "published": False, "held_reason": "search down", "trace_id": "t14", "scores": {}},
        _run("2026-12-07", "t07"),
        _run("2026-11-30", "t30"),
    ]
}


def test_the_last_four_weeks_newest_first() -> None:
    weeks = run_checks.recent_weeks(INDEX)
    assert [w["date"] for w in weeks] == ["2026-12-21", "2026-12-18", "2026-12-14", "2026-12-07"]


def test_a_week_line_says_what_each_source_found() -> None:
    week = INDEX["runs"][0]
    line = run_checks.week_line(week, Counter(contradiction=2, heading=1), [1.0, 0.0, 1.0])
    assert line == (
        "- 2026-12-21: The logic check flagged 1 heading that overstated its section and "
        "2 contradictions between sentences; 1 claim the verifier could not support; "
        "1 subagent stopped at its call budget; readers: 2 of 3 rated it useful."
    )


def test_an_unread_source_is_left_out_not_guessed() -> None:
    week = INDEX["runs"][1]
    assert run_checks.week_line(week, None, None) == "- 2026-12-18: Nothing recorded."
    assert run_checks.week_line(week, Counter(), []) == (
        "- 2026-12-18: The logic check flagged nothing; readers: no ratings."
    )


def test_a_held_week_says_no_report() -> None:
    assert run_checks.week_line(INDEX["runs"][2], None, None) == (
        "- 2026-12-14: no report was published (a run check failed)."
    )


def test_a_problem_in_two_weeks_is_named_as_a_pattern() -> None:
    weeks = run_checks.recent_weeks(INDEX)
    findings = {"2026-12-21": Counter(heading=1), "2026-12-18": Counter(heading=2, derived_figure=1)}
    lines = run_checks.section(weeks, findings, {"t21": [1.0]})
    assert lines[:3] == [
        run_checks.HEADING,
        run_checks.INTRO,
        "- In 2 of the last 2 reports the logic check flagged headings that overstated their section.",
    ]
    assert len(lines) == 3 + 4


def test_no_index_means_keep_what_is_there() -> None:
    assert run_checks.read_section(None) is None
    assert run_checks.section([], {}, None) == []


LEDGER = """# Throughline Coverage Ledger

## Run checks
Old intro.
- 2026-12-14: old line.

## Week of 2026-12-21
- Topic [NEW] — A line.
"""


def test_the_tidy_replaces_the_section_above_the_weeks() -> None:
    lines = [run_checks.HEADING, run_checks.INTRO, "- 2026-12-21: The logic check flagged nothing."]
    new, _ = asyncio.run(dream.atidy(LEDGER, lines))
    assert "old line" not in new
    assert new.index(run_checks.HEADING) < new.index("## Week of 2026-12-21")
    assert "- 2026-12-21: The logic check flagged nothing." in new
    # Read back, the section survives a second tidy that could not read the sources.
    again, _ = asyncio.run(dream.atidy(new, None))
    assert again == new


def test_the_tidy_keeps_the_section_when_the_sources_are_unreadable() -> None:
    new, _ = asyncio.run(dream.atidy(LEDGER, None))
    assert "- 2026-12-14: old line." in new


def test_the_dream_graph_writes_the_section(monkeypatch) -> None:
    store = InMemoryStore()
    store.put(dream.NAMESPACE, dream.KEY, {"content": LEDGER})
    monkeypatch.setattr(dream, "_read_checks", lambda: [run_checks.HEADING, run_checks.INTRO, "- 2026-12-21: x."])
    asyncio.run(dream.graph.builder.compile(store=store).ainvoke({}))
    content = store.get(dream.NAMESPACE, dream.KEY).value["content"]
    assert "- 2026-12-21: x." in content and "old line" not in content
    assert store.search(dream.BACKUP_NAMESPACE)  # the old ledger was backed up first
