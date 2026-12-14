"""The topic count comes from sources.toml and reaches the editor prompt."""

import importlib

import pytest

from throughline import agent, config


def test_prompt_uses_configured_range():
    expected = (
        str(config.MIN_TOPICS)
        if config.MIN_TOPICS == config.MAX_TOPICS
        else f"{config.MIN_TOPICS}-{config.MAX_TOPICS}"
    )
    assert f"CLUSTER what you see into {expected} topics" in agent.EDITOR_PROMPT
    assert "<<" not in agent.EDITOR_PROMPT


def test_shipped_range_is_four_to_six():
    assert (config.MIN_TOPICS, config.MAX_TOPICS) == (4, 6)


@pytest.mark.parametrize("lo, hi", [(0, 6), (5, 4)])
def test_bad_range_is_rejected(monkeypatch, lo, hi):
    real = config.tomllib.load

    def fake_load(f):
        cfg = real(f)
        cfg["min_topics"], cfg["max_topics"] = lo, hi
        return cfg

    monkeypatch.setattr(config.tomllib, "load", fake_load)
    with pytest.raises(ValueError, match="min_topics"):
        importlib.reload(config)
    monkeypatch.undo()
    importlib.reload(config)
