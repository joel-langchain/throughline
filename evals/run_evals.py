"""Run the Throughline evaluators over the golden dataset.

Scores each frozen example with the reference-free evaluators and records an
experiment in LangSmith. The clean example should score ~1 across the board;
each planted-defect example should be caught by its matching evaluator.

Usage:
    uv run python -m evals.run_evals               # deterministic evaluators
    uv run python -m evals.run_evals --with-judge  # also run the model judges

Each experiment records the git commit, branch, and whether it ran in CI, so
the experiments on the dataset line up with the changes that produced them. CI
runs the deterministic version on every merge to main and on pull requests that
change evals/ (.github/workflows/golden-experiment.yml).

Requires LANGSMITH_API_KEY in the environment (.env). The model judges also need
ANTHROPIC_API_KEY: the voice judge makes one cheap call per example, and the
three logic scorers make four Sonnet calls per example between them.
"""

from __future__ import annotations

import os
import subprocess
import sys

from evals import evaluators
from evals.build_dataset import DATASET_NAME

# Load .env before touching the LangSmith / model SDKs.
from throughline import models  # noqa: F401  (import side effect: loads .env)


def as_report(inputs: dict) -> dict:
    """Evaluation target: surface the frozen report (and coverage) for scoring.

    The report is a static artifact, so the 'system under test' just returns it;
    the evaluators do the work. This is the regression-set pattern for scoring a
    frozen output rather than re-running the (expensive, non-deterministic) agent.
    """
    return {"report": inputs["report"], "coverage": inputs.get("coverage", "")}


def _git(*args: str) -> str:
    try:
        return subprocess.run(
            ["git", *args], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ""


def experiment_metadata(with_judge: bool) -> dict:
    """Which code produced the experiment: commit, branch, CI or local, judges on."""
    return {
        "git_sha": os.getenv("GITHUB_SHA") or _git("rev-parse", "HEAD"),
        "branch": os.getenv("GITHUB_HEAD_REF")
        or os.getenv("GITHUB_REF_NAME")
        or _git("rev-parse", "--abbrev-ref", "HEAD"),
        "source": "ci" if os.getenv("GITHUB_ACTIONS") else "local",
        "with_judge": with_judge,
    }


def main() -> None:
    if not os.getenv("LANGSMITH_API_KEY"):
        raise SystemExit(
            "LANGSMITH_API_KEY is not set. Add it to .env before running evals."
        )

    from langsmith import evaluate

    chosen = [
        evaluators.source_quality,
        evaluators.press_release_path,
        evaluators.source_recency,
        evaluators.groundedness,
        evaluators.citation_integrity,
        evaluators.dedup,
        evaluators.voice,
    ]
    with_judge = "--with-judge" in sys.argv[1:]
    if with_judge:
        chosen += [
            evaluators.voice_judge,
            evaluators.logic_numbers,
            evaluators.logic_contradictions,
            evaluators.logic_headings,
        ]

    results = evaluate(
        as_report,
        data=DATASET_NAME,
        evaluators=chosen,
        experiment_prefix="throughline-golden",
        metadata=experiment_metadata(with_judge),
    )
    print(f"\nEvaluation complete. Experiment: {getattr(results, 'experiment_name', '?')}")


if __name__ == "__main__":
    main()
