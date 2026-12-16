"""Cross-week memory lives under one configurable folder.

Local runs and LangSmith Deployment keep it at ``/memories/``. LangSmith Managed
Agents keeps only ``/memories/agent/`` across runs, so a host can move it with
``THROUGHLINE_MEMORY_PREFIX`` and every reader and writer follows.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from throughline import agent, config, monitoring, run


def test_the_default_is_the_folder_every_existing_run_uses() -> None:
    assert config.memory_prefix(None) == "/memories/"
    assert config.memory_prefix("  ") == "/memories/"
    assert "Read /memories/coverage.md FIRST" in agent.EDITOR_PROMPT
    assert agent.editor_permissions[0].paths == ["/memories/**"]
    assert monitoring.COVERAGE_PATH == "/memories/coverage.md"
    assert run.MEM_PREFIX == agent.MEMORIES_PREFIX == "/memories/"


@pytest.mark.parametrize("bad", ["/memories", "memories/agent/", "/other/", "/memories/../x/"])
def test_a_prefix_outside_memories_is_refused(bad: str) -> None:
    with pytest.raises(ValueError):
        config.memory_prefix(bad)


def test_a_moved_prefix_reaches_the_prompt_permissions_and_scorer() -> None:
    probe = (
        "import json; from throughline import agent, monitoring, run; "
        "print(json.dumps({'prompt': agent.EDITOR_PROMPT, "
        "'perm': agent.editor_permissions[0].paths, 'cov': monitoring.COVERAGE_PATH, "
        "'run': run.MEM_PREFIX, 'route': agent.MEMORIES_PREFIX}))"
    )
    env = {**os.environ, "THROUGHLINE_MEMORY_PREFIX": "/memories/agent/"}
    out = subprocess.run([sys.executable, "-c", probe], env=env, capture_output=True,
                         text=True, check=True).stdout
    got = json.loads(out.strip().splitlines()[-1])
    assert "Read /memories/agent/coverage.md FIRST" in got["prompt"]
    assert "/memories/agent/this-week.json" in got["prompt"]
    assert "/memories/coverage.md" not in got["prompt"]
    assert got["perm"] == ["/memories/agent/**"]
    assert got["cov"] == "/memories/agent/coverage.md"
    assert got["run"] == got["route"] == "/memories/agent/"
