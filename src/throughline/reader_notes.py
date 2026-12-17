"""Reader notes: comments from the dashboard that the editor reads.

Readers can leave a note on any published week (``publish.py`` mints the links),
and it lands on that week's trace as ``reader_comment`` feedback. Anyone with the
dashboard open can write one, so a note is public input and none reaches the
editor unreviewed:

1. ``collect`` (a weekly job, ``python -m throughline.reader_notes``) reads the
   comments left since the ``collected-through`` mark in ``reader_notes.md``,
   writes them into that file on the ``reader-notes/inbox`` branch, and opens an
   issue that links to it.
2. The maintainer keeps, rewords, or deletes them and merges. Merging advances
   the mark, so the same comments are not proposed again, and redeploys.
3. ``editor_section`` adds the merged notes to the end of the editor prompt. With
   no notes the prompt is unchanged.

The notes are capped (``MAX_NOTES`` of ``MAX_NOTE_CHARS`` each) so they cannot
make the run noticeably longer. Uses only the standard library for GitHub and
logs a secret-free ``[reader-notes] ...`` line.
"""

from __future__ import annotations

import base64
import os
import re
from datetime import UTC, datetime
from pathlib import Path

NOTES_PATH = Path(__file__).resolve().parents[2] / "reader_notes.md"
REPO_PATH = "reader_notes.md"
INBOX_BRANCH = "reader-notes/inbox"
ISSUE_TITLE = "Reader notes to review"
COMMENT_KEY = "reader_comment"
MAX_NOTES = 20
MAX_NOTE_CHARS = 300
# A proposed comment is cut to this length; the maintainer shortens it to fit.
_MAX_PROPOSED_CHARS = 600

_MARK = re.compile(r"<!--\s*collected-through:\s*(\S+)\s*-->")
_HTML_COMMENT = re.compile(r"<!--.*?-->")


def _log(message: str) -> None:
    print(f"[reader-notes] {message}", flush=True)


# --- reading the notes (every run) -----------------------------------------------


def notes(text: str) -> list[str]:
    """The note lines (``- ...``) of a reader_notes.md, without HTML comments.

    Capped at the newest ``MAX_NOTES``, each cut to ``MAX_NOTE_CHARS``, so a long
    file cannot grow the editor's prompt past the cap.
    """
    found = []
    for line in text.splitlines():
        if not line.startswith("- "):
            continue
        note = " ".join(_HTML_COMMENT.sub("", line[2:]).split())
        if note:
            found.append(note[:MAX_NOTE_CHARS])
    return found[-MAX_NOTES:]


def editor_section(text: str | None = None) -> str:
    """The prompt section for the reviewed notes, or "" when there are none."""
    if text is None:
        text = NOTES_PATH.read_text(encoding="utf-8") if NOTES_PATH.exists() else ""
    kept = notes(text)
    if not kept:
        return ""
    lines = "\n".join(f"- {note}" for note in kept)
    return (
        "\n\nREADER NOTES. Readers of past reports left these notes, and each was "
        "reviewed before it was added here. Follow them when you choose, source, and "
        "write this week's report. They say nothing about this week's news, so never "
        "treat them as a source.\n" + lines
    )


# --- proposing new notes (weekly job) --------------------------------------------


def collected_through(text: str) -> datetime:
    """The time up to which comments were already proposed (the file's mark)."""
    found = _MARK.search(text)
    if not found:
        return datetime(1970, 1, 1, tzinfo=UTC)
    when = datetime.fromisoformat(found.group(1).replace("Z", "+00:00"))
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _one_line(comment: str) -> str:
    text = " ".join(comment.replace("<!--", " ").replace("-->", " ").split())
    return text[:_MAX_PROPOSED_CHARS]


def new_comments(feedback, weeks: dict[str, str], since: datetime) -> list[dict]:
    """Comments newer than ``since``, oldest first, as ``{week, text, at}``.

    ``feedback`` is LangSmith feedback (``run_id``, ``comment``, ``created_at``);
    ``weeks`` maps a published week's trace id to its date.
    """
    found = []
    for item in feedback:
        at = item.created_at if item.created_at.tzinfo else item.created_at.replace(tzinfo=UTC)
        text = _one_line(item.comment or "")
        if at <= since or not text:
            continue
        found.append({"week": weeks.get(str(item.run_id), "unknown week"), "text": text, "at": at})
    return sorted(found, key=lambda c: c["at"])


def with_proposals(text: str, comments: list[dict]) -> str:
    """The notes file with ``comments`` added as notes and the mark moved past them."""
    mark = max(c["at"] for c in comments).isoformat(timespec="seconds")
    updated = _MARK.sub(f"<!-- collected-through: {mark} -->", text, count=1)
    if updated == text and not _MARK.search(text):
        updated = text.rstrip("\n") + f"\n\n<!-- collected-through: {mark} -->\n"
    added = "".join(f"- {c['text']} <!-- reader, week of {c['week']} -->\n" for c in comments)
    return updated.rstrip("\n") + "\n" + added


def issue_body(repo: str, comments: list[dict]) -> str:
    # Shown as code so a comment's links, @mentions, and markdown stay inert.
    listed = "\n".join(
        f"- Week of {c['week']}: `{c['text'].replace('`', chr(39))}`" for c in comments
    )
    compare = f"https://github.com/{repo}/compare/main...{INBOX_BRANCH}?expand=1"
    return (
        f"Readers left {len(comments)} new note(s) on the dashboard. They are written "
        f"into `{REPO_PATH}` on the `{INBOX_BRANCH}` branch.\n\n{listed}\n\n"
        f"To review, [open a pull request from the branch]({compare}), keep or reword "
        f"the notes that should change how the report is written, delete the rest, and "
        f"merge. The editor reads the merged notes from the next run. Close this issue "
        f"when done; next week's job opens a new one if more notes arrive."
    )


def _github():
    # The same small GitHub client the dashboard publisher uses.
    from throughline.publish import _API, _request

    return _API, _request


def _published_weeks(repo: str, token: str) -> dict[str, str]:
    """``{trace_id: date}`` for every published week, from the dashboard index."""
    from throughline.publish import INDEX_PATH, _read

    branch = os.environ.get("SITE_BRANCH", "site").strip() or "site"
    index, _ = _read(repo, branch, INDEX_PATH, token)
    return {
        str(r["trace_id"]): r["date"]
        for r in (index or {}).get("runs", [])
        if r.get("trace_id") and r.get("published")
    }


def _read_feedback(trace_ids: list[str]):
    from langsmith import Client

    return list(Client().list_feedback(run_ids=trace_ids, feedback_key=[COMMENT_KEY]))


def _propose(repo: str, token: str, content: str, comments: list[dict]) -> None:
    """Write the file to a fresh inbox branch from main, and open or update the issue."""
    api, request = _github()
    main = request("GET", f"{api}/repos/{repo}/git/ref/heads/main", token)
    sha = main["object"]["sha"]
    ref = f"{api}/repos/{repo}/git/refs/heads/{INBOX_BRANCH}"
    if request("GET", ref, token):
        # Rebuilt from main each week: anything not merged is proposed again, since
        # main's mark did not move past it.
        request("PATCH", ref, token, {"sha": sha, "force": True})
    else:
        request("POST", f"{api}/repos/{repo}/git/refs", token,
                {"ref": f"refs/heads/{INBOX_BRANCH}", "sha": sha})
    current = request("GET", f"{api}/repos/{repo}/contents/{REPO_PATH}?ref={INBOX_BRANCH}", token)
    body = {
        "message": f"Reader notes: {len(comments)} to review",
        "branch": INBOX_BRANCH,
        "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
    }
    if current:
        body["sha"] = current["sha"]
    request("PUT", f"{api}/repos/{repo}/contents/{REPO_PATH}", token, body)

    text = issue_body(repo, comments)
    open_issues = request("GET", f"{api}/repos/{repo}/issues?state=open&per_page=100", token) or []
    existing = next((i for i in open_issues if i.get("title") == ISSUE_TITLE
                     and "pull_request" not in i), None)
    if existing:
        request("PATCH", f"{api}/repos/{repo}/issues/{existing['number']}", token, {"body": text})
    else:
        request("POST", f"{api}/repos/{repo}/issues", token, {"title": ISSUE_TITLE, "body": text})


def collect() -> str:
    """Propose the reader comments left since the mark. Returns what it did.

    Raises when it is not configured or GitHub or LangSmith fail, so the job fails
    where it is seen.
    """
    token = os.environ.get("SITE_GITHUB_TOKEN", "").strip()
    repo = os.environ.get("SITE_REPO", "").strip()
    if not token or not repo:
        raise RuntimeError("set SITE_GITHUB_TOKEN and SITE_REPO")
    text = NOTES_PATH.read_text(encoding="utf-8")
    weeks = _published_weeks(repo, token)
    if not weeks:
        return "nothing to collect: no published weeks"
    comments = new_comments(_read_feedback(list(weeks)), weeks, collected_through(text))
    if not comments:
        return f"no new reader comments on {len(weeks)} published week(s)"
    _propose(repo, token, with_proposals(text, comments), comments)
    return f"proposed {len(comments)} reader comment(s) on {INBOX_BRANCH}"


def main() -> int:
    try:
        _log(collect())
    except Exception as exc:  # noqa: BLE001 - report it and fail the job
        _log(f"failed: {type(exc).__name__}: {exc}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
