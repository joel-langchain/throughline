"""Reader notes: reviewed comments the editor reads, and the weekly proposal job."""

from datetime import UTC, datetime
from types import SimpleNamespace

from throughline import reader_notes as rn

FILE = """# Reader notes

Intro text that mentions `- ` but is not a note.

<!-- collected-through: 2026-12-21T09:00:00+00:00 -->

## Notes
- Name the original source, not the aggregator. <!-- reader, week of 2026-12-21 -->
- Keep the lede to two sentences.
"""


def test_notes_are_the_dash_lines_without_comments():
    assert rn.notes(FILE) == [
        "Name the original source, not the aggregator.",
        "Keep the lede to two sentences.",
    ]


def test_notes_are_capped():
    many = "\n".join(f"- note {i} " + "x" * 400 for i in range(30))
    kept = rn.notes(many)
    assert len(kept) == rn.MAX_NOTES
    assert kept[0].startswith("note 10 ")
    assert all(len(n) == rn.MAX_NOTE_CHARS for n in kept)


def test_no_notes_leaves_the_prompt_unchanged():
    assert rn.editor_section("# Reader notes\n\n## Notes\n") == ""


def test_section_lists_the_notes():
    section = rn.editor_section(FILE)
    assert section.startswith("\n\nREADER NOTES.")
    assert "never treat them as a source" in section
    assert section.endswith("- Keep the lede to two sentences.")


def test_repo_file_is_within_the_caps():
    text = rn.NOTES_PATH.read_text(encoding="utf-8")
    lines = [line for line in text.splitlines() if line.startswith("- ")]
    assert len(lines) <= rn.MAX_NOTES
    assert all(len(rn.notes(line)[0]) < rn.MAX_NOTE_CHARS for line in lines)
    assert rn.collected_through(text).tzinfo is not None


def test_editor_prompt_carries_the_repo_notes():
    from throughline import agent

    assert agent.EDITOR_PROMPT.endswith(rn.editor_section())


def _fb(run_id, comment, at):
    return SimpleNamespace(run_id=run_id, comment=comment, created_at=at)


def test_new_comments_are_after_the_mark_and_oldest_first():
    since = datetime(2026, 12, 21, 9, tzinfo=UTC)
    feedback = [
        _fb("t2", "Second\nline  two", datetime(2026, 12, 23, tzinfo=UTC)),
        _fb("t1", "old", datetime(2026, 12, 20, tzinfo=UTC)),
        _fb("t1", "   ", datetime(2026, 12, 22, tzinfo=UTC)),
        _fb("t1", "First <!-- x -->", datetime(2026, 12, 22, tzinfo=UTC)),
    ]
    found = rn.new_comments(feedback, {"t1": "2026-12-21", "t2": "2026-12-28"}, since)
    assert [(c["week"], c["text"]) for c in found] == [
        ("2026-12-21", "First x"),
        ("2026-12-28", "Second line two"),
    ]


def test_naive_timestamps_count_as_utc():
    feedback = [_fb("t1", "note", datetime(2026, 12, 22))]
    assert rn.new_comments(feedback, {}, datetime(2026, 12, 21, tzinfo=UTC))[0]["week"] == "unknown week"


def test_proposals_move_the_mark_and_append_notes():
    comments = [{"week": "2026-12-28", "text": "Shorter please", "at": datetime(2026, 12, 29, 8, tzinfo=UTC)}]
    updated = rn.with_proposals(FILE, comments)
    assert rn.collected_through(updated) == datetime(2026, 12, 29, 8, tzinfo=UTC)
    assert updated.endswith("- Shorter please <!-- reader, week of 2026-12-28 -->\n")
    assert rn.notes(updated)[-1] == "Shorter please"


def test_issue_keeps_comments_inert():
    body = rn.issue_body("o/r", [{"week": "2026-12-28", "text": "ping @someone `x`", "at": None}])
    assert "`ping @someone 'x'`" in body
    assert "compare/main...reader-notes/inbox" in body


def test_collect_proposes_only_new_comments(monkeypatch, tmp_path):
    notes_file = tmp_path / "reader_notes.md"
    notes_file.write_text(FILE, encoding="utf-8")
    monkeypatch.setattr(rn, "NOTES_PATH", notes_file)
    monkeypatch.setenv("SITE_GITHUB_TOKEN", "t")
    monkeypatch.setenv("SITE_REPO", "o/r")
    monkeypatch.setattr(rn, "_published_weeks", lambda repo, token: {"t1": "2026-12-28"})
    monkeypatch.setattr(rn, "_read_feedback", lambda ids: [
        _fb("t1", "old one", datetime(2026, 12, 20, tzinfo=UTC)),
        _fb("t1", "new one", datetime(2026, 12, 29, tzinfo=UTC)),
    ])
    proposed = {}
    monkeypatch.setattr(rn, "_propose", lambda repo, token, content, comments:
                        proposed.update(content=content, comments=comments))
    assert rn.collect() == "proposed 1 reader comment(s) on reader-notes/inbox"
    assert [c["text"] for c in proposed["comments"]] == ["new one"]
    assert rn.notes(proposed["content"])[-1] == "new one"


def test_collect_does_nothing_without_new_comments(monkeypatch, tmp_path):
    notes_file = tmp_path / "reader_notes.md"
    notes_file.write_text(FILE, encoding="utf-8")
    monkeypatch.setattr(rn, "NOTES_PATH", notes_file)
    monkeypatch.setenv("SITE_GITHUB_TOKEN", "t")
    monkeypatch.setenv("SITE_REPO", "o/r")
    monkeypatch.setattr(rn, "_published_weeks", lambda repo, token: {"t1": "2026-12-28"})
    monkeypatch.setattr(rn, "_read_feedback", lambda ids: [])
    monkeypatch.setattr(rn, "_propose", lambda *a: (_ for _ in ()).throw(AssertionError("no proposal")))
    assert rn.collect() == "no new reader comments on 1 published week(s)"
