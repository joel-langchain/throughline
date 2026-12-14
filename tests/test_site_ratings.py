"""Learned site ratings: which sites can corroborate a claim, and keeping ratings."""

from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace

import pytest
from langchain_core.messages import ToolMessage
from langgraph.store.memory import InMemoryStore
from langgraph.types import Command

from throughline import site_ratings, tools
from throughline.agent import downgrade_weak_corroboration, site_ratings_middleware
from throughline.schemas import VerificationResult
from throughline.site_ratings import SiteRating, SiteRatings, site


class FakeRater:
    """Rates every site it is asked about with a fixed kind per site."""

    def __init__(self, kinds: dict[str, str], gate: threading.Event | None = None):
        self.kinds = kinds
        self.gate = gate
        self.asked: list[list[str]] = []

    def invoke(self, messages):
        if self.gate:
            self.gate.wait(5)
        names = [line[2:].split(":")[0] for line in messages[-1][1].splitlines()]
        self.asked.append(names)
        return SiteRatings(
            ratings=[
                SiteRating(site=n, kind=self.kinds.get(n, "unknown")) for n in names
            ]
        )


def use(monkeypatch, rater: FakeRater) -> FakeRater:
    monkeypatch.setattr(site_ratings, "_rater_factory", lambda: rater)
    return rater


def result(url: str, title: str = "A headline") -> dict:
    return {"url": url, "title": title}


def claim(support: str, *urls: str) -> dict:
    return {
        "claim": "Something happened.",
        "citation": 1,
        "support": support,
        "sources": [{"title": "t", "url": u} for u in urls],
        "note": "Two sources state it.",
    }


# --- what counts as one site ---------------------------------------------------


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        ("https://www.example.com/a/b", "example.com"),
        ("https://deploymentsafety.openai.com/x", "openai.com"),
        ("https://news.bbc.co.uk/story", "bbc.co.uk"),
        ("https://www.abc.net.au:443/news", "abc.net.au"),
        ("https://writer.substack.com/p/post", "writer.substack.com"),
        ("https://substack.com/home", "substack.com"),
        ("example.com", "example.com"),
        ("", ""),
    ],
)
def test_a_site_is_its_registrable_domain(given, expected) -> None:
    assert site(given) == expected


# --- the rule -------------------------------------------------------------------


def test_two_weak_sites_do_not_corroborate(monkeypatch) -> None:
    site_ratings.start_run({"instagram.com": "social", "mlq.ai": "aggregator"})
    found = {
        "claims": [
            claim("CORROBORATED", "https://instagram.com/p/1", "https://mlq.ai/n")
        ]
    }

    assert site_ratings.downgrade(found) == 1
    assert found["claims"][0]["support"] == "SINGLE_SOURCE"
    assert found["claims"][0]["note"].startswith("Downgraded from CORROBORATED")
    assert "mlq.ai (aggregator)" in found["claims"][0]["note"]


def test_two_pages_of_one_site_do_not_corroborate() -> None:
    found = {
        "claims": [
            claim(
                "CORROBORATED", "https://a.example.com/1", "https://www.example.com/2"
            )
        ]
    }
    assert site_ratings.downgrade(found) == 1
    assert "only one site" in found["claims"][0]["note"]


@pytest.mark.parametrize(
    "other",
    [
        "https://news-outlet.com/story",  # rated news
        "https://never-rated.com/x",  # no rating yet: benefit of the doubt
        "https://www.reuters.com/x",  # allow list
    ],
)
def test_one_site_that_is_not_weak_is_enough(other) -> None:
    site_ratings.start_run({"mlq.ai": "aggregator", "news-outlet.com": "news"})
    found = {"claims": [claim("CORROBORATED", "https://mlq.ai/n", other)]}
    assert site_ratings.downgrade(found) == 0
    assert found["claims"][0]["support"] == "CORROBORATED"


def test_only_corroborated_claims_are_checked() -> None:
    site_ratings.start_run({"mlq.ai": "aggregator"})
    found = {
        "claims": [
            claim("PRIMARY", "https://mlq.ai/n"),
            claim("SINGLE_SOURCE", "https://mlq.ai/n"),
            claim("UNSUPPORTED"),
        ]
    }
    before = json.dumps(found)
    assert site_ratings.downgrade(found) == 0
    assert json.dumps(found) == before


def test_a_pinned_kind_wins_over_the_rating(monkeypatch) -> None:
    monkeypatch.setitem(site_ratings.SITE_KIND_OVERRIDES, "pinned.com", "social")
    site_ratings.start_run({"pinned.com": "news", "mlq.ai": "aggregator"})
    assert site_ratings.kind_of("https://pinned.com/x") == "social"
    found = {
        "claims": [claim("CORROBORATED", "https://pinned.com/x", "https://mlq.ai/n")]
    }
    assert site_ratings.downgrade(found) == 1


# --- rating sites as searches return them ----------------------------------------


def test_new_sites_are_rated_once_and_known_ones_are_skipped(monkeypatch) -> None:
    rater = use(monkeypatch, FakeRater({"new-blog.com": "marketing"}))
    site_ratings.start_run({"known.com": "news"})

    site_ratings.observe(
        [
            result("https://new-blog.com/a"),
            result("https://new-blog.com/b"),
            result("https://known.com/a"),
            result("https://www.reuters.com/a"),  # allow list: never rated
            result("https://www.linkedin.com/posts/x"),  # pinned in sources.toml
        ]
    )
    site_ratings.observe([result("https://new-blog.com/c")])  # already asked
    site_ratings.settle()

    assert rater.asked == [["new-blog.com"]]
    assert site_ratings.new_ratings() == {"new-blog.com": "marketing"}
    assert site_ratings.kind_of("https://new-blog.com/z") == "marketing"


def test_rating_stops_at_the_per_run_cap(monkeypatch) -> None:
    rater = use(monkeypatch, FakeRater({}))
    monkeypatch.setattr(site_ratings, "SITE_RATINGS_MAX_NEW", 3)

    site_ratings.observe([result(f"https://site{i}.com/") for i in range(5)])
    site_ratings.observe([result("https://later.com/")])
    site_ratings.settle()

    assert sum(len(names) for names in rater.asked) == 3


def test_a_large_search_is_split_into_batches(monkeypatch) -> None:
    rater = use(monkeypatch, FakeRater({}))
    monkeypatch.setattr(site_ratings, "_BATCH", 2)
    site_ratings.observe([result(f"https://site{i}.com/") for i in range(5)])
    site_ratings.settle()
    assert sorted(len(names) for names in rater.asked) == [1, 2, 2]


def test_sites_the_model_did_not_ask_about_are_ignored() -> None:
    class Extra:
        def invoke(self, messages):
            return SiteRatings(
                ratings=[
                    SiteRating(site="asked.com", kind="news"),
                    SiteRating(site="invented.com", kind="aggregator"),
                ]
            )

    assert site_ratings.rate({"asked.com": ["t"]}, rater=Extra()) == {
        "asked.com": "news"
    }


def test_a_failed_rating_leaves_sites_unrated(monkeypatch) -> None:
    class Broken:
        def invoke(self, messages):
            raise RuntimeError("model down")

    monkeypatch.setattr(site_ratings, "_rater_factory", Broken)
    site_ratings.observe([result("https://x.com.example/")])
    site_ratings.settle()
    assert site_ratings.new_ratings() == {}


def test_waiting_for_ratings_is_bounded(monkeypatch) -> None:
    gate = threading.Event()
    use(monkeypatch, FakeRater({"slow.com": "social"}, gate=gate))
    site_ratings.observe([result("https://slow.com/")])

    site_ratings.settle(timeout=0.05)
    assert site_ratings.kind_of("slow.com") is None  # unrated: benefit of the doubt

    gate.set()
    site_ratings.settle()
    assert site_ratings.kind_of("slow.com") == "social"


def test_every_search_queues_its_sites(monkeypatch) -> None:
    class Tavily:
        def search(self, query, **kwargs):
            return {"results": [result("https://fresh-site.com/a")]}

    seen: list[list[dict]] = []
    tools.reset_search_outage()
    monkeypatch.setattr(tools, "_tavily", Tavily())
    monkeypatch.setattr(site_ratings, "observe", lambda results: seen.append(results))

    tools.internet_search.invoke({"query": "agents"})

    assert [r["url"] for r in seen[0]] == ["https://fresh-site.com/a"]


# --- keeping ratings across weeks -------------------------------------------------


def test_ratings_are_kept_in_the_store_and_merged() -> None:
    store = InMemoryStore()
    store.put(site_ratings.NAMESPACE, site_ratings.KEY, {"sites": {"old.com": "news"}})

    site_ratings.start_run(site_ratings.load(store))
    assert site_ratings.kind_of("old.com") == "news"
    site_ratings._new["fresh.com"] = "aggregator"

    assert site_ratings.save(store) == 1
    kept = store.get(site_ratings.NAMESPACE, site_ratings.KEY).value["sites"]
    assert kept == {"fresh.com": "aggregator", "old.com": "news"}


def test_the_store_is_read_and_written_with_async_calls() -> None:
    store = InMemoryStore()

    async def run() -> dict:
        assert await site_ratings.aload(store) == {}
        site_ratings._new["fresh.com"] = "social"
        assert await site_ratings.asave(store) == 1
        return await site_ratings.aload(store)

    assert asyncio.run(run()) == {"fresh.com": "social"}


def test_without_a_store_ratings_go_to_the_local_file() -> None:
    site_ratings._new["fresh.com"] = "news"
    assert site_ratings.save(None) == 1
    assert json.loads(site_ratings.LOCAL_FILE.read_text())["sites"] == {
        "fresh.com": "news"
    }
    assert site_ratings.load(None) == {"fresh.com": "news"}


def test_nothing_new_writes_nothing() -> None:
    store = InMemoryStore()
    assert site_ratings.save(store) == 0
    assert store.get(site_ratings.NAMESPACE, site_ratings.KEY) is None


def test_an_unreadable_store_means_every_site_is_new() -> None:
    class Broken:
        def get(self, *args):
            raise RuntimeError("store down")

    assert site_ratings.load(Broken()) == {}


# --- the verifier's result ------------------------------------------------------------


def verifier_reply(*claims: dict, status: str = "success") -> ToolMessage:
    body = VerificationResult(topic="t", verdict="PASS", claims=list(claims))
    return ToolMessage(body.model_dump_json(), tool_call_id="v1", status=status)


def test_the_verifiers_result_is_downgraded_inside_its_command() -> None:
    site_ratings.start_run({"a.com": "social", "b.com": "marketing"})
    reply = verifier_reply(
        claim("CORROBORATED", "https://a.com/1", "https://b.com/2"),
        claim("PRIMARY", "https://a.com/1"),
    )
    command = Command(update={"files": {"/x": {}}, "messages": [reply]})

    out = downgrade_weak_corroboration(command)

    parsed = VerificationResult.model_validate_json(out.update["messages"][0].content)
    assert [c.support for c in parsed.claims] == ["SINGLE_SOURCE", "PRIMARY"]
    assert parsed.verdict == "PASS"
    assert out.update["files"] == {"/x": {}}


def test_a_failed_or_unreadable_verifier_result_is_left_alone() -> None:
    failed = verifier_reply(claim("CORROBORATED", "https://a.com/1"), status="error")
    garbled = ToolMessage("not json", tool_call_id="v1")
    assert downgrade_weak_corroboration(failed) is failed
    assert downgrade_weak_corroboration(garbled) is garbled


def request_for(subagent: str) -> SimpleNamespace:
    return SimpleNamespace(
        tool_call={"name": "task", "id": "v1", "args": {"subagent_type": subagent}},
        state={},
    )


def test_only_the_verifiers_result_is_changed(monkeypatch) -> None:
    site_ratings.start_run({"a.com": "social", "b.com": "marketing"})
    reply = verifier_reply(claim("CORROBORATED", "https://a.com/1", "https://b.com/2"))

    untouched = site_ratings_middleware.wrap_tool_call(
        request_for("topic-researcher"), lambda r: reply
    )
    changed = site_ratings_middleware.wrap_tool_call(
        request_for("citation-verifier"), lambda r: reply
    )

    assert untouched is reply
    assert "SINGLE_SOURCE" in changed.content


def test_the_verifier_waits_for_ratings_in_flight(monkeypatch) -> None:
    gate = threading.Event()
    use(monkeypatch, FakeRater({"a.com": "social", "b.com": "marketing"}, gate=gate))
    site_ratings.observe([result("https://a.com/1"), result("https://b.com/2")])
    reply = verifier_reply(claim("CORROBORATED", "https://a.com/1", "https://b.com/2"))
    threading.Timer(0.05, gate.set).start()

    out = asyncio.run(
        site_ratings_middleware.awrap_tool_call(
            request_for("citation-verifier"), lambda r: _done(reply)
        )
    )

    assert "SINGLE_SOURCE" in out.content


async def _done(value):
    return value


def test_a_run_loads_and_keeps_ratings_through_the_store() -> None:
    store = InMemoryStore()
    store.put(site_ratings.NAMESPACE, site_ratings.KEY, {"sites": {"old.com": "news"}})
    runtime = SimpleNamespace(store=store)

    site_ratings_middleware.before_agent({}, runtime)
    site_ratings._new["fresh.com"] = "aggregator"
    site_ratings_middleware.after_agent({}, runtime)

    kept = store.get(site_ratings.NAMESPACE, site_ratings.KEY).value["sites"]
    assert kept == {"fresh.com": "aggregator", "old.com": "news"}
