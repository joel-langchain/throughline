from __future__ import annotations

import asyncio

from langgraph.store.memory import InMemoryStore

from throughline import control, trends


def _run(day: str, produced: float = 1.0, cost: float | None = 5.0, **scores) -> dict:
    return {
        "date": day,
        "scores": {"report_produced": produced, **scores},
        "cost_usd": cost,
        "duration_minutes": 10.0,
    }


def _index(values: list[float], key: str = "source_quality", **extra) -> dict:
    days = [f"2026-{9 + i // 4:02d}-{1 + 7 * (i % 4):02d}" for i in range(len(values))]
    return {"runs": [_run(d, **{key: v}, **extra) for d, v in zip(days, values)][::-1]}


def _metric(key: str) -> trends.Metric:
    return next(m for m in trends.METRICS if m.key == key)


def test_steady_scores_do_not_alert():
    assert trends.drifts(_index([0.6, 0.5, 0.7, 0.6, 0.55, 0.65, 0.6])) == []


def test_three_weeks_below_usual_alerts():
    found = trends.drifts(_index([0.6, 0.6, 0.6, 0.6, 0.4, 0.35, 0.3]))
    assert [d.metric.key for d in found] == ["source_quality"]
    d = found[0]
    assert d.recent == [0.4, 0.35, 0.3]
    assert d.usual == 0.6
    assert d.baseline_weeks == 4


def test_one_bad_week_does_not_alert():
    assert trends.drifts(_index([0.6, 0.6, 0.6, 0.6, 0.6, 0.6, 0.2])) == []


def test_one_recent_week_at_usual_breaks_the_run():
    assert trends.drifts(_index([0.6, 0.6, 0.6, 0.6, 0.3, 0.6, 0.3])) == []


def test_small_slide_under_the_margin_does_not_alert():
    assert trends.drifts(_index([0.6, 0.6, 0.6, 0.6, 0.55, 0.54, 0.53])) == []


def test_too_few_weeks_does_not_alert():
    assert trends.drifts(_index([0.6, 0.6, 0.3, 0.3, 0.3])) == []


def test_baseline_is_capped_at_eight_weeks():
    old = [0.1] * 5 + [0.6] * 8
    d = trends.drift(_metric("source_quality"), [(f"d{i:02d}", v) for i, v in enumerate(old + [0.4, 0.4, 0.4])])
    assert d is not None and d.usual == 0.6 and d.baseline_weeks == 8


def test_rising_score_never_alerts():
    assert trends.drifts(_index([0.4, 0.4, 0.4, 0.4, 0.8, 0.9, 0.9])) == []


def test_rising_cost_alerts_and_falling_cost_does_not():
    rising = {"runs": [_run(f"2026-10-{d:02d}", cost=c) for d, c in
                       zip(range(1, 8), [5, 5, 5, 5, 7, 8, 9])]}
    assert [d.metric.key for d in trends.drifts(rising)] == ["cost"]
    falling = {"runs": [_run(f"2026-10-{d:02d}", cost=c) for d, c in
                        zip(range(1, 8), [9, 9, 9, 9, 5, 4, 3])]}
    assert trends.drifts(falling) == []


def test_cost_under_a_quarter_more_does_not_alert():
    runs = {"runs": [_run(f"2026-10-{d:02d}", cost=c) for d, c in
                     zip(range(1, 8), [5, 5, 5, 5, 5.5, 5.6, 5.7])]}
    assert trends.drifts(runs) == []


def test_cost_falls_back_to_the_run_estimate():
    run = _run("2026-12-18", cost=None, run_cost_usd=1.87)
    assert trends.value(run, "cost") == 1.87
    assert trends.value(_run("2026-12-14", cost=3.24, run_cost_usd=9.0), "cost") == 3.24


def test_failed_runs_and_missing_scores_are_skipped():
    index = _index([0.6, 0.6, 0.6, 0.6, 0.3, 0.3, 0.3])
    index["runs"].append(_run("2026-12-30", produced=0.0, source_quality=0.0))
    index["runs"].append(_run("2026-12-31"))  # no source_quality
    index["runs"].append({"date": "2027-01-01", "scores": {"report_produced": 1.0, "source_quality": True}})
    points = trends.series(index, "source_quality")
    assert [d for d, _ in points][-1] != "2026-12-30"
    assert len(points) == 7
    assert [d.metric.key for d in trends.drifts(index)] == ["source_quality"]


def test_empty_or_missing_index():
    assert trends.drifts(None) == []
    assert trends.drifts({}) == []
    assert trends.drifts({"runs": ["junk", {"scores": {}}]}) == []


def test_alert_text(monkeypatch):
    monkeypatch.setenv("SITE_REPO", "joel/throughline")
    monkeypatch.delenv("SITE_URL", raising=False)
    found = trends.drifts(_index([0.6, 0.6, 0.6, 0.6, 0.4, 0.35, 0.3]))
    text = trends.alert_text(found)
    assert "last 3 reports" in text
    assert "Source quality: 0.40, 0.35, 0.30" in text
    assert "Usual 0.60, the median of the 4 reports before." in text
    assert "https://joel.github.io/throughline/" in text
    assert trends.alert_text([]) is None


def test_alert_text_formats_cost():
    runs = {"runs": [_run(f"2026-10-{d:02d}", cost=c) for d, c in
                     zip(range(1, 8), [5, 5, 5, 5, 7, 8, 9])]}
    assert "Cost: $7.00, $8.00, $9.00" in trends.alert_text(trends.drifts(runs))


def _graph(store):
    return trends.graph.builder.compile(store=store)


def test_graph_posts_when_sliding(monkeypatch):
    posted = []
    monkeypatch.setattr(trends, "read_index", lambda: _index([0.6, 0.6, 0.6, 0.6, 0.4, 0.35, 0.3]))
    monkeypatch.setattr(trends.delivery, "deliver_alert", lambda text: posted.append(text) or True)
    out = asyncio.run(_graph(InMemoryStore()).ainvoke({}))
    assert out["trends"] == "sliding: Source quality"
    assert len(posted) == 1 and "Source quality" in posted[0]


def test_graph_quiet_when_steady(monkeypatch):
    posted = []
    monkeypatch.setattr(trends, "read_index", lambda: _index([0.6] * 7))
    monkeypatch.setattr(trends.delivery, "deliver_alert", lambda text: posted.append(text) or True)
    out = asyncio.run(_graph(InMemoryStore()).ainvoke({}))
    assert out["trends"] == "steady" and posted == []


def test_graph_stops_when_paused(monkeypatch):
    store = InMemoryStore()
    store.put(control.NAMESPACE, control.KEY, control.flag(True))
    monkeypatch.setattr(trends, "read_index", lambda: (_ for _ in ()).throw(AssertionError("read")))
    out = asyncio.run(_graph(store).ainvoke({}))
    assert out["trends"] == "paused"


def test_graph_without_dashboard(monkeypatch):
    monkeypatch.delenv("SITE_GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("SITE_REPO", raising=False)
    out = asyncio.run(_graph(InMemoryStore()).ainvoke({}))
    assert out["trends"] == "no index"


def test_read_index_never_raises(monkeypatch):
    monkeypatch.setenv("SITE_GITHUB_TOKEN", "t")
    monkeypatch.setenv("SITE_REPO", "o/r")

    def boom(*_a, **_k):
        raise OSError("network")

    monkeypatch.setattr(trends.publish, "_read", boom)
    assert trends.read_index() is None
