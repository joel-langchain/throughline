"""Source quality is the share of cited sites that are not weak, by learned kind."""

import pytest

from throughline import site_ratings
from throughline.scoring import score_source_quality


@pytest.fixture(autouse=True)
def ratings():
    site_ratings._reset()
    with site_ratings._lock:
        site_ratings._known.update(
            {
                "agg.example": "aggregator",
                "news.example": "news",
                "vendor.example": "official",
                "blog.substack.com": "social",
            }
        )
    yield
    site_ratings._reset()


def _report(*urls: str) -> str:
    sources = "\n".join(f"{n}. Title · {u}" for n, u in enumerate(urls, start=1))
    return f"# T\n\n## Topic\n\nText [1].\n\n## Sources\n\n{sources}\n"


def test_weak_sites_lower_the_score_and_are_named():
    score, comment = score_source_quality(
        _report(
            "https://news.example/a",
            "https://agg.example/b",
            "https://vendor.example/c",
            "https://blog.substack.com/p/d",
        )
    )
    assert score == 0.5
    assert "agg.example (aggregator)" in comment
    assert "blog.substack.com (social)" in comment


def test_no_weak_site_scores_one():
    score, comment = score_source_quality(
        _report("https://news.example/a", "https://vendor.example/b")
    )
    assert score == 1.0
    assert comment.startswith("no cited site is weak")


def test_an_allow_list_domain_counts_as_listed_not_by_its_rating(monkeypatch):
    monkeypatch.setattr(site_ratings, "_listed", lambda host: host.endswith("agg.example"))
    score, comment = score_source_quality(_report("https://agg.example/a"))
    assert score == 1.0
    assert "1 listed" in comment


def test_an_unrated_site_gets_the_benefit_of_the_doubt():
    score, comment = score_source_quality(_report("https://new-site.example/a"))
    assert score == 1.0
    assert "1 unrated" in comment


def test_two_pages_on_one_site_count_once():
    score, _ = score_source_quality(
        _report("https://agg.example/a", "https://agg.example/b", "https://news.example/c")
    )
    assert score == 0.5


def test_a_press_release_domain_still_scores_zero(monkeypatch):
    monkeypatch.setattr("throughline.scoring.PRESS_RELEASE_DOMAINS", frozenset({"prnewswire.com"}))
    score, comment = score_source_quality(
        _report("https://news.example/a", "https://www.prnewswire.com/x")
    )
    assert score == 0.0
    assert "prnewswire.com" in comment


def test_no_sources_scores_zero():
    assert score_source_quality("# T\n\nNo links.")[0] == 0.0
