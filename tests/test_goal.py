"""The standing goal: read from goal.md and added to every prompt that writes to the reader."""

from datetime import date

from throughline import ask, goal, watchlist
from throughline.agent import EDITOR_PROMPT

SAMPLE = """# Goal

Intro that the prompts never see.

## Goal

<!-- a maintainer's comment -->
Keep the reader current.

- One line.

## Later section

Not part of the goal.
"""


def test_text_is_the_goal_section_only():
    assert goal.text(SAMPLE) == "Keep the reader current.\n\n- One line."


def test_no_goal_section_means_no_prompt_section():
    assert goal.text("# Goal\n\nNo section here.") == ""
    assert goal.section("") == ""


def test_text_is_capped():
    raw = "## Goal\n\n" + "x" * (goal.MAX_CHARS + 500)
    assert len(goal.text(raw)) == goal.MAX_CHARS


def test_the_real_goal_fits_under_the_cap():
    raw = goal.GOAL_PATH.read_text(encoding="utf-8")
    body = raw.split("## Goal", 1)[1].strip()
    assert goal.text()
    assert len(body) <= goal.MAX_CHARS


def test_editor_reads_the_goal_before_the_source_standard():
    section = goal.section()
    assert section in EDITOR_PROMPT
    assert EDITOR_PROMPT.index(section) < EDITOR_PROMPT.index("SOURCE STANDARD")


def test_heartbeat_reads_the_goal_and_keeps_its_rules(monkeypatch):
    prompt = watchlist.instructions()
    assert prompt.startswith(goal.section())
    assert "never lowers" in prompt
    assert prompt.endswith(watchlist.INSTRUCTIONS)
    monkeypatch.setattr(goal, "GOAL_PATH", goal.GOAL_PATH.with_name("missing-goal.md"))
    assert watchlist.instructions() == watchlist.INSTRUCTIONS


def test_ask_reads_the_goal():
    prompt = ask.INSTRUCTIONS.format(
        today=date(2026, 12, 21).isoformat(), memory="(no earlier coverage)", goal=goal.section()
    )
    assert goal.section() in prompt
    assert prompt.index(goal.section()) < prompt.index("Throughline's memory (its storylines")
