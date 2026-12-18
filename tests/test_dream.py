"""Memory upkeep ("dreaming"): the weekly tidy of the coverage ledger."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta

import pytest
from langgraph.store.memory import InMemoryStore

from throughline import control, dream, scoring, watchlist
from throughline.dream import Fold, Storyline

FIRST = date(2026, 8, 3)


def _week(n: int) -> date:
    return FIRST + timedelta(weeks=n)


def _ledger(weeks: int, shuffle: bool = False, edition: bool = False) -> str:
    """Two lines per week (Astra, then a topic), optionally out of order.

    Folded, week n's lines are items L(2n+1) and L(2n+2).
    """
    order = list(range(weeks))
    if shuffle:
        order = order[1::2] + order[0::2]
    parts = ["# Throughline Coverage Ledger"]
    for n in order:
        day = _week(n).isoformat()
        parts.append(
            f"## Week of {day}\n- Model Astra week {n} [DEVELOPING] — Astra news number {n}.\n"
            f"- Topic {n} [NEW] — Something else that happened in week {n}."
        )
        if edition and n == order[-1]:
            parts.append(f"## Week of {day} (second edition)\n- Extra {n} [NEW] — A second-edition line.")
    return "\n\n".join(parts) + "\n"


def _s(name: str, items: list[str], ended: bool = False, continues: bool = False, state: str = "s.") -> Storyline:
    return Storyline(name=name, items=items, state=state, ended=ended, continues=continues)


def _fold(old_weeks: int) -> Fold:
    """Astra lines in one storyline, week 0's topic alone, the other topics together."""
    stories = [
        _s("OpenAI Astra", [f"L{2 * n + 1}" for n in range(old_weeks)], continues=True,
           state=f"Astra news number {old_weeks - 1}."),
        _s("Topic zero", ["L2"]),
    ]
    rest = [f"L{2 * n + 2}" for n in range(1, old_weeks)]
    if rest:
        stories.append(_s("Later topics", rest))
    return Fold(storylines=stories)


class _FakeModel:
    def __init__(self, result=None, error=None, results=None):
        self.result, self.error, self.results, self.calls = result, error, results, []

    async def ainvoke(self, messages):
        self.calls.append(list(messages))
        if self.error:
            raise self.error
        if self.results:
            return self.results[min(len(self.calls), len(self.results)) - 1]
        return self.result


@pytest.fixture
def model(monkeypatch):
    fake = _FakeModel(_fold(4))
    monkeypatch.setattr(dream, "_fold_model", lambda: fake)
    return fake


def _use(monkeypatch, fake: _FakeModel) -> _FakeModel:
    monkeypatch.setattr(dream, "_fold_model", lambda: fake)
    return fake


def _run(coro):
    return asyncio.run(coro)


OLD4 = dream.RECENT_WEEKS + 4  # weeks 0 to 3 fold, 8 lines


# --- parsing and rendering --------------------------------------------------------


def test_editions_are_merged_and_weeks_sorted_without_a_model_call(model) -> None:
    new, summary = _run(dream.atidy(_ledger(5, shuffle=True, edition=True)))
    days = [line[len("## Week of ") :] for line in new.splitlines() if line.startswith("## Week of")]
    assert days == sorted(days) and len(days) == 5
    assert "second edition" not in new and "- Extra" in new
    assert model.calls == []
    assert summary == "weeks merged and sorted"


def test_a_tidy_ledger_is_left_alone(model) -> None:
    text = dream.render(dream.parse(_ledger(4)))
    new, summary = _run(dream.atidy(text))
    assert new == text and summary == "nothing to tidy"


def test_storylines_round_trip() -> None:
    ledger = dream.parse(_ledger(6))
    ledger.storylines = [
        {"name": "OpenAI Astra", "first_week": _week(0), "last_week": _week(2), "state": "It shipped.", "ended": False},
        {"name": "A bill", "first_week": _week(1), "last_week": _week(1), "state": "Signed.", "ended": True},
    ]
    again = dream.parse(dream.render(ledger))
    assert again.storylines == ledger.storylines
    assert again.weeks == ledger.weeks


def test_unknown_sections_are_kept() -> None:
    text = _ledger(2) + "\n## Notes from the maintainer\nKeep this.\n"
    new, _ = _run(dream.atidy(text))
    assert "## Notes from the maintainer" in new and "Keep this." in new


# --- folding ---------------------------------------------------------------------


def test_older_weeks_fold_and_recent_weeks_stay_word_for_word(model) -> None:
    text = _ledger(OLD4, shuffle=True)
    new, summary = _run(dream.atidy(text))
    before, after = dream.parse(text), dream.parse(new)
    recent = sorted(before.weeks)[-dream.RECENT_WEEKS :]
    assert sorted(after.weeks) == recent
    for day in recent:
        assert after.weeks[day] == before.weeks[day]
    assert {s["name"] for s in after.storylines} == {"OpenAI Astra", "Topic zero", "Later topics"}
    astra = next(s for s in after.storylines if s["name"] == "OpenAI Astra")
    assert (astra["first_week"], astra["last_week"]) == (_week(0), _week(3))
    assert new.index("## Storylines before") < new.index("## Week of")
    assert "4 older week(s) folded into 3 storylines" in summary
    prompt = model.calls[0][1]["content"]
    assert f"L1 [{_week(0).isoformat()}] Model Astra week 0" in prompt
    assert "Newer weeks' topics" in prompt and "Model Astra week 9" in prompt


def test_the_heartbeat_still_reads_the_newest_week_after_a_fold(model) -> None:
    text = _ledger(OLD4)
    new, _ = _run(dream.atidy(text))
    assert watchlist.latest_week(new) == watchlist.latest_week(text)


def test_the_dedup_score_still_sees_folded_storylines(model) -> None:
    new, _ = _run(dream.atidy(_ledger(OLD4)))
    assert any("openai astra" in t for t in scoring._coverage_topics(new))


def test_a_storyline_unseen_for_eight_weeks_is_ended(model) -> None:
    new, _ = _run(dream.atidy(_ledger(OLD4)))
    topic_zero = next(s for s in dream.parse(new).storylines if s["name"] == "Topic zero")
    # The newest week is week 9; week 0 is nine weeks before it.
    assert topic_zero["ended"] is True


def test_a_storyline_that_continues_in_newer_weeks_stays_open(monkeypatch) -> None:
    _use(monkeypatch, _FakeModel(Fold(storylines=[_s("All", [f"L{n}" for n in range(1, 9)], ended=True, continues=True)])))
    new, _ = _run(dream.atidy(_ledger(OLD4)))
    assert dream.parse(new).storylines[0]["ended"] is False


def test_no_report_lines_are_not_sent_to_the_model(model) -> None:
    text = _ledger(OLD4).replace(
        f"## Week of {_week(1).isoformat()}\n",
        f"## Week of {_week(1).isoformat()}\n- [NO REPORT ISSUED] — Search was down.\n",
    )
    _run(dream.atidy(text))
    assert "NO REPORT" not in model.calls[0][1]["content"]


def test_a_missing_line_is_asked_again_then_refused(monkeypatch) -> None:
    fake = _use(monkeypatch, _FakeModel(Fold(storylines=[_s("X", ["L1"])])))
    with pytest.raises(ValueError, match="not placed"):
        _run(dream.atidy(_ledger(dream.RECENT_WEEKS + 2)))
    assert len(fake.calls) == 2
    assert "refused" in fake.calls[1][-1]["content"]


def test_a_good_second_answer_is_used(monkeypatch) -> None:
    bad = Fold(storylines=[_s("X", ["L1", "L9"])])
    good = Fold(storylines=[_s("All", ["L1", "L2"])])
    _use(monkeypatch, _FakeModel(results=[bad, good]))
    new, _ = _run(dream.atidy(_ledger(dream.RECENT_WEEKS + 1)))
    assert [s["name"] for s in dream.parse(new).storylines] == ["All"]


def test_a_line_used_twice_stays_with_the_first_storyline(monkeypatch) -> None:
    _use(monkeypatch, _FakeModel(Fold(storylines=[_s("A", ["L1", "L2"]), _s("B", ["L2"])])))
    new, _ = _run(dream.atidy(_ledger(dream.RECENT_WEEKS + 1)))
    assert [s["name"] for s in dream.parse(new).storylines] == ["A"]


def test_a_number_from_another_storyline_is_asked_again_then_refused(monkeypatch) -> None:
    # Week 1's Astra line is L3; "number 1" is only in that line, not in L1.
    leaky = Fold(storylines=[_s("Astra", ["L1"], state="Astra news number 1."), _s("Rest", ["L2", "L3", "L4"])])
    fake = _use(monkeypatch, _FakeModel(leaky))
    with pytest.raises(ValueError, match="not in that storyline's own items: 'Astra' \\(1\\)"):
        _run(dream.atidy(_ledger(dream.RECENT_WEEKS + 2)))
    assert len(fake.calls) == 2
    assert "own items" in fake.calls[1][-1]["content"]


def test_a_clean_second_answer_after_a_borrowed_number_is_used(monkeypatch) -> None:
    leaky = Fold(storylines=[_s("Astra", ["L1"], state="Astra news number 1."), _s("Rest", ["L2", "L3", "L4"])])
    clean = Fold(storylines=[_s("Astra", ["L1", "L3"], state="Astra news number 1."), _s("Rest", ["L2", "L4"])])
    _use(monkeypatch, _FakeModel(results=[leaky, clean]))
    new, _ = _run(dream.atidy(_ledger(dream.RECENT_WEEKS + 2)))
    assert [s["name"] for s in dream.parse(new).storylines] == ["Astra", "Rest"]


def test_numbers_ignore_thousands_commas() -> None:
    assert dream.numbers("1,946 agents, $95B, 4/67, 2026–2031, 2.6×") == {"1946", "95", "4", "67", "2026", "2031", "2.6"}


def test_names_and_states_are_capped_and_brackets_removed(monkeypatch) -> None:
    _use(monkeypatch, _FakeModel(Fold(storylines=[_s("A [NEW] name " + "x" * 200, ["L1", "L2"], state="y " * 400)])))
    new, _ = _run(dream.atidy(_ledger(dream.RECENT_WEEKS + 1)))
    s = dream.parse(new).storylines[0]
    assert len(s["name"]) <= dream.NAME_CHARS and "[" not in s["name"]
    assert len(s["state"]) <= dream.STATE_CHARS


def test_too_many_storylines_drop_ended_ones_first(monkeypatch) -> None:
    many = [_s(f"Open {i}", [f"L{i + 1}"], continues=True) for i in range(dream.MAX_STORYLINES)]
    many.append(_s("Done", [f"L{n}" for n in range(31, 41)], ended=True))
    _use(monkeypatch, _FakeModel(Fold(storylines=many)))
    new, _ = _run(dream.atidy(_ledger(dream.RECENT_WEEKS + 20)))
    names = [s["name"] for s in dream.parse(new).storylines]
    assert len(names) == dream.MAX_STORYLINES and "Done" not in names


def test_a_second_fold_sends_the_existing_storylines(model) -> None:
    first, _ = _run(dream.atidy(_ledger(OLD4)))
    later = first + f"\n## Week of {_week(10).isoformat()}\n- New thing [NEW] — It happened.\n"
    model.result = Fold(
        storylines=[
            _s("OpenAI Astra", ["S1", "L1"], continues=True, state="Newer."),
            _s("Rest", ["S2", "S3", "L2"]),
        ]
    )
    new, _ = _run(dream.atidy(later))
    prompt = model.calls[-1][1]["content"]
    assert f"S1 [{_week(0).isoformat()} to {_week(3).isoformat()}] OpenAI Astra [OPEN]" in prompt
    astra = next(s for s in dream.parse(new).storylines if s["name"] == "OpenAI Astra")
    assert (astra["first_week"], astra["last_week"]) == (_week(0), _week(4))


# --- the graph -------------------------------------------------------------------


def _store(text: str) -> InMemoryStore:
    store = InMemoryStore()
    store.put(dream.NAMESPACE, dream.KEY, {"content": text, "encoding": "utf-8", "created_at": "c", "modified_at": "m"})
    return store


def _graph(store: InMemoryStore):
    return dream.graph.builder.compile(store=store)


def test_the_graph_backs_up_then_writes(model) -> None:
    text = _ledger(OLD4)
    store = _store(text)
    out = _run(_graph(store).ainvoke({}))
    assert "folded" in out["dream"]
    value = store.get(dream.NAMESPACE, dream.KEY).value
    assert "## Storylines before" in value["content"]
    assert value["encoding"] == "utf-8" and value["created_at"] == "c" and value["modified_at"] != "m"
    backups = store.search(dream.BACKUP_NAMESPACE)
    assert len(backups) == 1 and backups[0].value["content"] == text


def test_only_the_newest_backups_are_kept(model) -> None:
    store = _store(_ledger(OLD4))
    for i in range(dream.BACKUPS_KEPT + 3):
        store.put(dream.BACKUP_NAMESPACE, f"2026-01-{i + 1:02d}T000000Z", {"content": "old"})
    _run(_graph(store).ainvoke({}))
    keys = sorted(i.key for i in store.search(dream.BACKUP_NAMESPACE, limit=100))
    assert len(keys) == dream.BACKUPS_KEPT and keys[0] > "2026-01-03"


def test_a_failed_model_call_leaves_the_ledger_alone(monkeypatch) -> None:
    _use(monkeypatch, _FakeModel(error=RuntimeError("401")))
    text = _ledger(OLD4)
    store = _store(text)
    out = _run(_graph(store).ainvoke({}))
    assert out["dream"].startswith("failed")
    assert store.get(dream.NAMESPACE, dream.KEY).value["content"] == text
    assert store.search(dream.BACKUP_NAMESPACE) == []


def test_paused_does_nothing(model) -> None:
    text = _ledger(OLD4)
    store = _store(text)
    store.put(control.NAMESPACE, control.KEY, control.flag(True, "test"))
    out = _run(_graph(store).ainvoke({}))
    assert out["dream"] == "paused" and model.calls == []
    assert store.get(dream.NAMESPACE, dream.KEY).value["content"] == text


def test_no_ledger_does_nothing(model) -> None:
    out = _run(_graph(InMemoryStore()).ainvoke({}))
    assert out["dream"] == "no ledger yet"
