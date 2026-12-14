"""Press releases and non-sources are dropped from search results."""

from __future__ import annotations

import pytest

from throughline import tools
from throughline.config import (
    DROPPED_DOMAINS,
    NON_SOURCE_DOMAINS,
    PRESS_RELEASE_DOMAINS,
    REPUTABLE_DOMAINS,
)
from throughline.tools import internet_search, scan_ai_week


class _RecordingTavily:
    """Answers every search with the same results and records what was asked."""

    def __init__(self, results: list[dict]):
        self.results = results
        self.calls: list[dict] = []

    def search(self, query: str, **kwargs) -> dict:
        self.calls.append({"query": query, **kwargs})
        return {"query": query, "results": [dict(r) for r in self.results]}


@pytest.fixture
def tavily(monkeypatch):
    def install(results: list[dict] | None = None) -> _RecordingTavily:
        fake = _RecordingTavily(results or [])
        monkeypatch.setattr(tools, "_tavily", fake)
        return fake

    tools.reset_search_outage()
    yield install
    tools.reset_search_outage()


def test_the_exclude_list_holds_the_non_sources_seen_in_past_runs() -> None:
    # The five weeks to 14 Dec: 445 of 1,650 results came from these.
    for domain in ("tavily.com", "linkedin.com", "facebook.com", "instagram.com", "x.com"):
        assert domain in NON_SOURCE_DOMAINS
    assert DROPPED_DOMAINS == PRESS_RELEASE_DOMAINS | NON_SOURCE_DOMAINS


def test_no_reputable_domain_is_dropped() -> None:
    assert not (DROPPED_DOMAINS & REPUTABLE_DOMAINS)


def test_the_search_is_not_sent_an_exclude_list(tavily) -> None:
    # Tavily drops excluded results without filling the slots, so an exclude
    # list means fewer usable results (121 to 92 over 22 searches on 14 Dec).
    fake = tavily()
    internet_search.invoke({"query": "agent evals"})
    scan_ai_week.invoke({})
    assert fake.calls
    assert all("exclude_domains" not in call for call in fake.calls)


LEAKED = [
    {"url": "https://jp.linkedin.com/in/someone", "title": "a profile"},
    {"url": "https://tavily.com/knowledge/company/abc", "title": "Epoch"},
    {"url": "https://www.facebook.com/page/posts/1", "title": "a post"},
    {"url": "https://example.org/story", "title": "reporting"},
]


def test_a_research_search_drops_non_sources(tavily) -> None:
    tavily(LEAKED)
    out = internet_search.invoke({"query": "agent evals"})
    assert [r["url"] for r in out["results"]] == ["https://example.org/story"]


def test_the_scan_drops_them_too(tavily) -> None:
    tavily(LEAKED)
    text = scan_ai_week.invoke({})
    assert "example.org/story" in text
    for leaked in ("linkedin.com", "tavily.com", "facebook.com"):
        assert leaked not in text
