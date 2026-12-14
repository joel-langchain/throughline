"""The plain-text teaser built from a report's own structure."""

from throughline import publish
from throughline.teaser import MAX_LEDE_CHARS, site_url, teaser

REPORT = """# Throughline — This Week in AI · December 14, 2026

_This week a new model, a **$69 billion** pause, and two pushes for limits broke [1][2]. Taken together they point to a pattern._

## GPT-6.3 Lands With a Safety Asterisk (developing)

Body text [3] with a [link](https://example.com).

## A Trial Shows an AI Beats Search — With a Warning (new)

More body.

## Sources

1. A source · https://example.com/a
"""

URL = "https://example.github.io/throughline/"


def test_title_lede_headlines_and_link():
    text = teaser(REPORT, URL, "2026-12-14")
    assert text == (
        "Throughline · This Week in AI · 14 December 2026\n\n"
        "This week a new model, a $69 billion pause, and two pushes for limits broke.\n\n"
        "1. GPT-6.3 Lands With a Safety Asterisk\n"
        "2. A Trial Shows an AI Beats Search, With a Warning\n\n"
        f"Full report and sources at {URL}"
    )


def test_no_markdown_citations_or_em_dashes_survive():
    text = teaser(REPORT, URL, "2026-12-14")
    for leftover in ("[1]", "**", "_This", "—", "(new)", "(developing)", "Sources"):
        assert leftover not in text


def test_without_a_day_the_report_title_is_used():
    assert teaser(REPORT).startswith("Throughline · This Week in AI · December 14, 2026")


def test_without_a_url_there_is_no_link_line():
    assert "Full report" not in teaser(REPORT, None, "2026-12-14")


def test_a_report_with_no_topics_has_no_teaser():
    assert teaser("# Title\n\nJust a paragraph.") is None


def test_a_long_first_sentence_ends_at_its_colon():
    lead = "Since last week, the gap between what labs build and what they release became the thread"
    report = f"# T\n\n{lead}: " + "one item, " * 40 + "and more.\n\n## Topic\n\nBody."
    line = teaser(report).split("\n\n")[1]
    assert line == f"{lead}."


def test_a_long_sentence_with_no_clause_break_is_cut_at_a_word():
    report = "# T\n\n" + "word " * 100 + "end.\n\n## Topic\n\nBody."
    line = teaser(report).split("\n\n")[1]
    assert line.endswith("…") and len(line) <= MAX_LEDE_CHARS + 1


def test_site_url_prefers_site_url_then_pages(monkeypatch):
    monkeypatch.delenv("SITE_URL", raising=False)
    monkeypatch.delenv("SITE_REPO", raising=False)
    assert site_url() is None
    monkeypatch.setenv("SITE_REPO", "Joel-X/throughline")
    assert site_url() == "https://joel-x.github.io/throughline/"
    monkeypatch.setenv("SITE_URL", "https://news.example.com/")
    assert site_url() == "https://news.example.com/"


def test_published_week_carries_the_teaser_but_the_index_does_not(monkeypatch):
    monkeypatch.setenv("SITE_REPO", "o/throughline")
    record = publish.run_record(REPORT, [], day="2026-12-14", trace_id=None)
    assert record["teaser"].endswith("https://o.github.io/throughline/")
    assert "teaser" not in publish.summary(record)
    held = publish.run_record(REPORT, [], day="2026-12-14", trace_id=None, held_reason="x")
    assert held["teaser"] is None


def test_snake_case_names_keep_their_underscores():
    report = "# T\n\nThe new model_id_v2 flag shipped.\n\n## Topic\n\nBody."
    assert "model_id_v2" in teaser(report)


def test_unspaced_em_dashes_go_but_ranges_stay():
    report = "# T\n\nLabs—calling for slowdowns—raced on in 2026–2027.\n\n## Topic\n\nBody."
    assert teaser(report).split("\n\n")[1] == "Labs, calling for slowdowns, raced on in 2026–2027."


def test_a_long_first_sentence_can_end_at_a_dash():
    lead = "Since last week, the dominant storylines have been a release and the regulation surge"
    report = f"# T\n\n{lead} — " + "more words here " * 30 + "end.\n\n## Topic\n\nBody."
    assert teaser(report).split("\n\n")[1] == f"{lead}."
