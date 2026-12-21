"""Throughline's standing goal, read by every path that writes to the reader.

The goal lives in ``goal.md`` at the repo root, under its ``## Goal`` heading.
It is edited by hand and merged by pull request, never written by the agent, so
a change to what Throughline works toward is always reviewed.

Three paths read it: the editor (weekly report), the heartbeat check (mid-week
note), and the ask agent (answers in Slack). Each adds ``section()`` to its
system prompt. The text is capped at ``MAX_CHARS`` so it cannot make the Monday
run noticeably longer, and with no file or an empty section the prompts are
unchanged. Reader ratings (``ratings.py``) measure it.
"""

from __future__ import annotations

import re
from pathlib import Path

GOAL_PATH = Path(__file__).resolve().parents[2] / "goal.md"
MAX_CHARS = 1200

_HEADING = re.compile(r"^##\s+Goal\s*$", re.MULTILINE)
_NEXT_HEADING = re.compile(r"^#{1,2}\s", re.MULTILINE)
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


def text(raw: str | None = None) -> str:
    """The goal: the ``## Goal`` section of goal.md, without comments, capped."""
    if raw is None:
        raw = GOAL_PATH.read_text(encoding="utf-8") if GOAL_PATH.exists() else ""
    start = _HEADING.search(raw)
    if not start:
        return ""
    body = raw[start.end():]
    end = _NEXT_HEADING.search(body)
    body = _HTML_COMMENT.sub("", body[: end.start()] if end else body).strip()
    return body[:MAX_CHARS].rstrip()


def section(raw: str | None = None) -> str:
    """The prompt section for the goal, or "" when there is none."""
    goal = text(raw)
    if not goal:
        return ""
    return "STANDING GOAL. Everything you produce is one output of this goal:\n" + goal
