"""A short plain-text post that points readers to the week's report.

Built in code from the structure the editor already writes (an H1 title, a lede
paragraph, one H2 per topic, then Sources), so it costs no model call. It keeps
the title, the lede's first sentence, the numbered headlines, and a link to the
dashboard, with markdown, citation markers, and topic tags removed, so it can
be pasted into a social post or a message as it is.
"""

from __future__ import annotations

import os
import re
from datetime import date

_H1 = re.compile(r"^#\s+(.+)$", re.MULTILINE)
_H2 = re.compile(r"^##\s+(.+)$", re.MULTILINE)
_SOURCES = re.compile(r"^sources\b", re.IGNORECASE)
_TAG = re.compile(r"\s*\((?:new|developing)\)\s*$", re.IGNORECASE)
_CITATIONS = re.compile(r"\s*(?:\[\d+\])+")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]+\)")
# Emphasis markers only at word edges, so snake_case names and URLs keep theirs.
_EMPHASIS = re.compile(r"(?<!\w)(\*\*|__|\*|_)(\S(?:.*?\S)?)\1(?!\w)")
# A sentence ends at . ! or ? followed by a space and a capital letter or digit,
# so "$69 billion" and "U.S." in the middle of a sentence do not end it early.
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"'])")
# The longest first sentence kept whole; a longer one is cut at a word boundary.
MAX_LEDE_CHARS = 280


def site_url() -> str | None:
    """The dashboard's address: ``SITE_URL`` if set, else the GitHub Pages address
    of ``SITE_REPO`` (``owner/name``). None when neither is set."""
    explicit = os.environ.get("SITE_URL", "").strip()
    if explicit:
        return explicit
    repo = os.environ.get("SITE_REPO", "").strip()
    owner, _, name = repo.partition("/")
    if not owner or not name:
        return None
    return f"https://{owner.lower()}.github.io/{name}/"


def _plain(text: str) -> str:
    """Markdown to plain text: no citation markers, links, emphasis, or em dashes."""
    text = _CITATIONS.sub("", text)
    text = _LINK.sub(r"\1", text)
    # Emphasis can nest (bold inside an italic lede), so strip until none is left.
    for _ in range(3):
        stripped = _EMPHASIS.sub(r"\2", text)
        if stripped == text:
            break
        text = stripped
    return re.sub(r"\s+", " ", text).strip()


def _no_dashes(text: str) -> str:
    """Em dashes (spaced or not) and spaced en dashes become commas; an en dash in
    a range such as 2026–2027 stays."""
    return re.sub(r"\s*—\s*|\s+–\s+", ", ", text)


def _first_sentence(text: str) -> str:
    """The lede's first sentence. A long one ends at the first colon, semicolon,
    or dash that leaves a full clause (60 characters or more), else it is cut at a
    word boundary."""
    sentence = _SENTENCE_END.split(text, maxsplit=1)[0].strip()
    if len(sentence) <= MAX_LEDE_CHARS:
        return _no_dashes(sentence)
    for match in re.finditer(r"[:;]\s|\s*—\s*|\s+–\s+", sentence):
        clause = sentence[: match.start()].strip()
        if len(clause) > MAX_LEDE_CHARS:
            break
        if len(clause) >= 60:
            return f"{_no_dashes(clause)}."
    cut = _no_dashes(sentence)[:MAX_LEDE_CHARS].rsplit(" ", 1)[0].rstrip(",;:")
    return f"{cut}…"


def teaser(report: str, url: str | None = None, day: str | None = None) -> str | None:
    """The teaser for one report, or None when the report has no topic headings.

    ``day`` is the run's ISO date. The title is built from it, because the
    editor writes the date in its own title in more than one format.

    Pure, so it is testable without Slack or GitHub.
    """
    headlines = [
        _no_dashes(_plain(_TAG.sub("", h))) for h in _H2.findall(report) if not _SOURCES.match(h.strip())
    ]
    if not headlines:
        return None

    title_match = _H1.search(report)
    if day:
        d = date.fromisoformat(day)
        title = f"Throughline · This Week in AI · {d.day} {d:%B %Y}"
    elif title_match:
        title = re.sub(r"\s+[—–]\s+", " · ", title_match.group(1).strip())
    else:
        title = "Throughline · This Week in AI"
    after_title = report[title_match.end() :] if title_match else report
    first_h2 = _H2.search(after_title)
    lede = _plain(after_title[: first_h2.start()] if first_h2 else after_title)

    parts = [title]
    if lede:
        parts.append(_first_sentence(lede))
    parts.append("\n".join(f"{n}. {h}" for n, h in enumerate(headlines, start=1)))
    if url:
        parts.append(f"Full report and sources at {url}")
    return "\n\n".join(parts)
