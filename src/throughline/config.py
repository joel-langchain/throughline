"""Load source-legitimacy config from sources.toml.

The allow/deny domain lists and discovery seeds used to be hard-coded in
``tools.py``. They now live in ``sources.toml`` at the project root so the trust
model can be tuned without editing code. This module reads that file once at
import time and exposes the parsed lists.
"""

import os
import tomllib
from pathlib import Path

# sources.toml sits at the project root (two levels up from this package file),
# alongside pyproject.toml — the same anchor run.py uses for ROOT.
_CONFIG_PATH = Path(__file__).resolve().parents[2] / "sources.toml"


def _load() -> dict:
    if not _CONFIG_PATH.is_file():
        raise RuntimeError(
            f"Source config not found at {_CONFIG_PATH}. Expected sources.toml at "
            "the project root (allow/deny domain lists and scan seeds)."
        )
    with open(_CONFIG_PATH, "rb") as fh:
        return tomllib.load(fh)


_cfg = _load()

# Press-release / wire domains: dropped before any researcher sees them.
PRESS_RELEASE_DOMAINS = frozenset(_cfg.get("deny", []))
# Path segments that mark a press release or paid post on an otherwise real
# outlet's domain. Scored after the run (see scoring.score_press_release_path).
PRESS_RELEASE_PATHS = frozenset(p.strip("/").lower() for p in _cfg.get("deny_paths", []))
# Not sources at all: the search provider's own pages, profiles, social posts.
NON_SOURCE_DOMAINS = frozenset(_cfg.get("exclude", []))
# Dropped from search results before a researcher sees them: press releases
# and non-sources.
DROPPED_DOMAINS = PRESS_RELEASE_DOMAINS | NON_SOURCE_DOMAINS
# Reputable domains: tagged so the model gets a deterministic quality signal.
REPUTABLE_DOMAINS = frozenset(_cfg.get("allow", []))
# Broad discovery seeds for scan_ai_week.
SCAN_SEEDS = list(_cfg.get("scan_seeds", []))

# Learned site ratings (see site_ratings.py): kinds pinned by hand, which win
# over the model's rating, and the most new sites rated in one run.
_ratings = _cfg.get("site_ratings", {})
SITE_KIND_OVERRIDES = {str(k).lower(): str(v) for k, v in _ratings.get("kinds", {}).items()}
SITE_RATINGS_MAX_NEW = int(_ratings.get("max_new_per_run", 300))

# Cost controls (see budget.py): the model calls one subagent task may make with
# tools before it must answer, and the run cost in US dollars above which the
# end-of-run alert fires.
_budget = _cfg.get("budget", {})
TASK_MODEL_CALLS = int(_budget.get("task_model_calls", 100))
RUN_USD = float(_budget.get("run_usd", 15.0))

# Verification loop: how many times the editor may re-dispatch a researcher to
# close unsupported-citation gaps before it must give up and drop the claims.
# A hard cap on the verify -> re-research -> re-verify loop (bounds loop 2).
MAX_VERIFY_RETRIES = int(_cfg.get("max_verify_retries", 2))

# How many topics the editor picks from the week's scan (a range, both ends
# inclusive). Each kept topic costs a researcher and a citation check.
MIN_TOPICS = int(_cfg.get("min_topics", 4))
MAX_TOPICS = int(_cfg.get("max_topics", 6))
if not 1 <= MIN_TOPICS <= MAX_TOPICS:
    raise ValueError(
        f"sources.toml: need 1 <= min_topics <= max_topics, got {MIN_TOPICS} and {MAX_TOPICS}"
    )

# Conditional human review: risk signals that force a human to approve the report
# before it is published. A clean week (none of these) is auto-approved.
_review = _cfg.get("review", {})
# Sensitive domains where a human should always look, however well-sourced.
SENSITIVE_TERMS = [t.lower() for t in _review.get("sensitive_terms", [])]
# Phrases the editor uses when unsure — a proxy for low confidence / open gaps.
UNCERTAINTY_MARKERS = [m.lower() for m in _review.get("uncertainty_markers", [])]
# Minimum distinct cited sources before the report may publish unreviewed.
MIN_SOURCES = int(_review.get("min_sources", 0))


def memory_prefix(value: str | None) -> str:
    """The agent path cross-week memory lives under, from THROUGHLINE_MEMORY_PREFIX.

    ``/memories/`` by default, which is what local runs and LangSmith Deployment
    use. A host can need it elsewhere: LangSmith Managed Agents keeps only
    ``/memories/agent/`` across runs. It must be an absolute folder path.
    """
    prefix = (value or "").strip() or "/memories/"
    if not prefix.startswith("/memories/") or not prefix.endswith("/") or ".." in prefix:
        raise ValueError(f"THROUGHLINE_MEMORY_PREFIX must be a folder under /memories/, got {prefix!r}")
    return prefix


# Where cross-week memory (coverage.md, this-week.json) lives on the agent's paths.
MEMORY_PREFIX = memory_prefix(os.environ.get("THROUGHLINE_MEMORY_PREFIX"))
